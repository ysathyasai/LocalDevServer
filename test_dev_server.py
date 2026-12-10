import asyncio
from http.client import HTTPConnection
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest

from websockets.asyncio.client import connect

from dev_server import HOST, running_server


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


class LocalServerTests(unittest.IsolatedAsyncioTestCase):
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
                self.assertIn(f"ws://{HOST}:{reload_port}".encode(), body)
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
                        self.assertEqual(received, ["reload", "reload"])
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



if __name__ == "__main__":
    unittest.main()
