"""Desktop Native GUI launcher for Canon G640 micro-RIP using pywebview and macOS WebKit."""

import socket
import threading
import time
import uvicorn
import webview
from .server import app


def _is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((host, port)) == 0


def launch_desktop_gui(host: str = "127.0.0.1", port: int = 8640):
    """
    Launch native macOS desktop application window.
    Spawns background ASGI server and embeds UI in native Cocoa / WKWebView.
    """
    if not _is_port_in_use(port, host):
        config = uvicorn.Config(app, host=host, port=port, log_level="warning")
        server = uvicorn.Server(config)
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        retries = 30
        while retries > 0 and not _is_port_in_use(port, host):
            time.sleep(0.1)
            retries -= 1

    window = webview.create_window(
        title="Canon PIXMA G640 Micro-RIP",
        url=f"http://{host}:{port}",
        width=1320,
        height=880,
        min_size=(1080, 720),
        background_color="#1c1c1e",
        text_select=False,
    )

    webview.start(debug=False)
