"""Logging setup and secure directory helpers for WorkTrace."""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

_CONFIGURED = False


def ensure_secure_dir(path: Path) -> None:
    """Create directory if needed and restrict permissions to owner-only (0700)."""
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def setup_logging(log_file: Optional[Path] = None, level: int = logging.INFO) -> logging.Logger:
    """Configure rotating file logging under ~/.local/share/worktrace/worktrace.log."""
    global _CONFIGURED
    root_logger = logging.getLogger("worktrace")
    if _CONFIGURED:
        return root_logger

    root_logger.setLevel(level)
    target = log_file or (Path.home() / ".local" / "share" / "worktrace" / "worktrace.log")
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        ensure_secure_dir(target.parent)
        handler = RotatingFileHandler(
            str(target),
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(formatter)
        root_logger.addHandler(handler)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except OSError:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        root_logger.addHandler(stream_handler)

    _CONFIGURED = True
    return root_logger


def get_logger(name: str) -> logging.Logger:
    """Return a child logger under the 'worktrace' namespace."""
    if name.startswith("worktrace"):
        return logging.getLogger(name)
    return logging.getLogger(f"worktrace.{name}")
