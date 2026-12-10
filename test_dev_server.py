import asyncio
from contextlib import asynccontextmanager, contextmanager
from http.client import HTTPConnection
import os
import shutil
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from websockets.asyncio.client import connect

from websockets.asyncio.server import serve

from dev_server import HOST, main, reload_script_url, running_server, watched_snapshot


def request(port, method, path):
    connection = HTTPConnection(HOST, port, timeout=2)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def rewrite(path, text):
    timestamp = path.stat().st_mtime_ns + 1_000_000_000
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(timestamp, timestamp))


SCRIPT = Path(__file__).with_name("dev_server.py").resolve()


@asynccontextmanager
async def run_preview(root, cwd, *options, expect_reload=True, python_options=()):
    process = await asyncio.create_subprocess_exec(
        sys.executable, *python_options, str(SCRIPT), "--directory", str(root), "--port", "0", "--reload-port", "0",
        *options,
        cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        http = (await asyncio.wait_for(process.stdout.readline(), 5)).decode().strip()
        reload = (await asyncio.wait_for(process.stdout.readline(), 5)).decode().strip()
        http_prefix, ws_prefix = f"Serving at http://{HOST}:", f"Reload at ws://{HOST}:"
        if not http.startswith(http_prefix) or not (reload.startswith(ws_prefix) if expect_reload
                                                     else reload == "Reload disabled."):
            raise AssertionError(f"Unexpected CLI startup output: {http!r}, {reload!r}")
        yield int(http[len(http_prefix):]), int(reload[len(ws_prefix):]) if expect_reload else None
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.communicate(), 5)


RELOAD_CLIENT_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const sockets = [];
const timers = new Map();
const page = {};
let refreshes = 0;
let nextTimer = 0;
class TestSocket {
    constructor(url) { this.url = url; sockets.push(this); }
    close() { this.closed = true; this.emit('close'); }
    emit(event, value) { this['on' + event]?.(value); }
}
vm.runInNewContext(fs.readFileSync(0, 'utf8'), {
    WebSocket: TestSocket,
    window: { addEventListener(type, handler) { page[type] = handler; } },
    location: { reload() { refreshes++; } },
    setTimeout(callback, delay) {
        const id = ++nextTimer;
        timers.set(id, [callback, delay]);
        return id;
    },
    clearTimeout(id) { timers.delete(id); }
}, { timeout: 1000 });
function fireTimer(expectedDelay) {
    assert.equal(timers.size, 1);
    const [[id, [callback, delay]]] = timers;
    assert.equal(delay, expectedDelay);
    timers.delete(id);
    callback();
}
assert.equal(sockets.length, 1);
const url = sockets[0].url;
for (const delay of [250, 500, 1000, 2000, 4000, 4000]) {
    const socket = sockets.at(-1);
    const count = sockets.length;
    socket.emit('close');
    socket.emit('close');
    fireTimer(delay);
    assert.equal(sockets.length, count + 1);
    assert.equal(sockets.at(-1).url, url);
}
let socket = sockets.at(-1);
socket.emit('open');
socket.emit('message', { data: 'other' });
assert.equal(refreshes, 0);
socket.emit('message', { data: 'reload' });
assert.equal(refreshes, 1);
socket.emit('close');
fireTimer(250);
socket = sockets.at(-1);
page.pagehide();
assert.equal(socket.closed, true);
assert.equal(timers.size, 0);
const beforeRestore = sockets.length;
page.pageshow({ persisted: false });
assert.equal(sockets.length, beforeRestore);
page.pageshow({ persisted: true });
assert.equal(sockets.length, beforeRestore + 1);
sockets.at(-1).emit('close');
assert.equal(timers.size, 1);
page.pagehide();
assert.equal(timers.size, 0);
"""


class LocalServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_html_head_does_not_read_or_build_the_payload(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            page = root / "index.html"
            content = "<main>తెలుగు local fixture</main>".encode() * 8192
            page.write_bytes(content)
            reads = []

            class TrackedFile:
                def __init__(self, source):
                    self.source = source

                def fileno(self):
                    return self.source.fileno()

                def read(self, *args):
                    data = self.source.read(*args)
                    reads.append(len(data))
                    return data

            @contextmanager
            def tracked_open(path, mode):
                self.assertEqual((Path(path), mode), (page, "rb"))
                with open(path, mode) as source:
                    yield TrackedFile(source)

            async with running_server(root, http_port=0, reload_port=0) as (http, ws):
                with patch("dev_server.open", new=tracked_open, create=True):
                    head, head_headers, empty = await asyncio.to_thread(request, http, "HEAD", "/")
                    self.assertEqual((head, empty, reads), (200, b"", []))
                    status, headers, body = await asyncio.to_thread(request, http, "GET", "/")
                    self.assertEqual(reads, [len(content)])
                expected = content + f'\n<script src="{reload_script_url(ws)}"></script>\n'.encode("ascii")
                self.assertEqual((status, body), (200, expected))
                for name in ("Content-Length", "Content-type", "Cache-Control"):
                    self.assertEqual(head_headers[name], headers[name])
                self.assertEqual(int(head_headers["Content-Length"]), len(expected))
                for method in ("GET", "HEAD"):
                    code, _, data = await asyncio.to_thread(request, http, method, "/missing.html")
                    self.assertEqual(code, 404)
                    self.assertEqual(not data, method == "HEAD")

    async def test_http_head_static_assets_and_two_connected_reload_clients(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            page = root / "index.html"
            original = "<main>తెలుగు local fixture</main>"
            page.write_text(original, encoding="utf-8")
            stylesheet = root / "site.css"
            stylesheet.write_bytes(b"main { color: black; }")
            async with running_server(root, http_port=0, reload_port=0, interval=0.02) as ports:
                port, reload_port = ports
                status, headers, body = await asyncio.to_thread(request, port, "GET", "/")
                self.assertEqual(status, 200)
                self.assertIn(original.encode(), body)
                self.assertIn(f'src="{reload_script_url(reload_port)}"'.encode(), body)
                self.assertEqual(int(headers["Content-Length"]), len(body))
                self.assertIn("no-store", headers["Cache-Control"])
                code, head, empty = await asyncio.to_thread(request, port, "HEAD", "/index.html")
                self.assertEqual((code, head["Content-Length"], empty), (200, headers["Content-Length"], b""))
                code, _, css = await asyncio.to_thread(request, port, "GET", "/site.css")
                self.assertEqual((code, css), (200, b"main { color: black; }"))
                url = f"ws://{HOST}:{reload_port}"
                async with connect(url) as first:
                    async with connect(url) as second:
                        rewrite(stylesheet, "main { color: blue; }")
                        received = await asyncio.wait_for(asyncio.gather(first.recv(), second.recv()), 3)
                        self.assertEqual(received, ["css:/site.css", "css:/site.css"])
                    rewrite(page, "<main>changed</main>")
                    self.assertEqual(await asyncio.wait_for(first.recv(), 3), "reload")

            for port in ports:
                with socket.socket() as connection:
                    connection.settimeout(1)
                    self.assertNotEqual(connection.connect_ex((HOST, port)), 0)

    async def test_reloads_on_watched_file_creation_and_deletion(self):
        for operation in ("create", "delete"):
            with self.subTest(operation=operation), TemporaryDirectory() as directory:
                root = Path(directory)
                asset = root / "fixture.js"
                if operation == "delete":
                    asset.write_text("const existing = true;", encoding="utf-8")
                async with running_server(root, http_port=0, reload_port=0, interval=0.02) as (_, port):
                    async with connect(f"ws://{HOST}:{port}") as client:
                        (root / "ignored.txt").write_text("not watched", encoding="utf-8")
                        with self.assertRaises(TimeoutError):
                            await asyncio.wait_for(client.recv(), 0.15)
                        if operation == "create":
                            asset.write_text("const added = true;", encoding="utf-8")
                        else:
                            asset.unlink()
                        self.assertEqual(await asyncio.wait_for(client.recv(), 1.5), "reload")


    async def test_module_is_served_and_reloads_when_only_its_contents_change(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / "fixture.mjs"
            module.write_text("export const message = 'before';", encoding="utf-8")
            (root / "index.html").write_text(
                '<script type="module" src="/fixture.mjs"></script>', encoding="utf-8",
            )
            async with running_server(root, http_port=0, reload_port=0, interval=0.02) as (port, ws):
                status, headers, body = await asyncio.to_thread(request, port, "GET", "/fixture.mjs")
                self.assertEqual((status, body), (200, b"export const message = 'before';"))
                self.assertEqual(headers["Content-type"], "text/javascript")
                async with connect(f"ws://{HOST}:{ws}") as client:
                    rewrite(module, "export const message = 'after';")
                    self.assertEqual(await asyncio.wait_for(client.recv(), 1.5), "reload")
                status, _, body = await asyncio.to_thread(request, port, "GET", "/fixture.mjs")
                self.assertEqual((status, body), (200, b"export const message = 'after';"))

    async def test_uppercase_html_files_load_client_and_reload_on_edit(self):
        page_bytes = b"<!doctype html><main>Uppercase suffix fixture</main>"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            files = [root / name for name in ("REPORT.HTML", "notes.HtM")]
            for path in files:
                path.write_bytes(page_bytes)
            async with running_server(root, http_port=0, reload_port=0, interval=0.02) as (http, reload):
                async with connect(f"ws://{HOST}:{reload}") as client:
                    for path in files:
                        with self.subTest(name=path.name):
                            url = f"/{path.name}?preview=1"
                            status, headers, body = await asyncio.to_thread(request, http, "GET", url)
                            self.assertEqual(status, 200)
                            self.assertTrue(body.startswith(page_bytes))
                            self.assertIn(f'src="{reload_script_url(reload)}"'.encode(), body)
                            content_type = next(value for key, value in headers.items()
                                                if key.lower() == "content-type")
                            self.assertEqual(content_type, "text/html")
                            status, head, empty = await asyncio.to_thread(request, http, "HEAD", url)
                            self.assertEqual((status, head["Content-Length"], empty),
                                             (200, str(len(body)), b""))
                            rewrite(path, "<!doctype html><main>Edited fixture</main>")
                            self.assertEqual(await asyncio.wait_for(client.recv(), 3), "reload")
            async with running_server(root, http_port=0, reload_enabled=False) as (http, _):
                for path in files:
                    status, _, body = await asyncio.to_thread(request, http, "GET", f"/{path.name}")
                    self.assertEqual((status, body), (200, path.read_bytes()))

    async def test_htm_entry_loads_reload_script_and_reloads_on_edit(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            page = root / "index.htm"
            original = b"<main>synthetic .htm page</main>"
            page.write_bytes(original)
            (root / "nested").mkdir()
            (root / "nested" / "index.htm").write_bytes(original)
            async with running_server(root, http_port=0, reload_port=0, interval=0.02) as (port, ws):
                address = f'src="{reload_script_url(ws)}"'.encode()
                for path in ("/", "/index.htm", "/nested/"):
                    with self.subTest(path=path):
                        status, headers, body = await asyncio.to_thread(request, port, "GET", path)
                        head_status, head, empty = await asyncio.to_thread(request, port, "HEAD", path)
                        self.assertEqual((status, head_status, empty), (200, 200, b""))
                        self.assertEqual(int(headers["Content-Length"]), len(body))
                        self.assertEqual(head["Content-Length"], headers["Content-Length"])
                        self.assertTrue(body.startswith(original))
                        self.assertEqual(body.count(address), 1)
                status, headers, _ = await asyncio.to_thread(request, port, "GET", "/nested?view=demo")
                self.assertEqual((status, headers["Location"]), (301, "/nested/?view=demo"))
                self.assertEqual(page.read_bytes(), original)
                async with connect(f"ws://{HOST}:{ws}") as client:
                    rewrite(page, "<main>changed .htm</main>")
                    self.assertEqual(await asyncio.wait_for(client.recv(), 1.5), "reload")

    async def test_cli_can_run_two_independent_projects(self):
        with TemporaryDirectory() as directory:
            parent = Path(directory)
            one, two = parent / "first site", parent / "second site"
            one.mkdir()
            two.mkdir()
            first_page, second_page = one / "index.html", two / "index.html"
            first_page.write_text("<main>first fixture</main>", encoding="utf-8")
            second_page.write_text("<main>second fixture</main>", encoding="utf-8")
            async with run_preview(one, parent) as (first_http, first_ws):
                async with run_preview(two, parent) as (second_http, second_ws):
                    self.assertEqual(len({first_http, first_ws, second_http, second_ws}), 4)
                    for http_port, ws_port, label in ((first_http, first_ws, b"first fixture"),
                                                       (second_http, second_ws, b"second fixture")):
                        status, _, body = await asyncio.to_thread(request, http_port, "GET", "/")
                        self.assertEqual(status, 200)
                        self.assertIn(label, body)
                        self.assertIn(f'src="{reload_script_url(ws_port)}"'.encode(), body)
                    async with connect(f"ws://{HOST}:{first_ws}") as first:
                        async with connect(f"ws://{HOST}:{second_ws}") as second:
                            rewrite(first_page, "<main>updated first fixture</main>")
                            self.assertEqual(await asyncio.wait_for(first.recv(), 4), "reload")
                            with self.assertRaises(TimeoutError):
                                await asyncio.wait_for(second.recv(), 0.2)

            for port in (first_http, first_ws, second_http, second_ws):
                with socket.socket() as connection:
                    connection.settimeout(1)
                    self.assertNotEqual(connection.connect_ex((HOST, port)), 0)

    async def test_cli_identifies_which_port_is_unavailable(self):
        with TemporaryDirectory() as directory, socket.socket() as occupied:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            occupied.bind((HOST, 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            for http, reload, extra, listener, option in (
                (port, 0, (), "HTTP", "--port"),
                (0, port, (), "WebSocket reload", "--reload-port"),
                (port, 0, ("--no-reload",), "HTTP", "--port"),
            ):
                with self.subTest(listener=listener, extra=extra):
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [sys.executable, str(SCRIPT), "--directory", directory, "--port", str(http),
                         "--reload-port", str(reload), *extra],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual((result.returncode, result.stdout), (1, ""))
                    self.assertIn(f"{listener} listener at {HOST}:{port} ({option})", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    async def test_http_startup_failure_closes_the_reload_listener(self):
        started = []

        @asynccontextmanager
        async def capture_server(*args):
            async with serve(*args) as server:
                started.append(server)
                yield server

        with TemporaryDirectory() as directory, socket.socket() as occupied:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            occupied.bind((HOST, 0))
            occupied.listen()
            with patch("websockets.asyncio.server.serve", side_effect=capture_server):
                with self.assertRaisesRegex(OSError, "HTTP listener"):
                    async with running_server(Path(directory), http_port=occupied.getsockname()[1],
                                              reload_port=0):
                        self.fail("HTTP startup should not succeed")
            self.assertEqual(len(started), 1)
            self.assertFalse(started[0].sockets)

    async def test_cli_help_and_validation_do_not_start_listeners(self):
        async def invoke(*arguments):
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(SCRIPT), *arguments,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
                return process.returncode, stdout, stderr
            finally:
                if process.returncode is None:
                    process.terminate()
                    await asyncio.wait_for(process.wait(), 5)

        code, stdout, _ = await invoke("--help")
        self.assertEqual(code, 0)
        self.assertIn(b"--reload-port", stdout)
        self.assertNotIn(b"Serving at", stdout)
        for args, message in ((("--port", "65536"), b"0 to 65535"),
                              (("--reload-port", "invalid"), b"0 to 65535")):
            with self.subTest(args=args):
                code, stdout, stderr = await invoke(*args)
                self.assertEqual((code, stdout), (2, b""))
                self.assertIn(message, stderr)
        for invalid in ("*.json", "nested/data.json", "."):
            with self.subTest(invalid=invalid):
                code, stdout, stderr = await invoke("--watch-extension", invalid)
                self.assertEqual((code, stdout), (2, b""))
                self.assertIn(b"file suffix", stderr)
        for invalid in ("0", "-1", "nan", "inf", "61", "fast"):
            with self.subTest(invalid=invalid):
                code, stdout, stderr = await invoke("--watch-interval", invalid)
                self.assertEqual((code, stdout), (2, b""))
                self.assertIn(b"0.1 to 60 seconds", stderr)
        with TemporaryDirectory() as directory:
            missing = str(Path(directory) / "missing")
            code, stdout, stderr = await invoke("--directory", missing)
            self.assertEqual((code, stdout), (2, b""))
            self.assertIn(b"existing directory", stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for the injected client test")
    async def test_injected_client_reconnects_with_bounded_backoff(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index.html").write_text("<main>reload fixture</main>", encoding="utf-8")
            async with running_server(root, http_port=0, reload_port=0) as (port, ws):
                status, _, body = await asyncio.to_thread(request, port, "GET", "/")
                route = reload_script_url(ws)
                self.assertEqual(status, 200)
                self.assertIn(f'src="{route}"'.encode(), body)
                code, headers, script = await asyncio.to_thread(request, port, "GET", route)
                head_code, head, empty = await asyncio.to_thread(request, port, "HEAD", route)
                self.assertEqual((code, head_code, empty), (200, 200, b""))
                self.assertEqual(headers["Content-type"], "text/javascript")
                self.assertEqual(int(headers["Content-Length"]), len(script))
                self.assertEqual(head["Content-Length"], headers["Content-Length"])
                self.assertNotIn(b"<script", script)
                self.assertIn(f"ws://{HOST}:{ws}".encode(), script)
            result = await asyncio.to_thread(
                subprocess.run, ["node", "-e", RELOAD_CLIENT_HARNESS],
                input=script.decode(), capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    async def test_watcher_skips_tooling_directories_but_still_serves_assets(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ignored = []
            for relative in (".git", "node_modules", "packages/app/node_modules", ".venv", "src/__pycache__"):
                folder = root / relative / "subdirectory"
                folder.mkdir(parents=True)
                file = folder / "fixture.js"
                file.write_text("const fixture = 1;", encoding="utf-8")
                ignored.append(file)
            app = root / "src" / "app.mjs"
            app.write_text("export const fixture = 1;", encoding="utf-8")
            near_match = root / "node_modules_demo" / "app.js"
            near_match.parent.mkdir()
            near_match.write_text("const projectFile = true;", encoding="utf-8")

            async with running_server(root, http_port=0, reload_port=0, interval=0.02) as (port, ws):
                async with connect(f"ws://{HOST}:{ws}") as client:
                    for file in ignored:
                        rewrite(file, "const fixture = 2;")
                    with self.assertRaises(TimeoutError):
                        await asyncio.wait_for(client.recv(), 0.2)
                    self.assertEqual(set(watched_snapshot(root)), {str(app), str(near_match)})
                    status, _, body = await asyncio.to_thread(
                        request, port, "GET", "/node_modules/subdirectory/fixture.js",
                    )
                    self.assertEqual((status, body), (200, b"const fixture = 2;"))
                    rewrite(app, "export const fixture = 2;")
                    self.assertEqual(await asyncio.wait_for(client.recv(), 2), "reload")

    async def test_cli_adds_watch_extensions_for_only_that_preview(self):
        with TemporaryDirectory() as directory:
            parent = Path(directory)
            default, custom = parent / "default", parent / "custom"
            for root in (default, custom):
                root.mkdir()
                (root / "data.json").write_text('{"value":1}', encoding="utf-8")
                (root / "diagram.SVG").write_text("<svg/>", encoding="utf-8")
                (root / "index.html").write_text("<main>unchanged</main>", encoding="utf-8")
            async with run_preview(default, parent) as (default_http, default_ws):
                async with run_preview(custom, parent, "--watch-extension", ".JSON",
                                       "--watch-extension", "svg") as (custom_http, custom_ws):
                    for port in (default_http, custom_http):
                        status, _, body = await asyncio.to_thread(request, port, "GET", "/data.json")
                        self.assertEqual((status, body), (200, b'{"value":1}'))
                    async with connect(f"ws://{HOST}:{default_ws}") as default_client:
                        async with connect(f"ws://{HOST}:{custom_ws}") as custom_client:
                            rewrite(default / "data.json", '{"value":2}')
                            rewrite(custom / "data.json", '{"value":2}')
                            self.assertEqual(await asyncio.wait_for(custom_client.recv(), 4), "reload")
                            with self.assertRaises(TimeoutError):
                                await asyncio.wait_for(default_client.recv(), 0.2)
                            rewrite(custom / "diagram.SVG", "<svg><title>Updated</title></svg>")
                            self.assertEqual(await asyncio.wait_for(custom_client.recv(), 4), "reload")
                            rewrite(custom / "index.html", "<main>changed</main>")
                            self.assertEqual(await asyncio.wait_for(custom_client.recv(), 4), "reload")

    async def test_reloads_after_replacement_with_preserved_mtime(self):
        original = b"export default 1;"
        cases = (
            ("new size", b"export default 123;"),
            ("same size", b"export default 2;"),
        )
        for label, content in cases:
            with self.subTest(label=label), TemporaryDirectory() as directory:
                root = Path(directory)
                module = root / "fixture.mjs"
                module.write_bytes(original)
                stamp = module.stat()
                replacement = root / "replacement.tmp"
                replacement.write_bytes(content)
                os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                before = replacement.stat()
                self.assertEqual(before.st_mtime_ns, stamp.st_mtime_ns)
                if label == "same size":
                    self.assertEqual(stamp.st_size, before.st_size)
                    if not before.st_ino or not stamp.st_ino or before.st_ino == stamp.st_ino:
                        self.skipTest("stable file identities are unavailable")
                async with running_server(root, http_port=0, reload_port=0, interval=0.02) as (port, ws):
                    async with connect(f"ws://{HOST}:{ws}") as client:
                        os.replace(replacement, module)
                        self.assertEqual(module.stat().st_mtime_ns, stamp.st_mtime_ns)
                        self.assertEqual(await asyncio.wait_for(client.recv(), 1.5), "reload")
                    status, _, data = await asyncio.to_thread(request, port, "GET", "/fixture.mjs")
                    self.assertEqual((status, data), (200, content))

    async def test_static_cli_without_third_party_dependencies(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            page = b"<!doctype html><main>Standard library preview</main>"
            (root / "index.html").write_bytes(page)
            async with run_preview(root, root, "--no-reload", expect_reload=False,
                                   python_options=("-I", "-S")) as (port, ws):
                self.assertIsNone(ws)
                status, _, body = await asyncio.to_thread(request, port, "GET", "/")
                self.assertEqual((status, body), (200, page))

            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-I", "-S", str(SCRIPT), "--directory", str(root), "--port", "0",
                 "--reload-port", "0"],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("python -m pip install -r requirements.txt", result.stderr)
            self.assertIn("--no-reload", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    async def test_static_preview_serves_original_bytes_and_skips_reload_work(self):
        with TemporaryDirectory() as directory, socket.socket() as reserved:
            root = Path(directory)
            page = "<main>తెలుగు static</main>\r\n".encode()
            (root / "index.html").write_bytes(page)
            reserved.bind((HOST, 0))
            reserved.listen()
            occupied = reserved.getsockname()[1]
            async with run_preview(root, root, "--no-reload", "--reload-port", str(occupied),
                                   expect_reload=False) as (http, ws):
                self.assertIsNone(ws)
                status, headers, body = await asyncio.to_thread(request, http, "GET", "/")
                self.assertEqual((status, body), (200, page))
                self.assertEqual(int(headers["Content-Length"]), len(page))
                head, _, empty = await asyncio.to_thread(request, http, "HEAD", "/")
                self.assertEqual((head, empty), (200, b""))
                script_status, _, _ = await asyncio.to_thread(request, http, "GET", reload_script_url(occupied))
                self.assertEqual(script_status, 404)

            with patch("dev_server.watched_snapshot", side_effect=AssertionError("static mode scanned files")):
                async with running_server(root, http_port=0, reload_port=occupied,
                                          reload_enabled=False) as (http, ws):
                    self.assertIsNone(ws)
                    _, _, body = await asyncio.to_thread(request, http, "GET", "/")
                    self.assertEqual(body, page)

    async def test_watch_interval_cli_reaches_server_startup(self):
        class StartupReached(Exception):
            pass

        with TemporaryDirectory() as directory:
            for options, interval, reload_enabled in (
                ([], 1.0, True),
                (["--watch-interval", "0.25"], 0.25, True),
                (["--watch-interval", "15", "--no-reload"], 15.0, False),
            ):
                with self.subTest(options=options):
                    with patch("dev_server.running_server", side_effect=StartupReached) as startup:
                        with self.assertRaises(StartupReached):
                            await asyncio.to_thread(main, ["--directory", directory, *options])
                        startup.assert_called_once()
                        self.assertEqual(startup.call_args.kwargs["interval"], interval)
                        self.assertEqual(startup.call_args.kwargs["reload_enabled"], reload_enabled)


if __name__ == "__main__":
    unittest.main()
