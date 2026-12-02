"""Programmatic icons for app window, desktop entry, and Ubuntu system tray."""

from __future__ import annotations

from pathlib import Path
from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QBrush, QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap


def render_app_pixmap(size: int = 128, status_dot: str | None = None) -> QPixmap:
    """Render a crisp rounded-square WorkTrace icon with optional status dot ('active'|'paused')."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)

    margin = size * 0.06
    rect = QRectF(margin, margin, size - 2 * margin, size - 2 * margin)
    radius = size * 0.24

    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0.0, QColor("#4F46E5"))
    grad.setColorAt(1.0, QColor("#2563EB"))

    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    p.fillPath(path, QBrush(grad))

    # Draw stylized pulse / W-trace waveform inside
    pen = QPen(QColor("#FFFFFF"))
    pen.setWidthF(max(2.0, size * 0.095))
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)

    pts = [
        QPointF(size * 0.20, size * 0.54),
        QPointF(size * 0.34, size * 0.54),
        QPointF(size * 0.43, size * 0.32),
        QPointF(size * 0.54, size * 0.70),
        QPointF(size * 0.65, size * 0.42),
        QPointF(size * 0.73, size * 0.54),
        QPointF(size * 0.82, size * 0.54),
    ]
    wave = QPainterPath(pts[0])
    for pt in pts[1:]:
        wave.lineTo(pt)
    p.drawPath(wave)

    if status_dot in ("active", "paused"):
        dot_r = size * 0.17
        cx = size * 0.80
        cy = size * 0.80
        # White border ring
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QPointF(cx, cy), dot_r + size * 0.04, dot_r + size * 0.04)
        dot_color = QColor("#22C55E") if status_dot == "active" else QColor("#F59E0B")
        p.setBrush(dot_color)
        p.drawEllipse(QPointF(cx, cy), dot_r, dot_r)

    p.end()
    return pm


def make_app_icon() -> QIcon:
    icon = QIcon()
    for sz in (32, 64, 128):
        icon.addPixmap(render_app_pixmap(sz))
    return icon


def make_tray_icon(recording: bool = True) -> QIcon:
    dot = "active" if recording else "paused"
    icon = QIcon()
    for sz in (24, 32, 48):
        icon.addPixmap(render_app_pixmap(sz, status_dot=dot))
    return icon


def ensure_desktop_icon_file(target_path: Path) -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if not target_path.exists():
        pm = render_app_pixmap(128)
        pm.save(str(target_path), "PNG")
    return target_path
