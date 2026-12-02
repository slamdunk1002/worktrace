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
from .ui.main_window import MainWindow
from .ui.styles import APP_STYLESHEET


SERVER_NAME = f"worktrace-single-instance-{os.getuid()}"


def _notify_existing_instance() -> bool:
    sock = QLocalSocket()
    sock.connectToServer(SERVER_NAME)
    if sock.waitForConnected(400):
        sock.write(b"SHOW")
        sock.flush()
        sock.waitForBytesWritten(400)
        sock.disconnectFromServer()
        return True
    return False


def main(argv: list[str] | None = None) -> int:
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
            conn.close()
        window.bring_to_front()

    server.newConnection.connect(_on_new_connection)

    if not args.minimized and not window.config.start_minimized:
        window.show()

    exit_code = app.exec_()
    server.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
