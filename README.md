# LocalDevServer

Serve a static project on your computer and reload browser tabs when an existing HTML, CSS or JavaScript file changes. The server listens only on loopback. It is for local development, not public hosting.

## Quickstart

Use Python 3.11 or later. In a virtual environment, install the one runtime dependency:

```sh
python -m pip install -r requirements.txt
```

Run the script **from the folder you want to serve**:

```sh
python /path/to/LocalDevServer/dev_server.py
```

Open http://127.0.0.1:8000 and edit one of your existing project files. The browser reload connection uses port 8765. Stop the server with Ctrl+C. The server does not modify any project files.

## Tests

From the repository, run `python -m unittest -v`. The test uses temporary files, real loopback HTTP and WebSocket connections, and automatically assigned ports.

MIT licensed. Original project by Adithya.
