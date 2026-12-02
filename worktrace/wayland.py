"""Native GNOME Wayland window & idle tracking via DBus + bundled GNOME Shell 45+ extension."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .logging_utils import get_logger

_logger = get_logger(__name__)

GNOME_EXT_UUID = "worktrace-window-tracker@worktrace.local"
GNOME_EXT_DIR = Path.home() / ".local" / "share" / "gnome-shell" / "extensions" / GNOME_EXT_UUID

_EXT_METADATA_JSON = {
    "uuid": GNOME_EXT_UUID,
    "name": "WorkTrace Window Tracker",
    "description": "Expose active focused window metadata over session DBus for WorkTrace on GNOME Wayland.",
    "shell-version": ["45", "46", "47", "48"],
    "version": 1,
}

_EXT_JS = """import Gio from 'gi://Gio';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const IFACE_XML = `
<node>
  <interface name="org.worktrace.WindowTracker">
    <method name="GetActiveWindow">
      <arg type="s" direction="out" name="info"/>
    </method>
  </interface>
</node>`;

export default class WorkTraceWindowTrackerExtension extends Extension {
    enable() {
        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE_XML, this);
        this._dbus.export(Gio.DBus.session, '/org/worktrace/WindowTracker');
    }

    disable() {
        if (this._dbus) {
            this._dbus.unexport();
            this._dbus = null;
        }
    }

    GetActiveWindow() {
        const win = global.display.get_focus_window();
        if (!win) {
            return JSON.stringify({});
        }
        return JSON.stringify({
            wm_class: win.get_wm_class() || '',
            wm_class_instance: win.get_wm_class_instance() || '',
            title: win.get_title() || '',
            pid: win.get_pid ? win.get_pid() : 0,
            id: win.get_id ? win.get_id() : 0,
        });
    }
}
"""

_UINT64_RE = re.compile(r"uint64\s+(\d+)|\((\d+),?\)")


def parse_gdbus_uint64(output: str) -> Optional[int]:
    """Parse `(uint64 1234,)` from gdbus call stdout."""
    if not output:
        return None
    m = _UINT64_RE.search(output.strip())
    if not m:
        return None
    val = m.group(1) or m.group(2)
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def parse_gdbus_string(output: str) -> Optional[str]:
    """Parse a single string tuple returned by `gdbus call`, e.g. `('...',)` or `(\"...\",)`."""
    s = output.strip()
    if not s:
        return None
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1].strip()
    if s.endswith(","):
        s = s[:-1].strip()
    if len(s) >= 2 and s[0] in ("'", '"') and s[-1] == s[0]:
        quote = s[0]
        inner = s[1:-1]
        # Unescape gdbus GVariant text escaping
        inner = inner.replace(f"\\{quote}", quote).replace("\\\\", "\\")
        return inner
    return s


def _call_gdbus(dest: str, obj_path: str, method: str, timeout: float = 1.5) -> Optional[str]:
    try:
        return subprocess.check_output(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                dest,
                "--object-path",
                obj_path,
                "--method",
                method,
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except Exception:
        return None


def get_idle_seconds_gnome_dbus() -> Optional[float]:
    """Query GNOME Mutter IdleMonitor over DBus; returns idle seconds or None if unavailable."""
    out = _call_gdbus(
        "org.gnome.Mutter.IdleMonitor",
        "/org/gnome/Mutter/IdleMonitor/Core",
        "org.gnome.Mutter.IdleMonitor.GetIdletime",
    )
    if not out:
        return None
    ms = parse_gdbus_uint64(out)
    if ms is None:
        return None
    return max(0.0, float(ms) / 1000.0)


def _extract_window_tuple(data: Dict[str, Any]) -> Optional[Tuple[str, str, int]]:
    if not isinstance(data, dict) or not data:
        return None
    app_class = str(data.get("wm_class") or data.get("wm_class_instance") or "").strip()
    title = str(data.get("title") or "").strip()
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if not app_class and not title:
        return None
    return app_class or "unknown", title or "(无标题)", pid


def get_active_window_wayland() -> Optional[Tuple[str, str, int]]:
    """
    Query active window on GNOME Wayland by probing available DBus extensions:
    1) WorkTrace's bundled org.worktrace.WindowTracker
    2) FocusedWindow (focused-window-dbus extension)
    3) Window Calls (org.gnome.Shell.Extensions.Windows)
    """
    # 1. Bundled WorkTrace extension
    out = _call_gdbus(
        "org.gnome.Shell",
        "/org/worktrace/WindowTracker",
        "org.worktrace.WindowTracker.GetActiveWindow",
    )
    if out:
        raw = parse_gdbus_string(out)
        if raw:
            try:
                parsed = _extract_window_tuple(json.loads(raw))
                if parsed:
                    return parsed
            except json.JSONDecodeError:
                pass

    # 2. Community focused-window-dbus extension
    out = _call_gdbus(
        "org.gnome.Shell",
        "/org/gnome/shell/extensions/FocusedWindow",
        "org.gnome.shell.extensions.FocusedWindow.Get",
    )
    if out:
        raw = parse_gdbus_string(out)
        if raw:
            try:
                parsed = _extract_window_tuple(json.loads(raw))
                if parsed:
                    return parsed
            except json.JSONDecodeError:
                pass

    # 3. Community window-calls extension
    out = _call_gdbus(
        "org.gnome.Shell",
        "/org/gnome/Shell/Extensions/Windows",
        "org.gnome.Shell.Extensions.Windows.List",
    )
    if out:
        raw = parse_gdbus_string(out)
        if raw:
            try:
                windows = json.loads(raw)
                if isinstance(windows, list):
                    for item in windows:
                        if isinstance(item, dict) and item.get("focus"):
                            parsed = _extract_window_tuple(item)
                            if parsed:
                                return parsed
            except json.JSONDecodeError:
                pass

    return None


def is_gnome_extension_installed(ext_dir: Optional[Path] = None) -> bool:
    target = ext_dir or GNOME_EXT_DIR
    return (target / "metadata.json").is_file() and (target / "extension.js").is_file()


def is_gnome_extension_enabled() -> bool:
    try:
        out = subprocess.check_output(
            ["gnome-extensions", "list", "--enabled"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return GNOME_EXT_UUID in {line.strip() for line in out.splitlines() if line.strip()}
    except Exception:
        return False


def install_gnome_extension(ext_dir: Optional[Path] = None, enable: bool = True) -> Tuple[bool, str]:
    """Install WorkTrace's lightweight GNOME Shell extension for Wayland active-window tracking."""
    target = ext_dir or GNOME_EXT_DIR
    try:
        target.mkdir(parents=True, exist_ok=True)
        (target / "metadata.json").write_text(
            json.dumps(_EXT_METADATA_JSON, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (target / "extension.js").write_text(_EXT_JS, encoding="utf-8")
    except OSError as exc:
        _logger.warning("Failed writing GNOME extension to %s: %s", target, exc)
        return False, f"写入扩展文件失败：{exc}"

    if enable:
        try:
            subprocess.run(
                ["gnome-extensions", "enable", GNOME_EXT_UUID],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception:
            pass

    if enable and is_gnome_extension_enabled():
        return True, "扩展已安装并启用，Wayland 窗口采集已就绪。"
    return True, "扩展文件已安装；若 GNOME Shell 尚未加载新扩展，注销并重新登录桌面后即可生效。"


def uninstall_gnome_extension(ext_dir: Optional[Path] = None) -> Tuple[bool, str]:
    """Disable and remove WorkTrace's GNOME Shell extension."""
    target = ext_dir or GNOME_EXT_DIR
    try:
        subprocess.run(
            ["gnome-extensions", "disable", GNOME_EXT_UUID],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        pass
    try:
        if target.exists():
            shutil.rmtree(target)
        return True, "已卸载 GNOME Wayland 窗口采集扩展。"
    except OSError as exc:
        _logger.warning("Failed removing GNOME extension %s: %s", target, exc)
        return False, f"卸载扩展失败：{exc}"
