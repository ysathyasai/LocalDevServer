# LocalDevServer

Serve a static project on your computer and reload browser tabs when a watched HTML, CSS or JavaScript file (`.html`, `.htm`, `.css`, `.js`, `.mjs`) is created, edited or removed. File suffix matching is case-insensitive; opening a file like `REPORT.HTML` directly enables live reload too. The server listens only on loopback. It is for local development, not public hosting.

## Quickstart

Use Python 3.11 or later. In a virtual environment, install the one dependency for live reload:

```sh
python -m pip install -r requirements.txt
```

Run the script **from the folder you want to serve**:

```sh
python /path/to/LocalDevServer/dev_server.py
```

Open http://127.0.0.1:8000 and create, edit or remove a watched project file. The browser reload connection uses port 8765. An open page retries the connection after a server restart if the reload port stays the same. Stop the server with Ctrl+C. The server does not modify any project files. The reload watcher skips `.git`, `node_modules`, `.venv` and `__pycache__` directories, including nested copies. This only affects what triggers reload; ordinary HTTP file serving is unchanged. The watcher compares timestamps, sizes and available file identities without reading file contents. A same-size edit made in place with a preserved timestamp may still need a manual refresh.

### Choose a project or ports

```sh
python /path/to/LocalDevServer/dev_server.py --directory "/path/to/my site" --port 8081 --reload-port 8766
```

Leave the options out to keep the current directory and ports 8000/8765. Pass `0` to either port option to let the OS select an available port, then open the printed HTTP address. Both listeners remain on `127.0.0.1`. If a listener cannot start, the error names its address and the option to change: `--port` for HTTP or `--reload-port` for live reload.

### Watch additional file types

```sh
python /path/to/LocalDevServer/dev_server.py --watch-extension .json --watch-extension svg
```

Extensions are case-insensitive, the leading dot is optional, and these options add to the defaults. They do not change which static files HTTP can serve or cause the watcher to enter excluded tooling folders.

The reload client is a same-origin JavaScript resource. LocalDevServer reserves its exact `/__localdevserver__/reload.js?port=...` URL, without writing it to disk. If the page has a Content Security Policy, the browser still enforces it, including any restrictions on WebSocket connections.

### Adjust reload polling

The watcher scans once per second by default. Use `--watch-interval 0.25` for more frequent scans or `--watch-interval 5` for fewer. The accepted range is 0.1 to 60 seconds. This is the time between scans, not a promise of a particular refresh speed.

### Refresh a stylesheet without losing page state

Editing one existing CSS file refreshes it in place if the page links it directly as a same-origin stylesheet without an integrity attribute. Other changes, missing links, or a failed stylesheet refresh still reload the page.

### Static preview without live reload

Use `--no-reload` to serve the original page bytes without injecting a script, starting the watcher, or opening a WebSocket listener. Static mode works with the Python standard library alone. Only the HTTP port is used in this mode; `--reload-port`, `--watch-extension` and `--watch-interval` have no effect.

## Tests

From the repository, run `python -m unittest -v`. The test uses temporary files, real loopback HTTP and WebSocket connections, and automatically assigned ports. With Node.js installed, it also checks the JavaScript sent by the server using simulated socket and timer events.

The Linux CI job also opens a temporary project in headless Chrome and checks that editing a JavaScript module and stylesheet updates the page without a manual refresh. To run it locally with Chrome already installed, install `playwright==1.62.0` in your test environment and run `python test_browser_reload.py`.

MIT licensed. Original project by Adithya.

GitHub Actions runs the loopback suite on Python 3.11 (Linux) and 3.12 (Linux and Windows). The Linux 3.12 job also runs the Chrome integration checks.
