"""Serve a local project folder and reload browser tabs when watched files change."""
import asyncio
from contextlib import asynccontextmanager
from functools import partial
from http import HTTPStatus
import http.server
import io
import os
import threading
from urllib.parse import urlsplit

from websockets.asyncio.server import broadcast, serve


HOST = "127.0.0.1"
PORT = 8000
RELOAD_PORT = 8765
HTML_EXTENSIONS = {".html", ".htm"}
WATCHED_EXTENSIONS = HTML_EXTENSIONS | {".css", ".js", ".mjs"}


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

        content += f"""
<script>
(() => {{
    const ws = new WebSocket('ws://{HOST}:{self.reload_port}');
    ws.onmessage = (event) => {{
        if (event.data === 'reload') location.reload();
    }};
}})();
</script>
""".encode("ascii")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-type", self.guess_type(path))
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        return io.BytesIO(content)


def watched_mtimes(directory):
    result = {}
    for root, _, files in os.walk(directory):
        for file in files:
            if os.path.splitext(file)[1] in WATCHED_EXTENSIONS:
                path = os.path.join(root, file)
                try:
                    result[path] = os.stat(path).st_mtime_ns
                except FileNotFoundError:
                    continue
    return result


async def watch_files(directory, previous, on_change, interval):
    while True:
        await asyncio.sleep(interval)
        current = await asyncio.to_thread(watched_mtimes, directory)
        if current != previous:
            on_change()
        previous = current


async def welcome_reload_client(connection):
    await connection.wait_closed()


@asynccontextmanager
async def running_server(directory, *, http_port=PORT, reload_port=RELOAD_PORT, interval=1.0):
    initial = await asyncio.to_thread(watched_mtimes, directory)
    async with serve(welcome_reload_client, HOST, reload_port) as socket_server:
        actual_reload_port = socket_server.sockets[0].getsockname()[1]
        handler = partial(Handler, directory=directory, reload_port=actual_reload_port)
        with http.server.ThreadingHTTPServer((HOST, http_port), handler) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1})
            thread.start()
            watcher = asyncio.create_task(watch_files(
                directory, initial, lambda: broadcast(socket_server.connections, "reload"), interval,
            ))
            try:
                yield httpd.server_port, actual_reload_port
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                await asyncio.to_thread(httpd.shutdown)
                thread.join()


async def run():
    async with running_server(os.getcwd()) as (port, _):
        print(f"Serving at http://{HOST}:{port}", flush=True)
        await asyncio.Future()


def main():
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("\nServer stopped.")


if __name__ == "__main__":
    main()
