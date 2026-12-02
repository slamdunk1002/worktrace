"""Git repository discovery, commit diff extractor, and uncommitted working-tree snapshot scanner."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .config import AppConfig
from .logging_utils import get_logger
from .storage import Storage

_logger = get_logger(__name__)
_GIT_SYNC_LOCK = threading.Lock()
_REPO_DISCOVERY_CACHE: Dict[Tuple[Tuple[str, ...], int], Tuple[float, List[Path]]] = {}
_REPO_CACHE_TTL_SEC = 15 * 60


SKIP_DIR_NAMES: Set[str] = {
    ".git",
    ".cache",
    ".local",
    ".config",
    ".conda",
    ".anaconda",
    "miniconda3",
    "anaconda3",
    "node_modules",
    "venv",
    ".venv",
    "__pycache__",
    "snap",
    ".npm",
    ".cargo",
    ".rustup",
    ".nvm",
    ".gradle",
    ".m2",
    ".docker",
    ".vscode",
    ".vscode-shared",
    ".gemini",
    ".codex",
    ".copilot",
    ".triton",
    ".nv",
    ".nvidia-omniverse",
    "build",
    "dist",
    "target",
    "install",
}

NOISE_FILE_EXTS: Set[str] = {
    ".lock", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".pdf", ".npz", ".npy",
    ".pt", ".pth", ".onnx", ".bin", ".so", ".a", ".o", ".pyc", ".whl", ".zip", ".tar",
    ".gz", ".map", ".csv",
}
NOISE_FILE_SUFFIXES: Tuple[str, ...] = (
    "package-lock.json",
    "yarn.lock",
    "poetry.lock",
    ".min.js",
    ".min.css",
)


def _run_git_limited(cmd: List[str], timeout: float = 6.0, max_bytes: int = 512_000) -> str:
    """Run a git command and stop reading stdout once max_bytes is reached."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    chunks: List[bytes] = []
    total = 0
    deadline = time.monotonic() + timeout
    try:
        assert proc.stdout is not None
        while total < max_bytes:
            if time.monotonic() > deadline:
                proc.kill()
                break
            chunk = proc.stdout.read(min(32768, max_bytes - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total >= max_bytes:
            proc.terminate()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)
    finally:
        if proc.stdout:
            proc.stdout.close()
    return b"".join(chunks).decode("utf-8", errors="ignore")


def get_default_git_author() -> str:
    for key in ("user.email", "user.name"):
        try:
            out = subprocess.check_output(
                ["git", "config", "--global", key],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).strip()
            if out:
                return out
        except Exception:
            pass
    return ""


def discover_git_repos(roots: List[str], max_depth: int = 3) -> List[Path]:
    """Find git repositories under root directories up to max_depth."""
    repos: List[Path] = []
    seen: Set[str] = set()

    for root_str in roots:
        root_path = Path(root_str).expanduser()
        if not root_path.is_dir():
            continue
        root_resolved = str(root_path.resolve())
        base_depth = root_resolved.rstrip(os.sep).count(os.sep)

        for current_root, dirs, _files in os.walk(root_resolved, topdown=True):
            depth = current_root.rstrip(os.sep).count(os.sep) - base_depth
            if ".git" in dirs or os.path.isfile(os.path.join(current_root, ".git")):
                if current_root not in seen:
                    seen.add(current_root)
                    repos.append(Path(current_root))
                dirs[:] = []
                continue
            if depth >= max_depth:
                dirs[:] = []
                continue
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".") and d not in SKIP_DIR_NAMES
            ]

    return sorted(repos)


_STAT_FILES_RE = re.compile(r"(\d+)\s+files?\s+changed")
_STAT_INS_RE = re.compile(r"(\d+)\s+insertions?\(\+\)")
_STAT_DEL_RE = re.compile(r"(\d+)\s+deletions?\(-\)")


def compact_unified_diff(raw_diff: str, max_chars: int = 1400, max_lines_per_file: int = 16) -> str:
    """
    Distill a unified git diff into a concise, high-signal code change summary:
    file paths + function/class hunk headers + key +/- lines (skipping binary/lock noise).
    """
    if not raw_diff.strip():
        return ""

    out_lines: List[str] = []
    cur_file = ""
    skip_cur_file = False
    file_line_budget = 0
    total_chars = 0

    for line in raw_diff.splitlines():
        if line.startswith("diff --git "):
            parts = line.split(" b/", 1)
            cur_file = parts[1].strip() if len(parts) == 2 else line
            if len(cur_file) >= 2 and cur_file[0] == '"' and cur_file[-1] == '"':
                cur_file = cur_file[1:-1]
            ext = Path(cur_file).suffix.lower()
            skip_cur_file = ext in NOISE_FILE_EXTS or cur_file.endswith(NOISE_FILE_SUFFIXES)
            file_line_budget = max_lines_per_file
            if not skip_cur_file:
                entry = f"文件: {cur_file}"
                if total_chars + len(entry) > max_chars:
                    break
                out_lines.append(entry)
                total_chars += len(entry) + 1
            continue

        if skip_cur_file or file_line_budget <= 0:
            continue

        if line.startswith("@@ "):
            # Keep hunk header (often includes function/class signature!)
            hunk = line[:140]
            if total_chars + len(hunk) > max_chars:
                break
            out_lines.append("  " + hunk)
            total_chars += len(hunk) + 3
            file_line_budget -= 1
        elif (line.startswith("+") and not line.startswith("+++")) or (
            line.startswith("-") and not line.startswith("---")
        ):
            stripped = line[1:].strip()
            if not stripped:
                continue
            code_line = f"  {line[0]} {stripped[:130]}"
            if total_chars + len(code_line) > max_chars:
                break
            out_lines.append(code_line)
            total_chars += len(code_line) + 1
            file_line_budget -= 1

    return "\n".join(out_lines)


def _extract_commit_diff(repo_path: Path, commit_hash: str) -> Tuple[str, str]:
    """Return (changed_files_csv, compact_diff_summary) for a single commit."""
    changed_files = ""
    diff_summary = ""
    try:
        files_out = subprocess.check_output(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "-C",
                str(repo_path),
                "diff-tree",
                "--root",
                "--no-commit-id",
                "--name-only",
                "-r",
                commit_hash,
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            errors="ignore",
            timeout=5,
        )
        file_list = [f.strip() for f in files_out.splitlines() if f.strip()]
        changed_files = ", ".join(file_list[:15])
        if len(file_list) > 15:
            changed_files += f" (+{len(file_list) - 15})"
    except Exception as exc:
        _logger.debug("diff-tree failed for %s@%s: %s", repo_path, commit_hash[:7], exc)

    try:
        raw_diff = _run_git_limited(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "-C",
                str(repo_path),
                "show",
                "--format=",
                "--no-color",
                "--unified=0",
                commit_hash,
            ],
            timeout=6.0,
            max_bytes=512_000,
        )
        diff_summary = compact_unified_diff(raw_diff, max_chars=1200, max_lines_per_file=12)
    except Exception as exc:
        _logger.debug("git show failed for %s@%s: %s", repo_path, commit_hash[:7], exc)

    return changed_files, diff_summary


def _parse_shortstat_text(text: str) -> Tuple[int, int, int]:
    files_changed = 0
    insertions = 0
    deletions = 0
    for line in text.splitlines():
        if "changed" in line:
            m_f = _STAT_FILES_RE.search(line)
            m_i = _STAT_INS_RE.search(line)
            m_d = _STAT_DEL_RE.search(line)
            if m_f:
                files_changed = int(m_f.group(1))
            if m_i:
                insertions = int(m_i.group(1))
            if m_d:
                deletions = int(m_d.group(1))
            break
    return files_changed, insertions, deletions


def _extract_commit_stat(repo_path: Path, commit_hash: str) -> Tuple[int, int, int]:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_path), "show", "--format=", "--shortstat", commit_hash],
            text=True,
            stderr=subprocess.DEVNULL,
            errors="ignore",
            timeout=5,
        )
        return _parse_shortstat_text(out)
    except Exception:
        return 0, 0, 0


def _bulk_shortstat_map(repo_path: Path, since_arg: str, author_filter: str = "") -> Dict[str, Tuple[int, int, int]]:
    cmd = [
        "git",
        "-C",
        str(repo_path),
        "log",
        "--all",
        f"--since={since_arg}",
        "--no-merges",
        "--shortstat",
        "--format=@@COMMIT@@%H",
    ]
    if author_filter.strip():
        cmd.append(f"--author={author_filter.strip()}")
    try:
        out = subprocess.check_output(
            cmd,
            text=True,
            stderr=subprocess.DEVNULL,
            errors="ignore",
            timeout=15,
        )
    except Exception:
        return {}
    result: Dict[str, Tuple[int, int, int]] = {}
    for block in out.split("@@COMMIT@@"):
        block = block.strip()
        if not block:
            continue
        lines = block.splitlines()
        h = lines[0].strip()
        if h:
            result[h] = _parse_shortstat_text("\n".join(lines[1:]))
    return result


def scan_repo_commits(
    repo_path: Path,
    since_ts: float,
    author_filter: str = "",
    capture_diff: bool = True,
    max_diff_commits: int = 35,
    existing_commits: Optional[Dict[str, bool]] = None,
) -> List[Dict[str, Any]]:
    """
    Read git commits in a single repo since since_ts.
    When existing_commits ({hash: has_diff}) is supplied, skips --shortstat and diff extraction
    for commits already persisted in SQLite, making incremental scans ~50x faster.
    """
    since_arg = str(int(since_ts))
    cmd = [
        "git",
        "-C",
        str(repo_path),
        "log",
        "--all",
        f"--since={since_arg}",
        "--no-merges",
        "--format=@@COMMIT@@%H%x1f%an <%ae>%x1f%at%x1f%s",
    ]
    if author_filter.strip():
        cmd.append(f"--author={author_filter.strip()}")

    try:
        out = subprocess.check_output(
            cmd,
            text=True,
            stderr=subprocess.DEVNULL,
            errors="ignore",
            timeout=10,
        )
    except Exception:
        return []

    parsed_entries: List[Tuple[str, str, float, str]] = []
    for block in out.split("@@COMMIT@@"):
        block = block.strip()
        if not block:
            continue
        header = block.splitlines()[0]
        parts = header.split("\x1f")
        if len(parts) < 4:
            continue
        commit_hash, author, ts_str, message = parts[0], parts[1], parts[2], parts[3]
        try:
            committed_ts = float(ts_str)
        except ValueError:
            continue
        parsed_entries.append((commit_hash, author, committed_ts, message.strip()))

    if not parsed_entries:
        return []

    known = existing_commits if existing_commits is not None else {}
    new_hashes: Set[str] = set()
    need_diff_hashes: Set[str] = set()
    to_process: List[Tuple[str, str, float, str]] = []

    for idx, entry in enumerate(parsed_entries):
        commit_hash = entry[0]
        is_new = commit_hash not in known
        wants_diff = capture_diff and idx < max_diff_commits and (is_new or not known.get(commit_hash, False))
        if is_new:
            new_hashes.add(commit_hash)
        if wants_diff:
            need_diff_hashes.add(commit_hash)
        if is_new or wants_diff:
            to_process.append(entry)

    if not to_process:
        return []

    bulk_stats: Dict[str, Tuple[int, int, int]] = {}
    if len(new_hashes) > 20:
        bulk_stats = _bulk_shortstat_map(repo_path, since_arg, author_filter=author_filter)

    commits: List[Dict[str, Any]] = []
    repo_name = repo_path.name
    repo_str = str(repo_path)

    for commit_hash, author, committed_ts, message in to_process:
        if commit_hash in new_hashes:
            if bulk_stats:
                files_changed, insertions, deletions = bulk_stats.get(commit_hash, (0, 0, 0))
            else:
                files_changed, insertions, deletions = _extract_commit_stat(repo_path, commit_hash)
        else:
            files_changed, insertions, deletions = 0, 0, 0

        changed_files = ""
        diff_summary = ""
        if commit_hash in need_diff_hashes:
            changed_files, diff_summary = _extract_commit_diff(repo_path, commit_hash)

        commits.append(
            {
                "repo_name": repo_name,
                "repo_path": repo_str,
                "commit_hash": commit_hash,
                "author": author,
                "committed_ts": committed_ts,
                "message": message,
                "files_changed": files_changed,
                "insertions": insertions,
                "deletions": deletions,
                "changed_files": changed_files,
                "diff_summary": diff_summary,
            }
        )
    return commits


def capture_working_tree_snapshot(repo_path: Path) -> Optional[Dict[str, Any]]:
    """
    Inspect uncommitted (staged + unstaged + untracked) changes in a git repo.
    Returns None if working tree is clean.
    """
    try:
        status_out = subprocess.check_output(
            ["git", "-c", "core.quotepath=false", "-C", str(repo_path), "status", "--porcelain"],
            text=True,
            stderr=subprocess.DEVNULL,
            errors="ignore",
            timeout=5,
        ).rstrip("\r\n")
    except Exception:
        return None

    if not status_out.strip():
        return None

    # Current branch
    branch = ""
    try:
        branch = subprocess.check_output(
            ["git", "-C", str(repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).strip()
    except Exception:
        branch = "HEAD"

    changed_list: List[str] = []
    untracked_list: List[str] = []
    for line in status_out.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        fpath = line[3:].strip()
        if len(fpath) >= 2 and fpath[0] == '"' and fpath[-1] == '"':
            fpath = fpath[1:-1]
        if code == "??":
            untracked_list.append(fpath)
        else:
            changed_list.append(fpath)

    # Try diff against HEAD (includes both staged and unstaged); if unborn HEAD, combine --cached + unstaged
    raw_diff = ""
    insertions = 0
    deletions = 0
    try:
        subprocess.check_output(
            ["git", "-C", str(repo_path), "rev-parse", "--verify", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        has_head = True
    except Exception:
        has_head = False

    diff_cmd_sets = (
        ([["diff", "HEAD"]],)
        if has_head
        else ([["diff", "--cached"], ["diff"]],)
    )
    for cmd_group in diff_cmd_sets:
        raw_parts: List[str] = []
        for base_args in cmd_group:
            try:
                part_diff = _run_git_limited(
                    ["git", "-c", "core.quotepath=false", "-C", str(repo_path), *base_args, "--no-color", "--unified=0"],
                    timeout=6.0,
                    max_bytes=512_000,
                )
                if part_diff:
                    raw_parts.append(part_diff)
                stat_out = subprocess.check_output(
                    ["git", "-C", str(repo_path), *base_args, "--shortstat"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    errors="ignore",
                    timeout=4,
                )
                _, ins, dels = _parse_shortstat_text(stat_out)
                insertions += ins
                deletions += dels
            except Exception as exc:
                _logger.debug("working tree diff failed for %s: %s", repo_path, exc)
        raw_diff = "\n".join(raw_parts)

    diff_summary = compact_unified_diff(raw_diff, max_chars=1600, max_lines_per_file=16)
    if untracked_list:
        untracked_note = "新增未跟踪文件: " + ", ".join(untracked_list[:10])
        diff_summary = (diff_summary + "\n" + untracked_note).strip() if diff_summary else untracked_note

    all_files = changed_list + [f"{f}(新)" for f in untracked_list]
    changed_files_str = ", ".join(all_files[:15])
    if len(all_files) > 15:
        changed_files_str += f" (+{len(all_files) - 15})"

    digest = hashlib.sha256((status_out + "\n" + diff_summary).encode("utf-8", errors="ignore")).hexdigest()[:24]
    return {
        "repo_name": repo_path.name,
        "repo_path": str(repo_path),
        "branch": branch,
        "status_hash": digest,
        "changed_files": changed_files_str,
        "insertions": insertions,
        "deletions": deletions,
        "diff_summary": diff_summary,
    }


def _get_cached_repos(roots: List[str], max_depth: int, force_rediscover: bool = False) -> List[Path]:
    key = (tuple(roots), max_depth)
    now = time.monotonic()
    if not force_rediscover and key in _REPO_DISCOVERY_CACHE:
        ts, cached = _REPO_DISCOVERY_CACHE[key]
        if (now - ts) < _REPO_CACHE_TTL_SEC:
            existing = [p for p in cached if p.exists()]
            if len(existing) == len(cached):
                return existing
    repos = discover_git_repos(roots, max_depth=max_depth)
    _REPO_DISCOVERY_CACHE[key] = (now, repos)
    return repos


def sync_git_commits(
    storage: Storage,
    config: AppConfig,
    lookback_days: int = 35,
    force_rediscover: bool = False,
) -> Dict[str, Any]:
    """Discover repos, incrementally sync new commits (with diff summaries), and snapshot uncommitted code changes."""
    if not config.git_enabled or not config.git_scan_roots:
        return {"repos": 0, "new_commits": 0, "new_snapshots": 0, "repo_names": []}

    with _GIT_SYNC_LOCK:
        since_ts = time.time() - lookback_days * 86400
        author_filter = ""
        if config.git_only_my_commits:
            author_filter = config.git_author_filter.strip() or get_default_git_author()

        repos = _get_cached_repos(
            config.git_scan_roots,
            max_depth=config.git_scan_depth,
            force_rediscover=force_rediscover,
        )
        all_commits: List[Dict[str, Any]] = []
        new_snapshots = 0

        for repo in repos:
            known = storage.get_known_git_commits(str(repo))
            all_commits.extend(
                scan_repo_commits(
                    repo,
                    since_ts=since_ts,
                    author_filter=author_filter,
                    capture_diff=config.git_capture_diff,
                    existing_commits=known,
                )
            )
            if config.git_capture_uncommitted:
                snap = capture_working_tree_snapshot(repo)
                if snap:
                    saved_id = storage.save_code_snapshot_if_changed(**snap)
                    if saved_id is not None:
                        new_snapshots += 1

        inserted = storage.upsert_git_commits(all_commits) if all_commits else 0
        return {
            "repos": len(repos),
            "new_commits": inserted,
            "new_snapshots": new_snapshots,
            "total_scanned": len(all_commits),
            "repo_names": [r.name for r in repos],
        }
