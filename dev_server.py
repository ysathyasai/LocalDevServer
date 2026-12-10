"""Serve a local project folder and reload browser tabs when watched files change."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from functools import partial
from http import HTTPStatus
import http.server
import io
import os
from pathlib import Path
import threading
from urllib.parse import urlsplit

from websockets.asyncio.server import broadcast, serve


HOST = "127.0.0.1"
PORT = 8000
RELOAD_PORT = 8765
HTML_EXTENSIONS = {".html", ".htm"}
WATCHED_EXTENSIONS = HTML_EXTENSIONS | {".css", ".js", ".mjs"}
IGNORED_WATCH_DIRECTORIES = {".git", "node_modules", ".venv", "__pycache__"}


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
        if self.path == reload_script_url(self.reload_port):
            return self.send_bytes(self.reload_client(), "text/javascript")

        path = self.translate_path(self.path)
        if os.path.isdir(path):
            if not urlsplit(self.path).path.endswith("/"):
                return super().send_head()
            path = next((os.path.join(path, name) for name in ("index.html", "index.htm")
                         if os.path.isfile(os.path.join(path, name))), path)
        if os.path.splitext(path)[1] not in HTML_EXTENSIONS:
            return super().send_head()
        try:
            with open(path, "rb") as source:
                content = source.read()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return None

        content += f'\n<script src="{reload_script_url(self.reload_port)}"></script>\n'.encode("ascii")
        return self.send_bytes(content, self.guess_type(path))

    def reload_client(self):
        return f"""
(() => {{
    const initialDelay = 250;
    const maxDelay = 4000;
    let delay = initialDelay;
    let socket = null;
    let timer = null;
    let active = true;

    function connect() {{
        if (!active || socket !== null) return;
        const current = new WebSocket('ws://{HOST}:{self.reload_port}');
        socket = current;
        current.onopen = () => {{
            if (current === socket) delay = initialDelay;
        }};
        current.onmessage = (event) => {{
            if (current === socket && event.data === 'reload') location.reload();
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

    def send_bytes(self, content, content_type):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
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
            on_change()
        previous = current


async def welcome_reload_client(connection):
    await connection.wait_closed()


@asynccontextmanager
async def running_server(directory, *, http_port=PORT, reload_port=RELOAD_PORT, interval=1.0,
                         extensions=WATCHED_EXTENSIONS):
    initial = await asyncio.to_thread(watched_snapshot, directory, extensions)
    async with serve(welcome_reload_client, HOST, reload_port) as socket_server:
        actual_reload_port = socket_server.sockets[0].getsockname()[1]
        handler = partial(Handler, directory=directory, reload_port=actual_reload_port)
        with http.server.ThreadingHTTPServer((HOST, http_port), handler) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1})
            thread.start()
            watcher = asyncio.create_task(watch_files(
                directory, initial, lambda: broadcast(socket_server.connections, "reload"), interval, extensions,
            ))
            try:
                yield httpd.server_port, actual_reload_port
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                await asyncio.to_thread(httpd.shutdown)
                thread.join()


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


async def run(directory, http_port, reload_port, extensions):
    async with running_server(directory, http_port=http_port, reload_port=reload_port,
                              extensions=extensions) as (http, reload):
        print(f"Serving at http://{HOST}:{http}", flush=True)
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
    args = parser.parse_args(argv)
    if not args.directory.is_dir():
        parser.error("--directory must name an existing directory")
    try:
        asyncio.run(run(args.directory.resolve(), args.port, args.reload_port,
                        WATCHED_EXTENSIONS | set(args.watch_extension)))
    except KeyboardInterrupt:
        print("\nServer stopped.")
    except OSError as exc:
        parser.exit(1, f"Could not start LocalDevServer: {exc}\n")


if __name__ == "__main__":
    main()
