"""Standalone native Desktop GUI launcher for PowerBI KPI Maker.

Uses Microsoft Edge WebView2 (via pywebview) with an embedded FastAPI/uvicorn backend
running silently on a local loopback port — no separate browser tab or terminal required.
"""

from __future__ import annotations

import multiprocessing
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(url: str, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _icon_path() -> str | None:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    p = base / "assets" / "app_icon.ico"
    return str(p) if p.exists() else None


def main() -> None:
    # Required for ProcessPoolExecutor multi-core CSV scanning inside a frozen Windows .exe
    multiprocessing.freeze_support()

    # Guard stdio streams when running as a --noconsole windowed executable
    if sys.stdout is None:
        sys.stdout = open("nul", "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open("nul", "w", encoding="utf-8")

    import uvicorn
    import webview
    from app.main import app as fastapi_app

    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"

    # log_config=None avoids crashes when packaged with --noconsole (stdout/stderr are None)
    config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # safe inside background thread

    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()

    if not _wait_for_server(f"{base_url}/api/health", timeout_s=15.0):
        raise RuntimeError("Failed to start embedded PowerBI KPI Maker backend server.")

    # Enable native downloads (for .pbip ZIP, cleaned_data.csv, excluded_rows.csv)
    webview.settings["ALLOW_DOWNLOADS"] = True

    window = webview.create_window(
        title="PowerBI KPI Maker",
        url=base_url,
        width=1380,
        height=860,
        min_size=(980, 680),
        background_color="#F1F5F9",
        confirm_close=False,
    )

    try:
        webview.start(
            gui="edgechromium",
            icon=_icon_path(),
            debug=False,
        )
    finally:
        server.should_exit = True
        srv_thread.join(timeout=2.0)


if __name__ == "__main__":
    main()
