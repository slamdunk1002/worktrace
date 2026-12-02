"""Real-time & history shell command tracker (Bash/Zsh hook + history tail + live /proc scan)."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .config import AppConfig, DATA_DIR
from .logging_utils import get_logger
from .privacy import SECRET_PATTERNS, is_sensitive_text
from .storage import Storage

_logger = get_logger(__name__)
_EVENTS_ROTATE_BYTES = 512 * 1024

SHELL_EVENTS_FILE = DATA_DIR / "shell_events.tsv"
HOOK_START_MARK = "# >>> WorkTrace Shell Hook >>>"
HOOK_END_MARK = "# <<< WorkTrace Shell Hook <<<"

BASH_HOOK_SNIPPET = f"""{HOOK_START_MARK}
__worktrace_log_cmd() {{
  local _wt_last
  _wt_last=$(HISTTIMEFORMAT='' history 1 2>/dev/null | sed 's/^[ ]*[0-9]\\+[ ]*//' | tr '\\t\\r\\n' '   ')
  if [ -n "$_wt_last" ] && [ "$_wt_last" != "${{__WT_LAST_CMD:-}}" ]; then
    __WT_LAST_CMD="$_wt_last"
    mkdir -p "$HOME/.local/share/worktrace" 2>/dev/null
    chmod 700 "$HOME/.local/share/worktrace" 2>/dev/null || true
    printf '%s\\t%s\\t%s\\n' "$(date +%s)" "$PWD" "$_wt_last" >> "$HOME/.local/share/worktrace/shell_events.tsv"
  fi
}}
case ";${{PROMPT_COMMAND:-}};" in
  *";__worktrace_log_cmd;"*) ;;
  *) PROMPT_COMMAND="__worktrace_log_cmd${{PROMPT_COMMAND:+;$PROMPT_COMMAND}}" ;;
esac
{HOOK_END_MARK}
"""

ZSH_HOOK_SNIPPET = f"""{HOOK_START_MARK}
__worktrace_preexec() {{
  local _wt_cmd
  _wt_cmd=$(printf '%s' "$1" | tr '\\t\\r\\n' '   ')
  mkdir -p "$HOME/.local/share/worktrace" 2>/dev/null
  chmod 700 "$HOME/.local/share/worktrace" 2>/dev/null || true
  printf '%s\\t%s\\t%s\\n' "$(date +%s)" "$PWD" "$_wt_cmd" >> "$HOME/.local/share/worktrace/shell_events.tsv"
}}
autoload -Uz add-zsh-hook 2>/dev/null && add-zsh-hook preexec __worktrace_preexec
{HOOK_END_MARK}
"""

NOISE_CMD_PREFIXES = (
    "ls", "ll", "la", "l", "cd", "pwd", "clear", "cls", "exit", "logout",
    "history", "whoami", "id", "date", "cal", "echo", "which", "whereis",
    "tree", "head", "tail", "less", "more", "cat", "man", "help", "top", "htop",
    "bash", "zsh", "sh", "sleep", "true", "false", "stty", "tput", "dircolors",
)

PROC_SKIP_SUBSTRINGS = (
    "worktrace",
    "gitstatusd",
    "xprop",
    "dbus-",
    "ssh-agent",
    "gpg-agent",
    "gnome-terminal",
    "code-server",
    "node --",
    "bash",
    "zsh",
    "sed ",
    "awk ",
    "wc ",
)

COMMAND_CATEGORIES: List[Tuple[str, Tuple[str, ...]]] = [
    ("编译构建", ("colcon", "cmake", "make", "ninja", "cargo", "mvn", "gradle", "gcc", "g++", "clang", "go build", "npm run build", "yarn build")),
    ("运行调试", ("python", "python3", "pytest", "unittest", "ros2", "rviz", "gazebo", "isaac", "torchrun", "accelerate", "nvidia-smi", "gdb", "valgrind", "node", "npm run", "npm test", "go test", "go run")),
    ("Git 操作", ("git ",)),
    ("容器与运维", ("docker", "podman", "kubectl", "helm", "systemctl", "journalctl", "ssh ", "scp ", "rsync", "tmux", "screen", "curl ", "wget ")),
    ("环境与依赖", ("pip", "pip3", "conda", "mamba", "uv ", "apt", "sudo apt", "npm install", "yarn add", "poetry")),
]

_ZSH_EXT_RE = re.compile(r"^:\s*(\d+):\d+;(.*)$")
_BASH_TS_RE = re.compile(r"^#(\d{9,11})$")


def is_sensitive_command(cmd: str) -> bool:
    return is_sensitive_text(cmd)


def is_noise_command(cmd: str) -> bool:
    s = cmd.strip()
    if len(s) < 3:
        return True
    first = os.path.basename(s.split()[0])
    if first in NOISE_CMD_PREFIXES:
        if "|" in s or ">" in s or "&&" in s:
            return False
        return True
    return False


def categorize_command(cmd: str) -> str:
    low = cmd.strip().lower()
    for cat, prefixes in COMMAND_CATEGORIES:
        if any(low.startswith(p) or f" {p}" in low for p in prefixes):
            return cat
    return "终端命令"


# ---------- Real-time Shell Hook Management ----------

def is_shell_hook_installed(bashrc: Path | None = None, zshrc: Path | None = None) -> bool:
    b_path = bashrc or (Path.home() / ".bashrc")
    z_path = zshrc or (Path.home() / ".zshrc")
    for p in (b_path, z_path):
        try:
            if p.is_file() and HOOK_START_MARK in p.read_text(encoding="utf-8", errors="ignore"):
                return True
        except OSError:
            pass
    return False


def install_shell_hook(bashrc: Path | None = None, zshrc: Path | None = None) -> List[str]:
    """Install idempotent WorkTrace prompt hook into ~/.bashrc (and ~/.zshrc if present)."""
    b_path = bashrc or (Path.home() / ".bashrc")
    z_path = zshrc or (Path.home() / ".zshrc")
    modified: List[str] = []

    for path, snippet in ((b_path, BASH_HOOK_SNIPPET), (z_path, ZSH_HOOK_SNIPPET)):
        if path == z_path and not path.is_file():
            continue
        existing = path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""
        if HOOK_START_MARK in existing:
            continue
        sep = "\n" if existing and not existing.endswith("\n") else ""
        path.write_text(existing + sep + "\n" + snippet, encoding="utf-8")
        modified.append(str(path))
    return modified


def uninstall_shell_hook(bashrc: Path | None = None, zshrc: Path | None = None) -> List[str]:
    """Remove WorkTrace prompt hook block cleanly."""
    b_path = bashrc or (Path.home() / ".bashrc")
    z_path = zshrc or (Path.home() / ".zshrc")
    modified: List[str] = []
    pattern = re.compile(
        r"\n?" + re.escape(HOOK_START_MARK) + r".*?" + re.escape(HOOK_END_MARK) + r"\n?",
        re.DOTALL,
    )
    for path in (b_path, z_path):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if HOOK_START_MARK not in text:
            continue
        cleaned = pattern.sub("\n", text).rstrip() + "\n"
        path.write_text(cleaned, encoding="utf-8")
        modified.append(str(path))
    return modified


# ---------- Parsers ----------

def parse_history_lines(
    lines: List[str],
    shell: str,
    fallback_ts: float,
) -> List[Dict[str, object]]:
    records: List[Dict[str, object]] = []
    pending_ts: Optional[float] = None

    for raw in lines:
        line = raw.strip()
        if not line:
            continue

        if shell == "zsh":
            m = _ZSH_EXT_RE.match(line)
            if m:
                ts = float(m.group(1))
                cmd = m.group(2).strip()
            else:
                ts = fallback_ts
                cmd = line
        else:
            m_ts = _BASH_TS_RE.match(line)
            if m_ts:
                pending_ts = float(m_ts.group(1))
                continue
            ts = pending_ts if pending_ts is not None else fallback_ts
            pending_ts = None
            cmd = line

        if not cmd or is_sensitive_command(cmd) or is_noise_command(cmd):
            continue

        records.append(
            {
                "executed_ts": ts,
                "shell": shell,
                "command": cmd[:260],
                "category": categorize_command(cmd),
                "cwd": "",
            }
        )
    return records


def _sync_realtime_events(
    storage: Storage,
    events_file: Path = SHELL_EVENTS_FILE,
    rotate_bytes: int = _EVENTS_ROTATE_BYTES,
) -> int:
    """Ingest complete lines from shell_events.tsv via incremental seek, then rotate when large."""
    if not events_file.is_file():
        return 0
    state_key = f"shell_events_bytes:{events_file}"
    try:
        size = events_file.stat().st_size
    except OSError:
        return 0

    prev_str = storage.get_state(state_key, "0")
    try:
        prev_off = int(prev_str)
    except ValueError:
        prev_off = 0

    if size < prev_off:
        prev_off = 0
    if size == prev_off:
        return 0

    try:
        with events_file.open("rb") as f:
            f.seek(prev_off)
            data = f.read()
    except OSError as exc:
        _logger.warning("Failed reading %s: %s", events_file, exc)
        return 0

    last_nl = data.rfind(b"\n")
    if last_nl < 0:
        return 0

    complete_bytes = data[: last_nl + 1]
    new_off = prev_off + len(complete_bytes)
    chunk = complete_bytes.decode("utf-8", errors="ignore")

    rows: List[Dict[str, object]] = []
    now = time.time()
    for line in chunk.splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        ts_s, cwd, cmd = parts[0].strip(), parts[1].strip(), parts[2].strip()
        try:
            ts = float(ts_s)
        except ValueError:
            ts = now
        if not cmd or is_sensitive_command(cmd) or is_noise_command(cmd):
            continue
        rows.append(
            {
                "executed_ts": ts,
                "shell": "realtime",
                "command": cmd[:260],
                "category": categorize_command(cmd),
                "cwd": cwd[:200],
            }
        )

    added = storage.insert_shell_commands_dedup(rows) if rows else 0
    storage.set_state(state_key, str(new_off))

    # Truncate file once all bytes have been safely ingested and file exceeds threshold
    if rotate_bytes > 0 and new_off >= rotate_bytes:
        try:
            if events_file.stat().st_size == new_off:
                with events_file.open("r+b") as f:
                    f.truncate(0)
                storage.set_state(state_key, "0")
        except OSError as exc:
            _logger.debug("Failed rotating %s: %s", events_file, exc)

    return added


def _extract_new_lines_by_tail_anchor(all_lines: List[str], anchor_lines: List[str]) -> List[str]:
    """
    Find lines appended after the previously seen tail anchor, robust even when
    ~/.bash_history rotates/truncates at HISTFILESIZE.
    """
    if not all_lines:
        return []
    if not anchor_lines:
        return []
    k = len(anchor_lines)
    # Search from the end backwards for the exact anchor slice
    for i in range(len(all_lines) - k, -1, -1):
        if all_lines[i : i + k] == anchor_lines:
            return all_lines[i + k :]
    # Fallback: match the last single non-empty line
    last_line = anchor_lines[-1]
    for i in range(len(all_lines) - 1, -1, -1):
        if all_lines[i] == last_line:
            return all_lines[i + 1 :]
    # Completely rotated: take up to the newest 20 lines
    return all_lines[-20:]


def _sync_history_files(
    storage: Storage,
    history_files: List[Tuple[str, Path]],
) -> int:
    total_added = 0
    now = time.time()

    for shell, path in history_files:
        if not path.is_file():
            continue
        anchor_key = f"shell_hist_anchor:{path}"
        legacy_key = f"shell_hist_bytes:{path}"
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        lines = [ln.rstrip("\r\n") for ln in text.splitlines() if ln.strip()]
        if not lines:
            continue

        anchor_raw = storage.get_state(anchor_key, "")
        if not anchor_raw:
            # First time using anchor tracker: check if legacy byte offset already existed
            # Initialize anchor to current tail so ancient history doesn't flood today
            storage.set_state(anchor_key, json.dumps(lines[-5:], ensure_ascii=False))
            storage.set_state(legacy_key, str(path.stat().st_size))
            continue

        try:
            anchor = json.loads(anchor_raw)
            if not isinstance(anchor, list):
                anchor = []
        except Exception:
            anchor = []

        new_lines = _extract_new_lines_by_tail_anchor(lines, anchor)
        if not new_lines:
            continue

        parsed = parse_history_lines(new_lines, shell=shell, fallback_ts=now)
        if parsed:
            total_added += storage.insert_shell_commands_dedup(parsed)
        storage.set_state(anchor_key, json.dumps(lines[-5:], ensure_ascii=False))

    return total_added


def import_recent_history(
    storage: Storage,
    limit: int = 50,
    history_files: Optional[List[Tuple[str, Path]]] = None,
) -> int:
    """Explicitly import the most recent N meaningful commands from ~/.bash_history / ~/.zsh_history."""
    targets = history_files or [
        ("bash", Path.home() / ".bash_history"),
        ("zsh", Path.home() / ".zsh_history"),
    ]
    now = time.time()
    existing_recent = {
        r.command for r in storage.get_shell_commands(now - 86400 * 2, now + 60, limit=300)
    }

    total_added = 0
    for shell, path in targets:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        lines = [ln.rstrip("\r\n") for ln in text.splitlines() if ln.strip()]
        if not lines:
            continue

        # Take tail window and parse
        parsed = parse_history_lines(lines[-(limit * 3) :], shell=shell, fallback_ts=now)
        # Keep only the newest `limit` unique commands not already imported today
        deduped: List[Dict[str, object]] = []
        seen_batch: Set[str] = set()
        for item in reversed(parsed):
            cmd = str(item["command"])
            if cmd in existing_recent or cmd in seen_batch:
                continue
            seen_batch.add(cmd)
            deduped.append(item)
            if len(deduped) >= limit:
                break
        deduped.reverse()

        if deduped:
            total_added += storage.insert_shell_commands(deduped)
        # Advance anchor to current end so incremental sync won't re-import them
        storage.set_state(f"shell_hist_anchor:{path}", json.dumps(lines[-5:], ensure_ascii=False))

    return total_added


def scan_active_shell_processes(storage: Storage) -> int:
    """
    Scan /proc for active commands running as direct children of the user's bash/zsh shells.
    Captures commands in already-open terminals even before those terminals exit or reload .bashrc.
    """
    my_uid = os.getuid()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return 0

    shell_pids: Set[int] = set()
    proc_meta: List[Tuple[int, int, str, str]] = []  # (pid, ppid, starttime, comm)

    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            if entry.stat().st_uid != my_uid:
                continue
            stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_txt.rfind(")")
            if rparen < 0:
                continue
            comm = stat_txt[stat_txt.find("(") + 1 : rparen]
            fields = stat_txt[rparen + 2 :].split()
            if len(fields) < 20:
                continue
            ppid = int(fields[1])
            starttime = fields[19]
            if comm in ("bash", "zsh", "fish"):
                shell_pids.add(pid)
            proc_meta.append((pid, ppid, starttime, comm))
        except OSError:
            continue

    if not shell_pids:
        return 0

    seen_raw = storage.get_state("shell_proc_seen", "[]")
    try:
        seen_list: List[str] = json.loads(seen_raw)
    except Exception:
        seen_list = []
    seen_set = set(seen_list)

    now = time.time()
    new_rows: List[Dict[str, object]] = []
    for pid, ppid, starttime, comm in proc_meta:
        if ppid not in shell_pids:
            continue
        if comm in ("bash", "zsh", "fish", "sh", "sed", "awk", "grep", "head", "tail", "cat", "sleep", "gitstatusd"):
            continue
        key = f"{pid}:{starttime}"
        if key in seen_set:
            continue
        try:
            cmdline_raw = (proc_root / str(pid) / "cmdline").read_bytes()
            args = [a.decode("utf-8", errors="ignore") for a in cmdline_raw.split(b"\x00") if a]
            if not args:
                continue
            cmd = " ".join(args).strip()
        except OSError:
            continue

        low = cmd.lower()
        if any(skip in low for skip in PROC_SKIP_SUBSTRINGS):
            continue
        if is_sensitive_command(cmd) or is_noise_command(cmd):
            continue

        cwd = ""
        try:
            cwd = os.readlink(str(proc_root / str(pid) / "cwd"))
        except OSError:
            pass

        seen_set.add(key)
        seen_list.append(key)
        new_rows.append(
            {
                "executed_ts": now,
                "shell": "proc",
                "command": cmd[:260],
                "category": categorize_command(cmd),
                "cwd": cwd[:200],
            }
        )

    if new_rows:
        # Keep only the newest 300 seen process keys
        added = storage.insert_shell_commands_dedup(new_rows)
        storage.set_state("shell_proc_seen", json.dumps(seen_list[-300:]))
        return added
    return 0


def sync_shell_history(
    storage: Storage,
    config: AppConfig,
    history_files: Optional[List[Tuple[str, Path]]] = None,
    events_file: Optional[Path] = None,
    scan_procs: bool = True,
) -> int:
    """
    Sync shell commands from all available sources:
    1) Real-time Bash/Zsh prompt hook (~/.local/share/worktrace/shell_events.tsv)
    2) Incremental ~/.bash_history & ~/.zsh_history (rotation-safe tail anchor)
    3) Active commands currently executing inside user terminals (/proc)
    """
    if not config.shell_history_enabled:
        return 0

    total = 0
    total += _sync_realtime_events(storage, events_file or SHELL_EVENTS_FILE)

    targets = history_files or [
        ("bash", Path.home() / ".bash_history"),
        ("zsh", Path.home() / ".zsh_history"),
    ]
    total += _sync_history_files(storage, targets)

    if scan_procs and history_files is None:
        total += scan_active_shell_processes(storage)

    return total
