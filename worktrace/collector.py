"""Ubuntu X11 active window collector, deep IDE/project context parser, idle detector, and session merger."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from .config import AppConfig
from .storage import Storage
from .wayland import get_active_window_wayland, get_idle_seconds_gnome_dbus


def get_session_type() -> str:
    """Return lowercase XDG_SESSION_TYPE (e.g. 'x11', 'wayland', or '')."""
    return os.environ.get("XDG_SESSION_TYPE", "").strip().lower()


def is_wayland_session() -> bool:
    """Return True if running under a Wayland desktop session."""
    return get_session_type() == "wayland"


@dataclass
class WindowSnapshot:
    app_name: str
    app_class: str
    window_title: str
    category: str
    pid: int
    project_name: str = ""
    file_name: str = ""
    is_idle: bool = False
    is_ignored: bool = False


class _XScreenSaverInfo(ctypes.Structure):
    _fields_ = [
        ("window", ctypes.c_ulong),
        ("state", ctypes.c_int),
        ("kind", ctypes.c_int),
        ("til_or_since", ctypes.c_ulong),
        ("idle", ctypes.c_ulong),
        ("event_mask", ctypes.c_ulong),
    ]


class IdleDetector:
    """Queries X11 XScreenSaver idle time via libXss.so.1 using a persistent Display handle."""

    def __init__(self) -> None:
        self._available = False
        self._lock = threading.Lock()
        self._dpy: Optional[int] = None
        self._root: int = 0
        self._info = None
        try:
            self._x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
            self._xss = ctypes.cdll.LoadLibrary("libXss.so.1")
            self._x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            self._x11.XOpenDisplay.restype = ctypes.c_void_p
            self._x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            self._x11.XDefaultRootWindow.restype = ctypes.c_ulong
            self._x11.XFree.argtypes = [ctypes.c_void_p]
            self._x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            self._xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(_XScreenSaverInfo)
            self._xss.XScreenSaverQueryInfo.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.POINTER(_XScreenSaverInfo),
            ]
            self._available = True
        except OSError:
            self._available = False

    def _ensure_display(self) -> bool:
        if not self._available or not os.environ.get("DISPLAY"):
            return False
        if not self._dpy:
            dpy = self._x11.XOpenDisplay(None)
            if not dpy:
                return False
            self._dpy = dpy
            self._root = self._x11.XDefaultRootWindow(dpy)
        if not self._info:
            info = self._xss.XScreenSaverAllocInfo()
            if not info:
                return False
            self._info = info
        return True

    def close(self) -> None:
        with self._lock:
            if self._info:
                try:
                    self._x11.XFree(self._info)
                except Exception:
                    pass
                self._info = None
            if self._dpy:
                try:
                    self._x11.XCloseDisplay(self._dpy)
                except Exception:
                    pass
                self._dpy = None

    def get_idle_seconds(self) -> float:
        if is_wayland_session():
            dbus_idle = get_idle_seconds_gnome_dbus()
            if dbus_idle is not None:
                return dbus_idle

        with self._lock:
            if self._ensure_display():
                try:
                    self._xss.XScreenSaverQueryInfo(self._dpy, self._root, self._info)
                    return float(self._info.contents.idle) / 1000.0
                except Exception:
                    # Reset handle so next poll attempts a clean reconnect
                    if self._info:
                        try:
                            self._x11.XFree(self._info)
                        except Exception:
                            pass
                        self._info = None
                    if self._dpy:
                        try:
                            self._x11.XCloseDisplay(self._dpy)
                        except Exception:
                            pass
                        self._dpy = None

        dbus_idle = get_idle_seconds_gnome_dbus()
        return dbus_idle if dbus_idle is not None else 0.0


APP_FRIENDLY_NAMES = {
    "code": "VS Code",
    "code-oss": "VS Code",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
    "antigravity": "Antigravity",
    "pycharm": "PyCharm",
    "jetbrains-pycharm": "PyCharm",
    "jetbrains-idea": "IntelliJ IDEA",
    "jetbrains-clion": "CLion",
    "gnome-terminal": "终端",
    "gnome-terminal-server": "终端",
    "tilix": "终端 (Tilix)",
    "alacritty": "终端 (Alacritty)",
    "kitty": "终端 (Kitty)",
    "wezterm": "终端 (WezTerm)",
    "konsole": "终端 (Konsole)",
    "terminator": "终端 (Terminator)",
    "google-chrome": "Google Chrome",
    "chromium": "Chromium",
    "chromium-browser": "Chromium",
    "firefox": "Firefox",
    "microsoft-edge": "Edge 浏览器",
    "brave-browser": "Brave 浏览器",
    "obsidian": "Obsidian",
    "notion": "Notion",
    "typora": "Typora",
    "libreoffice-writer": "LibreOffice Writer",
    "libreoffice-calc": "LibreOffice Calc",
    "libreoffice-impress": "LibreOffice Impress",
    "wps": "WPS 文字",
    "et": "WPS 表格",
    "wpp": "WPS 演示",
    "feishu": "飞书",
    "lark": "飞书",
    "wechat": "微信",
    "weixin": "微信",
    "dingtalk": "钉钉",
    "slack": "Slack",
    "telegramdesktop": "Telegram",
    "thunderbird": "Thunderbird 邮件",
    "org.gnome.nautilus": "文件管理器",
    "nautilus": "文件管理器",
    "rviz2": "RViz2",
    "gazebo": "Gazebo",
    "isaac-sim": "Isaac Sim",
    "blender": "Blender",
    "gimp": "GIMP",
    "figma": "Figma",
    "vlc": "VLC 播放器",
    "spotify": "Spotify",
    "worktrace": "WorkTrace 工作迹",
}

CATEGORY_RULES = [
    (
        "编程开发",
        [
            "code", "cursor", "windsurf", "antigravity", "pycharm", "idea", "clion",
            "goland", "webstorm", "sublime", "neovim", "nvim", "vim", "emacs",
            "terminal", "tilix", "alacritty", "kitty", "wezterm", "konsole",
            "terminator", "tmux", "git", "docker", "postman", "insomnia",
            "dbeaver", "rviz", "gazebo", "isaac", "matlab", "jupyter", "rstudio",
        ],
    ),
    (
        "浏览器调研",
        ["chrome", "chromium", "firefox", "edge", "brave", "opera", "vivaldi", "browser"],
    ),
    (
        "沟通协作",
        ["feishu", "lark", "wechat", "weixin", "dingtalk", "slack", "teams", "zoom", "tencent", "wemeet", "telegram", "discord", "thunderbird", "mail"],
    ),
    (
        "文档与笔记",
        ["obsidian", "notion", "typora", "libreoffice", "wps", "evince", "okular", "zotero", "xmind", "draw.io", "logseq", "pdf"],
    ),
    (
        "设计与多媒体",
        ["blender", "gimp", "inkscape", "figma", "krita", "obs", "kdenlive", "vlc", "mpv", "spotify", "eog"],
    ),
    (
        "系统与文件",
        ["nautilus", "dolphin", "thunar", "gnome-control-center", "gnome-system-monitor", "worktrace"],
    ),
]


def classify_app(app_class: str, window_title: str) -> Tuple[str, str]:
    """Return (friendly_app_name, category)."""
    key = app_class.strip().lower()
    friendly = APP_FRIENDLY_NAMES.get(key)
    if not friendly:
        for k, v in APP_FRIENDLY_NAMES.items():
            if k and (key == k or key.startswith(k + "-") or key.endswith("." + k)):
                friendly = v
                break
    if not friendly:
        friendly = app_class.strip() or "未知应用"

    combined = f"{key} {window_title.lower()}"
    if any(b in key for b in ("chrome", "chromium", "firefox", "edge", "brave")):
        if any(w in combined for w in ("github", "gitlab", "stackoverflow", "pull request", "merge request", "localhost:", "127.0.0.1")):
            return friendly, "编程开发"
        if any(w in combined for w in ("飞书文档", "语雀", "notion", "google docs", "腾讯文档", "confluence", "jira")):
            return friendly, "文档与笔记"
        return friendly, "浏览器调研"

    for cat, keywords in CATEGORY_RULES:
        if any(kw in key for kw in keywords):
            return friendly, cat
    return friendly, "其他"


_VSCODE_SUFFIX_RE = re.compile(
    r"\s*[-–—]\s*(Visual Studio Code|Code - OSS|Cursor|Windsurf|Antigravity).*$",
    re.IGNORECASE,
)
_REMOTE_TAG_RE = re.compile(r"\s*\[(SSH|WSL|Dev Container|Remote)[^\]]*\]", re.IGNORECASE)
_TERM_PATH_RE = re.compile(r"(?:[^:]+:\s*)?([~/][^\s]+)$")
_GITHUB_REPO_RE = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")


def extract_window_context(app_name: str, app_class: str, window_title: str) -> Tuple[str, str]:
    """
    Parse structured (project_name, file_name) from IDE, terminal, and browser window titles.
    """
    title = window_title.strip()
    if not title or title == "(无标题)":
        return "", ""

    cls_low = app_class.lower()
    app_low = app_name.lower()

    # 1. VS Code / Cursor / Windsurf / Antigravity
    if any(k in cls_low or k in app_low for k in ("code", "cursor", "windsurf", "antigravity")):
        clean = re.sub(r"^[●•*]\s*", "", title)
        clean = _VSCODE_SUFFIX_RE.sub("", clean).strip()
        parts = [p.strip() for p in clean.split(" - ") if p.strip()]
        if len(parts) >= 2:
            file_part = parts[0]
            proj_part = _REMOTE_TAG_RE.sub("", parts[1]).strip()
            # Ignore generic tabs like "Welcome" / "Settings" as file names
            if file_part.lower() in ("welcome", "get started", "settings", "extensions"):
                return proj_part, ""
            return proj_part, file_part
        if len(parts) == 1:
            proj_part = _REMOTE_TAG_RE.sub("", parts[0]).strip()
            return proj_part, ""

    # 2. JetBrains IDEs (e.g. "my_project – main.py" or "my_project [~/path] – src/a.py")
    if "jetbrains" in cls_low or any(k in app_low for k in ("pycharm", "clion", "intellij", "goland", "webstorm")):
        parts = re.split(r"\s+[–—-]\s+", title, maxsplit=1)
        if len(parts) == 2:
            proj = re.sub(r"\s*\[[^\]]+\]", "", parts[0]).strip()
            fname = parts[1].strip()
            return proj, fname

    # 3. Terminals (e.g. "user@host: ~/ros2_ws/ros2_lcm_bridge")
    if "terminal" in cls_low or "终端" in app_name or any(k in cls_low for k in ("kitty", "alacritty", "wezterm", "tilix", "konsole", "terminator")):
        m = _TERM_PATH_RE.search(title)
        if m:
            path_str = m.group(1).rstrip("/")
            if path_str in ("~", "/"):
                return "", ""
            folder = os.path.basename(path_str)
            ignored_folders = {"home", Path.home().name, os.environ.get("USER", "")}
            if folder and folder not in ignored_folders:
                return folder, ""

    # 4. Browsers (detect GitHub/GitLab repo like "· owner/repo" or titles mentioning GitHub/GitLab)
    if any(k in cls_low for k in ("chrome", "chromium", "firefox", "edge", "brave")):
        if "github" in title.lower() or "gitlab" in title.lower() or "·" in title:
            m = _GITHUB_REPO_RE.search(title)
            if m:
                return m.group(1), ""

    # 5. Document editors (Obsidian / Typora / LibreOffice / WPS)
    if any(k in cls_low for k in ("obsidian", "typora", "libreoffice", "wps", "notion")):
        parts = re.split(r"\s+[-–—]\s+", title)
        if len(parts) >= 2:
            return parts[-2].strip() if "obsidian" in cls_low and len(parts) >= 3 else "", parts[0].strip()

    return "", ""


def _unescape_xprop_string(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
    s = s.replace('\\"', '"').replace("\\\\", "\\")
    return s


def parse_xprop_output(output: str) -> Tuple[str, str, int]:
    """Parse WM_CLASS, _NET_WM_NAME / WM_NAME, and _NET_WM_PID from xprop output."""
    app_class = ""
    net_wm_name = ""
    wm_name = ""
    pid = 0

    for line in output.splitlines():
        line = line.strip()
        if line.startswith("WM_CLASS(") and "=" in line:
            rhs = line.split("=", 1)[1].strip()
            parts = re.findall(r'"((?:[^"\\]|\\.)*)"', rhs)
            if parts:
                app_class = parts[-1] if len(parts) >= 2 else parts[0]
        elif line.startswith("_NET_WM_NAME(") and "=" in line:
            rhs = line.split("=", 1)[1].strip()
            net_wm_name = _unescape_xprop_string(rhs)
        elif line.startswith("WM_NAME(") and "=" in line:
            rhs = line.split("=", 1)[1].strip()
            wm_name = _unescape_xprop_string(rhs)
        elif line.startswith("_NET_WM_PID(") and "=" in line:
            rhs = line.split("=", 1)[1].strip()
            try:
                pid = int(rhs)
            except ValueError:
                pid = 0

    title = net_wm_name or wm_name
    return app_class, title, pid


def get_active_window_id_x11() -> Optional[int]:
    """Return integer X11 window ID of _NET_ACTIVE_WINDOW, or None."""
    if not os.environ.get("DISPLAY"):
        return None
    try:
        root_out = subprocess.check_output(
            ["xprop", "-root", "_NET_ACTIVE_WINDOW"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except Exception:
        return None
    m = re.search(r"0x[0-9a-fA-F]+", root_out)
    if not m:
        return None
    wid_hex = m.group(0)
    if wid_hex in ("0x0", "0x00"):
        return None
    try:
        wid_int = int(wid_hex, 16)
        return wid_int if wid_int > 0 else None
    except ValueError:
        return None


def get_active_window_x11() -> Optional[Tuple[str, str, int]]:
    """Return (app_class, window_title, pid) for the active X11 window, or None."""
    wid_int = get_active_window_id_x11()
    if wid_int is None:
        return None
    wid = hex(wid_int)

    try:
        props_out = subprocess.check_output(
            ["xprop", "-id", wid, "WM_CLASS", "_NET_WM_NAME", "WM_NAME", "_NET_WM_PID"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except Exception:
        return None

    app_class, title, pid = parse_xprop_output(props_out)
    if not app_class and pid > 0:
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="ignore") as f:
                app_class = f.read().strip()
        except OSError:
            pass
    if not app_class and not title:
        return None
    return app_class or "unknown", title or "(无标题)", pid


class ActivityRecorder:
    """Polls active window & idle state and merges consecutive samples into sessions."""

    def __init__(self, storage: Storage, config: AppConfig) -> None:
        self.storage = storage
        self.config = config
        self.idle_detector = IdleDetector()

        self._active_row_id: Optional[int] = None
        self._active_key: Optional[Tuple[str, str]] = None
        self._active_start_ts: float = 0.0
        self._active_end_ts: float = 0.0
        self._last_poll_ts: float = 0.0
        self.last_snapshot: Optional[WindowSnapshot] = None

    def close(self) -> None:
        self.idle_detector.close()

    def _finalize_short_active_session(self) -> None:
        """Delete transient window switches shorter than min_session_sec when leaving them."""
        if self._active_row_id is None:
            return
        min_sec = max(0, int(self.config.min_session_sec))
        if min_sec > 0 and (self._active_end_ts - self._active_start_ts) < min_sec:
            self.storage.delete_activity(self._active_row_id)

    def _rollback_idle_from_active_session(self, ts: float, idle_sec: float) -> None:
        """Trim away idle time accumulated before idle_threshold_sec was reached."""
        if self._active_row_id is None or idle_sec <= 0:
            return
        real_end = max(self._active_start_ts, ts - idle_sec)
        if real_end >= self._active_end_ts:
            return
        new_dur = real_end - self._active_start_ts
        min_sec = max(0, int(self.config.min_session_sec))
        if min_sec > 0 and new_dur < min_sec:
            self.storage.delete_activity(self._active_row_id)
        else:
            self.storage.update_activity_end(self._active_row_id, real_end, new_dur)

    def reset_session(self) -> None:
        self._active_row_id = None
        self._active_key = None
        self._active_start_ts = 0.0
        self._active_end_ts = 0.0

    def _is_ignored(self, app_class: str, app_name: str, window_title: str) -> bool:
        app_low = f"{app_class} {app_name}".lower()
        for pat in self.config.ignored_apps:
            p = pat.strip().lower()
            if p and p in app_low:
                return True
        title_low = window_title.lower()
        for kw in self.config.ignored_title_keywords:
            k = kw.strip().lower()
            if k and k in title_low:
                return True
        return False

    def poll_once(self, now: Optional[float] = None) -> WindowSnapshot:
        """Sample current window and persist/extend session in SQLite."""
        ts = now if now is not None else time.time()
        idle_sec = self.idle_detector.get_idle_seconds()

        if idle_sec >= self.config.idle_threshold_sec:
            self._rollback_idle_from_active_session(ts, idle_sec)
            self.reset_session()
            snap = WindowSnapshot(
                app_name="空闲离开",
                app_class="idle",
                window_title=f"已无操作 {int(idle_sec // 60)} 分钟",
                category="空闲",
                pid=0,
                is_idle=True,
            )
            self.last_snapshot = snap
            self._last_poll_ts = ts
            return snap

        win = None
        if is_wayland_session():
            win = get_active_window_wayland()
        if win is None:
            win = get_active_window_x11()
        if not win:
            self._finalize_short_active_session()
            self.reset_session()
            snap = WindowSnapshot(
                app_name="桌面/无焦点",
                app_class="",
                window_title="未检测到活动窗口",
                category="其他",
                pid=0,
            )
            self.last_snapshot = snap
            self._last_poll_ts = ts
            return snap

        app_class, title, pid = win
        title = title.strip()[:300]
        app_name, category = classify_app(app_class, title)

        if self._is_ignored(app_class, app_name, title):
            self._finalize_short_active_session()
            self.reset_session()
            snap = WindowSnapshot(
                app_name=app_name,
                app_class=app_class,
                window_title="[隐私规则已跳过]",
                category=category,
                pid=pid,
                is_ignored=True,
            )
            self.last_snapshot = snap
            self._last_poll_ts = ts
            return snap

        project_name, file_name = extract_window_context(app_name, app_class, title)
        snap = WindowSnapshot(
            app_name=app_name,
            app_class=app_class,
            window_title=title,
            category=category,
            pid=pid,
            project_name=project_name,
            file_name=file_name,
        )

        max_gap = max(self.config.poll_interval_sec * 3, 20)
        if self._last_poll_ts > 0:
            delta = ts - self._last_poll_ts
        else:
            delta = float(self.config.poll_interval_sec)

        key = (app_name, title)
        if delta > max_gap or delta < 0:
            self._finalize_short_active_session()
            self.reset_session()
            delta = float(self.config.poll_interval_sec)

        if self._active_row_id is not None and self._active_key == key:
            duration = max(delta, ts - self._active_start_ts)
            self.storage.update_activity_end(self._active_row_id, ts, duration)
            self._active_end_ts = ts
        else:
            self._finalize_short_active_session()
            start_ts = max(0.0, ts - min(delta, float(self.config.poll_interval_sec)))
            duration = max(1.0, ts - start_ts)
            self._active_row_id = self.storage.insert_activity(
                start_ts=start_ts,
                end_ts=ts,
                duration_sec=duration,
                app_name=app_name,
                app_class=app_class,
                category=category,
                window_title=title,
                pid=pid,
                project_name=project_name,
                file_name=file_name,
            )
            self._active_key = key
            self._active_start_ts = start_ts
            self._active_end_ts = ts

        self._last_poll_ts = ts
        self.last_snapshot = snap
        return snap
