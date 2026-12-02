"""Entry point for WorkTrace with single-instance lock."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from PyQt5.QtWidgets import QApplication

from . import APP_DISPLAY_NAME, APP_NAME
from .logging_utils import get_logger, setup_logging
from .ui.main_window import MainWindow
from .ui.styles import APP_STYLESHEET


SERVER_NAME = f"worktrace-single-instance-{os.getuid()}"
_logger = get_logger(__name__)


def _notify_existing_instance(server_name: str = SERVER_NAME, ack_timeout_ms: int = 600) -> bool:
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if sock.waitForConnected(400):
        sock.write(b"SHOW")
        sock.flush()
        sock.waitForBytesWritten(400)
        ack_ok = False
        if sock.waitForReadyRead(ack_timeout_ms):
            ack_ok = bytes(sock.readAll()).startswith(b"OK")
        if not ack_ok:
            msg = (
                "⚠️ 检测到已有 WorkTrace 进程正在运行但未响应（可能被终端 Ctrl+Z 挂起或阻塞）。\n"
                "   请检查运行：ps aux | grep worktrace\n"
                "   如需恢复请在原终端执行 fg，或强制结束：kill -9 <PID>"
            )
            _logger.warning("Existing WorkTrace instance connected on %s but did not ACK", server_name)
            print(msg, file=sys.stderr)
        sock.disconnectFromServer()
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description=APP_DISPLAY_NAME)
    parser.add_argument("--minimized", action="store_true", help="启动后直接隐藏到系统托盘")
    args = parser.parse_args(argv)

    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QApplication(["worktrace"] + sys.argv[1:])
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_DISPLAY_NAME)
    app.setDesktopFileName("worktrace")
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(APP_STYLESHEET)

    # Single-instance check: if already running, focus existing window
    if _notify_existing_instance():
        return 0

    QLocalServer.removeServer(SERVER_NAME)
    server = QLocalServer()
    server.listen(SERVER_NAME)

    project_root = Path(__file__).resolve().parent.parent
    window = MainWindow(project_root=project_root)

    def _on_new_connection() -> None:
        conn = server.nextPendingConnection()
        if conn:
            conn.waitForReadyRead(200)
            conn.readAll()
            conn.write(b"OK")
            conn.flush()
            conn.waitForBytesWritten(200)
            conn.close()
        window.bring_to_front()

    server.newConnection.connect(_on_new_connection)
    app.aboutToQuit.connect(window._cleanup_before_exit)

    if not args.minimized and not window.config.start_minimized:
        window.show()

    exit_code = app.exec_()
    server.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
