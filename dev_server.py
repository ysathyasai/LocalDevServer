"""Serve a local project folder and reload browser tabs when watched files change."""
import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from http import HTTPStatus
import http.server
import io
import os
from pathlib import Path
import threading
from urllib.parse import quote, urlsplit


HOST = "127.0.0.1"
PORT = 8000
RELOAD_PORT = 8765
DEFAULT_WATCH_INTERVAL = 1.0
HTML_EXTENSIONS = {".html", ".htm"}
WATCHED_EXTENSIONS = HTML_EXTENSIONS | {".css", ".js", ".mjs"}
IGNORED_WATCH_DIRECTORIES = {".git", "node_modules", ".venv", "__pycache__"}


class ReloadDependencyError(RuntimeError):
    pass


def reload_script_url(port):
    return f"/__localdevserver__/reload.js?port={port}"


class Handler(http.server.SimpleHTTPRequestHandler):
    # System MIME databases disagree about .mjs (e.g. text/plain on Windows).
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, ".mjs": "text/javascript"}

    def __init__(self, *args, reload_port=RELOAD_PORT, **kwargs):
        self.reload_port = reload_port
        super().__init__(*args, **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def send_head(self):
        if self.reload_port is None:
            return super().send_head()

        if self.path == reload_script_url(self.reload_port):
            return self.send_bytes(self.reload_client(), "text/javascript")

        path = self.translate_path(self.path)
        if os.path.isdir(path):
            if not urlsplit(self.path).path.endswith("/"):
                return super().send_head()
            path = next((os.path.join(path, name) for name in ("index.html", "index.htm")
                         if os.path.isfile(os.path.join(path, name))), path)
        if os.path.splitext(path)[1].lower() not in HTML_EXTENSIONS:
            return super().send_head()
        injection = f'\n<script src="{reload_script_url(self.reload_port)}"></script>\n'.encode("ascii")
        head_only = self.command == "HEAD"
        try:
            with open(path, "rb") as source:
                if head_only:
                    length = os.fstat(source.fileno()).st_size + len(injection)
                else:
                    content = source.read()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return None

        if head_only:
            self.send_content_headers(length, "text/html")
            return None
        return self.send_bytes(content + injection, "text/html")

    def reload_client(self):
        return f"""
(() => {{
    const initialDelay = 250;
    const maxDelay = 4000;
    let delay = initialDelay;
    let socket = null;
    let timer = null;
    let active = true;
    let updatingStyle = false;

    function refreshStylesheet(path) {{
        const links = [...document.querySelectorAll('link[rel~="stylesheet"][href]')].filter(link => {{
            const url = new URL(link.href);
            return !link.disabled && !link.integrity && url.origin === location.origin && url.pathname === path;
        }});
        if (links.length !== 1 || updatingStyle) {{
            location.reload();
            return;
        }}
        updatingStyle = true;
        const previous = links[0];
        const next = previous.cloneNode();
        const url = new URL(previous.href);
        url.searchParams.set('__localdev_reload__', Date.now());
        next.href = url.href;
        const deadline = setTimeout(() => location.reload(), 4000);
        next.onload = () => {{
            clearTimeout(deadline);
            previous.remove();
            updatingStyle = false;
        }};
        next.onerror = () => {{
            clearTimeout(deadline);
            location.reload();
        }};
        previous.after(next);
    }}

    function connect() {{
        if (!active || socket !== null) return;
        const current = new WebSocket('ws://{HOST}:{self.reload_port}');
        socket = current;
        current.onopen = () => {{
            if (current === socket) delay = initialDelay;
        }};
        current.onmessage = (event) => {{
            if (current !== socket || typeof event.data !== 'string') return;
            if (event.data === 'reload') location.reload();
            else if (event.data.startsWith('css:')) refreshStylesheet(event.data.slice(4));
        }};
        current.onclose = () => {{
            if (current !== socket) return;
            socket = null;
            if (!active || timer !== null) return;
            timer = setTimeout(() => {{
                timer = null;
                connect();
            }}, delay);
            delay = Math.min(delay * 2, maxDelay);
        }};
    }}

    window.addEventListener('pagehide', () => {{
        active = false;
        if (timer !== null) clearTimeout(timer);
        timer = null;
        const current = socket;
        socket = null;
        if (current !== null) current.close();
    }});
    window.addEventListener('pageshow', (event) => {{
        if (!event.persisted) return;
        active = true;
        delay = initialDelay;
        connect();
    }});
    connect();
}})();
""".encode("ascii")

    def send_content_headers(self, length, content_type):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-type", content_type)
        self.send_header("Content-Length", str(length))
        self.end_headers()

    def send_bytes(self, content, content_type):
        self.send_content_headers(len(content), content_type)
        return io.BytesIO(content)


def watched_snapshot(directory, extensions=WATCHED_EXTENSIONS):
    result = {}
    for root, subdirectories, files in os.walk(directory):
        # Prune tooling trees before os.walk descends into them.
        subdirectories[:] = [name for name in subdirectories
                             if name.lower() not in IGNORED_WATCH_DIRECTORIES]
        for file in files:
            if os.path.splitext(file)[1].lower() in extensions:
                path = os.path.join(root, file)
                try:
                    state = os.stat(path)
                    result[path] = (state.st_mtime_ns, state.st_size, state.st_dev, state.st_ino)
                except FileNotFoundError:
                    continue
    return result


async def watch_files(directory, previous, on_change, interval, extensions):
    while True:
        await asyncio.sleep(interval)
        current = await asyncio.to_thread(watched_snapshot, directory, extensions)
        if current != previous:
            message = "reload"
            if current.keys() == previous.keys():
                edits = [path for path in current if current[path] != previous[path]]
                if len(edits) == 1 and os.path.splitext(edits[0])[1].lower() == ".css":
                    relative = Path(edits[0]).relative_to(directory).as_posix()
                    message = "css:/" + quote(relative)
            on_change(message)
        previous = current


async def welcome_reload_client(connection):
    await connection.wait_closed()


@asynccontextmanager
async def running_http(directory, http_port, reload_port):
    handler = partial(Handler, directory=directory, reload_port=reload_port)
    try:
        httpd = http.server.ThreadingHTTPServer((HOST, http_port), handler)
    except OSError as exc:
        raise OSError(f"HTTP listener at {HOST}:{http_port} (--port): {exc}") from exc
    with httpd:
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1})
        thread.start()
        try:
            yield httpd.server_port
        finally:
            await asyncio.to_thread(httpd.shutdown)
            thread.join()


@asynccontextmanager
async def running_server(directory, *, http_port=PORT, reload_port=RELOAD_PORT, interval=DEFAULT_WATCH_INTERVAL,
                         extensions=WATCHED_EXTENSIONS, reload_enabled=True):
    if not reload_enabled:
        async with running_http(directory, http_port, None) as actual_http_port:
            yield actual_http_port, None
        return

    try:
        from websockets.asyncio.server import broadcast, serve
    except ModuleNotFoundError as exc:
        if exc.name != "websockets":
            raise
        raise ReloadDependencyError(
            "Live reload needs websockets. Install it with 'python -m pip install -r requirements.txt' "
            "from LocalDevServer, or use --no-reload."
        ) from exc

    initial = await asyncio.to_thread(watched_snapshot, directory, extensions)
    async with AsyncExitStack() as listeners:
        try:
            socket_server = await listeners.enter_async_context(serve(welcome_reload_client, HOST, reload_port))
        except OSError as exc:
            raise OSError(f"WebSocket reload listener at {HOST}:{reload_port} (--reload-port): {exc}") from exc
        actual_reload_port = socket_server.sockets[0].getsockname()[1]
        async with running_http(directory, http_port, actual_reload_port) as actual_http_port:
            watcher = asyncio.create_task(watch_files(
                directory, initial, lambda message: broadcast(socket_server.connections, message), interval, extensions,
            ))
            try:
                yield actual_http_port, actual_reload_port
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)


def port_number(value):
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer from 0 to 65535") from exc
    if not 0 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be an integer from 0 to 65535")
    return number


def watch_extension(value):
    suffix = value.removeprefix(".").lower()
    if not suffix.isascii() or not suffix.isalnum():
        raise argparse.ArgumentTypeError("watch extension must be a file suffix such as .json, not a path or glob")
    return "." + suffix


def watch_interval_seconds(value):
    error = "watch interval must be a number from 0.1 to 60 seconds"
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(error) from exc
    if not 0.1 <= seconds <= 60:
        raise argparse.ArgumentTypeError(error)
    return seconds


async def run(directory, http_port, reload_port, extensions, reload_enabled, interval):
    async with running_server(directory, http_port=http_port, reload_port=reload_port,
                              extensions=extensions, reload_enabled=reload_enabled,
                              interval=interval) as (http, reload):
        print(f"Serving at http://{HOST}:{http}", flush=True)
        if reload is None:
            print("Reload disabled.", flush=True)
        else:
            print(f"Reload at ws://{HOST}:{reload}", flush=True)
        await asyncio.Future()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path.cwd(),
                        help="project directory to serve (default: current directory)")
    parser.add_argument("--port", type=port_number, default=PORT,
                        help=f"HTTP port (default: {PORT}; 0 chooses a free port)")
    parser.add_argument("--reload-port", type=port_number, default=RELOAD_PORT,
                        help=f"WebSocket reload port (default: {RELOAD_PORT}; 0 chooses a free port)")
    parser.add_argument("--watch-extension", action="append", default=[], type=watch_extension,
                        help="also watch the given file suffix (repeatable)")
    parser.add_argument("--no-reload", action="store_true",
                        help="serve original files without a reload script or WebSocket port")
    parser.add_argument("--watch-interval", type=watch_interval_seconds, default=DEFAULT_WATCH_INTERVAL,
                        help="seconds between reload scans (default: 1; range: 0.1 to 60)")
    args = parser.parse_args(argv)
    if not args.directory.is_dir():
        parser.error("--directory must name an existing directory")
    try:
        asyncio.run(run(args.directory.resolve(), args.port, args.reload_port,
                        WATCHED_EXTENSIONS | set(args.watch_extension), not args.no_reload,
                        args.watch_interval))
    except KeyboardInterrupt:
        print("\nServer stopped.")
    except (OSError, ReloadDependencyError) as exc:
        parser.exit(1, f"Could not start LocalDevServer: {exc}\n")


if __name__ == "__main__":
    main()
