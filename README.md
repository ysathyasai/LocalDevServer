# LocalDevServer

Serve a static project on your computer and reload browser tabs when a watched HTML, CSS or JavaScript file (`.html`, `.htm`, `.css`, `.js`, `.mjs`) is created, edited or removed. The server listens only on loopback. It is for local development, not public hosting.

## Quickstart

Use Python 3.11 or later. In a virtual environment, install the one runtime dependency:

```sh
python -m pip install -r requirements.txt
```

Run the script **from the folder you want to serve**:

```sh
python /path/to/LocalDevServer/dev_server.py
```

Open http://127.0.0.1:8000 and create, edit or remove a watched project file. The browser reload connection uses port 8765. Stop the server with Ctrl+C. The server does not modify any project files.

## Tests

From the repository, run `python -m unittest -v`. The test uses temporary files, real loopback HTTP and WebSocket connections, and automatically assigned ports.

MIT licensed. Original project by Adithya.
