"""SQLite storage layer for WorkTrace (with automatic schema migration)."""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import DB_FILE, SCREENSHOT_DIR
from .logging_utils import ensure_secure_dir, get_logger

_logger = get_logger(__name__)


@dataclass
class ActivityRecord:
    id: int
    start_ts: float
    end_ts: float
    duration_sec: float
    app_name: str
    app_class: str
    category: str
    window_title: str
    pid: int
    project_name: str = ""
    file_name: str = ""


@dataclass
class NoteRecord:
    id: int
    created_ts: float
    tag: str
    content: str


@dataclass
class GitCommitRecord:
    id: int
    repo_name: str
    repo_path: str
    commit_hash: str
    author: str
    committed_ts: float
    message: str
    files_changed: int
    insertions: int
    deletions: int
    changed_files: str = ""
    diff_summary: str = ""


@dataclass
class CodeSnapshotRecord:
    id: int
    captured_ts: float
    repo_name: str
    repo_path: str
    branch: str
    status_hash: str
    changed_files: str
    insertions: int
    deletions: int
    diff_summary: str


@dataclass
class ShellCommandRecord:
    id: int
    executed_ts: float
    shell: str
    command: str
    category: str
    cwd: str = ""


@dataclass
class ScreenInsightRecord:
    id: int
    captured_ts: float
    app_name: str
    window_title: str
    project_name: str
    summary: str
    image_path: str = ""


@dataclass
class ReportRecord:
    id: int
    period_type: str
    period_key: str
    title: str
    start_ts: float
    end_ts: float
    generator: str
    content_md: str
    created_ts: float
    updated_ts: float


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL,
    duration_sec REAL NOT NULL,
    app_name TEXT NOT NULL,
    app_class TEXT NOT NULL,
    category TEXT NOT NULL,
    window_title TEXT NOT NULL,
    pid INTEGER NOT NULL DEFAULT 0,
    project_name TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_activities_start ON activities(start_ts);
CREATE INDEX IF NOT EXISTS idx_activities_end ON activities(end_ts);
CREATE INDEX IF NOT EXISTS idx_activities_start_end ON activities(start_ts, end_ts);
CREATE INDEX IF NOT EXISTS idx_activities_app ON activities(app_name);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts REAL NOT NULL,
    tag TEXT NOT NULL DEFAULT '日常',
    content TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_ts ON notes(created_ts);

CREATE TABLE IF NOT EXISTS git_commits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_name TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    commit_hash TEXT NOT NULL,
    author TEXT NOT NULL,
    committed_ts REAL NOT NULL,
    message TEXT NOT NULL,
    files_changed INTEGER NOT NULL DEFAULT 0,
    insertions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    changed_files TEXT NOT NULL DEFAULT '',
    diff_summary TEXT NOT NULL DEFAULT '',
    UNIQUE(repo_path, commit_hash)
);
CREATE INDEX IF NOT EXISTS idx_git_ts ON git_commits(committed_ts);

CREATE TABLE IF NOT EXISTS code_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_ts REAL NOT NULL,
    repo_name TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    branch TEXT NOT NULL DEFAULT '',
    status_hash TEXT NOT NULL,
    changed_files TEXT NOT NULL,
    insertions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    diff_summary TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_code_snap_ts ON code_snapshots(captured_ts);
CREATE INDEX IF NOT EXISTS idx_code_snap_repo ON code_snapshots(repo_path, captured_ts);

CREATE TABLE IF NOT EXISTS shell_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    executed_ts REAL NOT NULL,
    shell TEXT NOT NULL DEFAULT 'bash',
    command TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '终端命令',
    cwd TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_shell_ts ON shell_commands(executed_ts);

CREATE TABLE IF NOT EXISTS screen_insights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_ts REAL NOT NULL,
    app_name TEXT NOT NULL,
    window_title TEXT NOT NULL,
    project_name TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    image_path TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_insight_ts ON screen_insights(captured_ts);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_type TEXT NOT NULL,
    period_key TEXT NOT NULL,
    title TEXT NOT NULL,
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL,
    generator TEXT NOT NULL DEFAULT 'local',
    content_md TEXT NOT NULL,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    UNIQUE(period_type, period_key)
);
CREATE INDEX IF NOT EXISTS idx_reports_period ON reports(period_type, period_key);
"""


class Storage:
    """Thread-safe SQLite wrapper with automatic migrations."""

    def __init__(self, db_path: Path = DB_FILE):
        self.db_path = Path(db_path)
        ensure_secure_dir(self.db_path.parent)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(SCHEMA_SQL)
            self._migrate_columns()
            self._conn.commit()

    def _table_columns(self, table: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r["name"]) for r in rows}

    def _migrate_columns(self) -> None:
        act_cols = self._table_columns("activities")
        if "project_name" not in act_cols:
            self._conn.execute("ALTER TABLE activities ADD COLUMN project_name TEXT NOT NULL DEFAULT ''")
        if "file_name" not in act_cols:
            self._conn.execute("ALTER TABLE activities ADD COLUMN file_name TEXT NOT NULL DEFAULT ''")

        git_cols = self._table_columns("git_commits")
        if "changed_files" not in git_cols:
            self._conn.execute("ALTER TABLE git_commits ADD COLUMN changed_files TEXT NOT NULL DEFAULT ''")
        if "diff_summary" not in git_cols:
            self._conn.execute("ALTER TABLE git_commits ADD COLUMN diff_summary TEXT NOT NULL DEFAULT ''")

        sh_cols = self._table_columns("shell_commands")
        if "cwd" not in sh_cols:
            self._conn.execute("ALTER TABLE shell_commands ADD COLUMN cwd TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    # ---------- KV State ----------

    def get_state(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_state(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._conn.commit()

    # ---------- Activities ----------

    def insert_activity(
        self,
        start_ts: float,
        end_ts: float,
        duration_sec: float,
        app_name: str,
        app_class: str,
        category: str,
        window_title: str,
        pid: int = 0,
        project_name: str = "",
        file_name: str = "",
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO activities (
                    start_ts, end_ts, duration_sec, app_name, app_class,
                    category, window_title, pid, project_name, file_name
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    start_ts,
                    end_ts,
                    max(0.0, duration_sec),
                    app_name,
                    app_class,
                    category,
                    window_title,
                    pid,
                    project_name,
                    file_name,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_activity_end(self, activity_id: int, end_ts: float, duration_sec: float) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE activities SET end_ts = ?, duration_sec = ? WHERE id = ?",
                (end_ts, max(0.0, duration_sec), activity_id),
            )
            self._conn.commit()

    def get_activities(
        self,
        start_ts: float,
        end_ts: float,
        search: str = "",
        limit: Optional[int] = None,
    ) -> List[ActivityRecord]:
        sql = """
            SELECT id, start_ts, end_ts, duration_sec, app_name, app_class,
                   category, window_title, pid, project_name, file_name
            FROM activities
            WHERE end_ts >= ? AND start_ts <= ?
        """
        params: List[Any] = [start_ts, end_ts]
        if search.strip():
            like = f"%{search.strip()}%"
            sql += " AND (app_name LIKE ? OR window_title LIKE ? OR category LIKE ? OR project_name LIKE ? OR file_name LIKE ?)"
            params.extend([like, like, like, like, like])
        sql += " ORDER BY start_ts DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [ActivityRecord(**dict(r)) for r in rows]

    def delete_activity(self, activity_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM activities WHERE id = ?", (activity_id,))
            self._conn.commit()

    def get_total_active_seconds(self, start_ts: float, end_ts: float) -> float:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COALESCE(SUM(
                    MAX(0.0, MIN(end_ts, ?) - MAX(start_ts, ?))
                ), 0.0) AS total
                FROM activities
                WHERE end_ts >= ? AND start_ts <= ?
                """,
                (end_ts, start_ts, start_ts, end_ts),
            ).fetchone()
        return float(row["total"]) if row else 0.0

    def get_app_breakdown(self, start_ts: float, end_ts: float, limit: int = 15) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT app_name, category,
                       SUM(MAX(0.0, MIN(end_ts, ?) - MAX(start_ts, ?))) AS total_sec,
                       COUNT(*) AS sessions
                FROM activities
                WHERE end_ts >= ? AND start_ts <= ?
                GROUP BY app_name, category
                HAVING total_sec > 0
                ORDER BY total_sec DESC
                LIMIT ?
                """,
                (end_ts, start_ts, start_ts, end_ts, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_category_breakdown(self, start_ts: float, end_ts: float) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT category,
                       SUM(MAX(0.0, MIN(end_ts, ?) - MAX(start_ts, ?))) AS total_sec
                FROM activities
                WHERE end_ts >= ? AND start_ts <= ?
                GROUP BY category
                HAVING total_sec > 0
                ORDER BY total_sec DESC
                """,
                (end_ts, start_ts, start_ts, end_ts),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_project_file_breakdown(self, start_ts: float, end_ts: float, limit: int = 25) -> List[Dict[str, Any]]:
        """Aggregate active time by detected project_name and file_name (from IDE/editor/terminal)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT project_name, file_name, app_name,
                       SUM(MAX(0.0, MIN(end_ts, ?) - MAX(start_ts, ?))) AS total_sec
                FROM activities
                WHERE end_ts >= ? AND start_ts <= ?
                  AND (project_name != '' OR file_name != '')
                GROUP BY project_name, file_name, app_name
                HAVING total_sec >= 5
                ORDER BY total_sec DESC
                LIMIT ?
                """,
                (end_ts, start_ts, start_ts, end_ts, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_window_breakdown(self, start_ts: float, end_ts: float, limit: int = 25) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT app_name,
                       MAX(category) AS category,
                       window_title,
                       MAX(project_name) AS project_name,
                       MAX(file_name) AS file_name,
                       SUM(MAX(0.0, MIN(end_ts, ?) - MAX(start_ts, ?))) AS total_sec,
                       COUNT(*) AS sessions
                FROM activities
                WHERE end_ts >= ? AND start_ts <= ?
                GROUP BY app_name, window_title
                HAVING total_sec >= 5
                ORDER BY total_sec DESC
                LIMIT ?
                """,
                (end_ts, start_ts, start_ts, end_ts, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_daily_active_seconds(self, start_ts: float, end_ts: float) -> Dict[str, float]:
        """Compute per-day active seconds across [start_ts, end_ts] using a single SQL query."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT start_ts, end_ts
                FROM activities
                WHERE end_ts >= ? AND start_ts <= ?
                """,
                (start_ts, end_ts),
            ).fetchall()

        daily: Dict[str, float] = defaultdict(float)
        for row in rows:
            s = max(float(row["start_ts"]), start_ts)
            e = min(float(row["end_ts"]), end_ts)
            if e <= s:
                continue
            cur = dt.datetime.fromtimestamp(s).date()
            end_d = dt.datetime.fromtimestamp(e).date()
            while cur <= end_d:
                day_start = dt.datetime.combine(cur, dt.time.min).timestamp()
                day_end = dt.datetime.combine(cur + dt.timedelta(days=1), dt.time.min).timestamp()
                seg = min(e, day_end) - max(s, day_start)
                if seg > 0:
                    daily[cur.strftime("%Y-%m-%d")] += seg
                cur += dt.timedelta(days=1)
        return dict(daily)

    def has_period_data(self, start_ts: float, end_ts: float) -> bool:
        """Fast check whether any work evidence exists within [start_ts, end_ts]."""
        if self.get_total_active_seconds(start_ts, end_ts) >= 60:
            return True
        queries = (
            ("SELECT 1 FROM git_commits WHERE committed_ts >= ? AND committed_ts <= ? LIMIT 1", (start_ts, end_ts)),
            ("SELECT 1 FROM code_snapshots WHERE captured_ts >= ? AND captured_ts <= ? LIMIT 1", (start_ts, end_ts)),
            ("SELECT 1 FROM shell_commands WHERE executed_ts >= ? AND executed_ts <= ? LIMIT 1", (start_ts, end_ts)),
            ("SELECT 1 FROM screen_insights WHERE captured_ts >= ? AND captured_ts <= ? LIMIT 1", (start_ts, end_ts)),
            ("SELECT 1 FROM notes WHERE created_ts >= ? AND created_ts <= ? LIMIT 1", (start_ts, end_ts)),
        )
        with self._lock:
            for sql, params in queries:
                if self._conn.execute(sql, params).fetchone() is not None:
                    return True
        return False

    def get_time_span(self, start_ts: float, end_ts: float) -> Tuple[Optional[float], Optional[float]]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MIN(MAX(start_ts, ?)) AS first_ts, MAX(MIN(end_ts, ?)) AS last_ts
                FROM activities
                WHERE end_ts >= ? AND start_ts <= ?
                """,
                (start_ts, end_ts, start_ts, end_ts),
            ).fetchone()
        if not row or row["first_ts"] is None:
            return None, None
        return float(row["first_ts"]), float(row["last_ts"])

    # ---------- Notes ----------

    def add_note(self, content: str, tag: str = "日常", created_ts: Optional[float] = None) -> int:
        ts = created_ts if created_ts is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO notes (created_ts, tag, content) VALUES (?, ?, ?)",
                (ts, tag.strip() or "日常", content.strip()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_notes(self, start_ts: float, end_ts: float) -> List[NoteRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, created_ts, tag, content
                FROM notes
                WHERE created_ts >= ? AND created_ts <= ?
                ORDER BY created_ts DESC
                """,
                (start_ts, end_ts),
            ).fetchall()
        return [NoteRecord(**dict(r)) for r in rows]

    def delete_note(self, note_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
            self._conn.commit()

    # ---------- Git Commits ----------

    def upsert_git_commits(self, commits: List[Dict[str, Any]]) -> int:
        if not commits:
            return 0
        normalized = []
        for c in commits:
            item = dict(c)
            item.setdefault("changed_files", "")
            item.setdefault("diff_summary", "")
            normalized.append(item)

        with self._lock:
            repo_paths = {str(c["repo_path"]) for c in normalized}
            existing_keys: set[tuple[str, str]] = set()
            for rp in repo_paths:
                rows = self._conn.execute(
                    "SELECT commit_hash FROM git_commits WHERE repo_path = ?",
                    (rp,),
                ).fetchall()
                for r in rows:
                    existing_keys.add((rp, str(r["commit_hash"])))

            new_count = 0
            seen_batch: set[tuple[str, str]] = set()
            for item in normalized:
                k = (str(item["repo_path"]), str(item["commit_hash"]))
                if k not in existing_keys and k not in seen_batch:
                    new_count += 1
                seen_batch.add(k)

            self._conn.executemany(
                """
                INSERT INTO git_commits
                (repo_name, repo_path, commit_hash, author, committed_ts, message,
                 files_changed, insertions, deletions, changed_files, diff_summary)
                VALUES (:repo_name, :repo_path, :commit_hash, :author, :committed_ts, :message,
                        :files_changed, :insertions, :deletions, :changed_files, :diff_summary)
                ON CONFLICT(repo_path, commit_hash) DO UPDATE SET
                    changed_files = CASE WHEN excluded.changed_files != '' THEN excluded.changed_files ELSE git_commits.changed_files END,
                    diff_summary = CASE WHEN excluded.diff_summary != '' THEN excluded.diff_summary ELSE git_commits.diff_summary END
                """,
                normalized,
            )
            self._conn.commit()
            return new_count

    def get_known_git_commits(self, repo_path: str) -> Dict[str, bool]:
        """Return {commit_hash: has_diff_or_empty} for already-stored commits in a repo."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT commit_hash,
                       (diff_summary != '' OR changed_files != '' OR files_changed = 0) AS has_diff
                FROM git_commits
                WHERE repo_path = ?
                """,
                (repo_path,),
            ).fetchall()
        return {str(r["commit_hash"]): bool(r["has_diff"]) for r in rows}

    def get_git_commits(self, start_ts: float, end_ts: float) -> List[GitCommitRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, repo_name, repo_path, commit_hash, author, committed_ts, message,
                       files_changed, insertions, deletions, changed_files, diff_summary
                FROM git_commits
                WHERE committed_ts >= ? AND committed_ts <= ?
                ORDER BY committed_ts DESC
                """,
                (start_ts, end_ts),
            ).fetchall()
        return [GitCommitRecord(**dict(r)) for r in rows]

    # ---------- Code Working-Tree Snapshots (Uncommitted Work) ----------

    def save_code_snapshot_if_changed(
        self,
        repo_name: str,
        repo_path: str,
        branch: str,
        status_hash: str,
        changed_files: str,
        insertions: int,
        deletions: int,
        diff_summary: str,
        captured_ts: Optional[float] = None,
    ) -> Optional[int]:
        ts = captured_ts if captured_ts is not None else time.time()
        with self._lock:
            last = self._conn.execute(
                """
                SELECT id, status_hash FROM code_snapshots
                WHERE repo_path = ?
                ORDER BY captured_ts DESC
                LIMIT 1
                """,
                (repo_path,),
            ).fetchone()
            if last and last["status_hash"] == status_hash:
                return None
            cur = self._conn.execute(
                """
                INSERT INTO code_snapshots
                (captured_ts, repo_name, repo_path, branch, status_hash,
                 changed_files, insertions, deletions, diff_summary)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, repo_name, repo_path, branch, status_hash, changed_files, insertions, deletions, diff_summary),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_code_snapshots(self, start_ts: float, end_ts: float, limit: int = 50) -> List[CodeSnapshotRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, captured_ts, repo_name, repo_path, branch, status_hash,
                       changed_files, insertions, deletions, diff_summary
                FROM code_snapshots
                WHERE captured_ts >= ? AND captured_ts <= ?
                ORDER BY captured_ts DESC
                LIMIT ?
                """,
                (start_ts, end_ts, limit),
            ).fetchall()
        return [CodeSnapshotRecord(**dict(r)) for r in rows]

    # ---------- Shell Commands ----------

    def insert_shell_commands(self, commands: List[Dict[str, Any]]) -> int:
        if not commands:
            return 0
        normalized = []
        for c in commands:
            item = dict(c)
            item.setdefault("cwd", "")
            normalized.append(item)
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO shell_commands (executed_ts, shell, command, category, cwd)
                VALUES (:executed_ts, :shell, :command, :category, :cwd)
                """,
                normalized,
            )
            self._conn.commit()
            return len(normalized)

    def insert_shell_commands_dedup(self, commands: List[Dict[str, Any]], window_sec: float = 90.0) -> int:
        """Insert shell commands while deduplicating identical commands within +-window_sec."""
        if not commands:
            return 0
        inserted = 0
        with self._lock:
            for c in commands:
                cmd_text = str(c["command"])
                ts = float(c["executed_ts"])
                cwd = str(c.get("cwd") or "")
                existing = self._conn.execute(
                    """
                    SELECT id, cwd FROM shell_commands
                    WHERE command = ? AND executed_ts >= ? AND executed_ts <= ?
                    ORDER BY executed_ts DESC
                    LIMIT 1
                    """,
                    (cmd_text, ts - window_sec, ts + window_sec),
                ).fetchone()
                if existing is not None:
                    if not existing["cwd"] and cwd:
                        self._conn.execute(
                            "UPDATE shell_commands SET cwd = ? WHERE id = ?",
                            (cwd, existing["id"]),
                        )
                    continue
                self._conn.execute(
                    """
                    INSERT INTO shell_commands (executed_ts, shell, command, category, cwd)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (ts, str(c["shell"]), cmd_text, str(c["category"]), cwd),
                )
                inserted += 1
            self._conn.commit()
        return inserted

    def get_shell_commands(self, start_ts: float, end_ts: float, limit: int = 120) -> List[ShellCommandRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, executed_ts, shell, command, category, cwd
                FROM shell_commands
                WHERE executed_ts >= ? AND executed_ts <= ?
                ORDER BY executed_ts DESC
                LIMIT ?
                """,
                (start_ts, end_ts, limit),
            ).fetchall()
        return [ShellCommandRecord(**dict(r)) for r in rows]

    # ---------- Screen Insights (Vision LLM) ----------

    def insert_screen_insight(
        self,
        app_name: str,
        window_title: str,
        project_name: str,
        summary: str,
        image_path: str = "",
        captured_ts: Optional[float] = None,
    ) -> int:
        ts = captured_ts if captured_ts is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO screen_insights (captured_ts, app_name, window_title, project_name, summary, image_path)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, app_name, window_title, project_name, summary.strip(), image_path),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_screen_insights(self, start_ts: float, end_ts: float, limit: int = 80) -> List[ScreenInsightRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, captured_ts, app_name, window_title, project_name, summary, image_path
                FROM screen_insights
                WHERE captured_ts >= ? AND captured_ts <= ?
                ORDER BY captured_ts DESC
                LIMIT ?
                """,
                (start_ts, end_ts, limit),
            ).fetchall()
        return [ScreenInsightRecord(**dict(r)) for r in rows]

    def _remove_screenshot_if_managed(self, image_path: str) -> None:
        if not image_path:
            return
        try:
            target = Path(image_path).resolve()
            managed_root = SCREENSHOT_DIR.resolve()
            if (target == managed_root or managed_root in target.parents) and target.is_file():
                target.unlink()
        except OSError as exc:
            _logger.warning("Failed to remove screenshot %s: %s", image_path, exc)

    def delete_screen_insight(self, insight_id: int) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT image_path FROM screen_insights WHERE id = ?",
                (insight_id,),
            ).fetchone()
            self._conn.execute("DELETE FROM screen_insights WHERE id = ?", (insight_id,))
            self._conn.commit()
        if row and row["image_path"]:
            self._remove_screenshot_if_managed(str(row["image_path"]))

    def prune_old_data(self, retention_days: int) -> Dict[str, int]:
        """Delete raw telemetry older than retention_days while preserving reports and notes."""
        if retention_days <= 0:
            return {}
        cutoff = time.time() - retention_days * 86400
        counts: Dict[str, int] = {}
        image_paths: List[str] = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT image_path FROM screen_insights WHERE captured_ts < ? AND image_path != ''",
                (cutoff,),
            ).fetchall()
            image_paths = [str(r["image_path"]) for r in rows]

            for table, ts_col in (
                ("activities", "end_ts"),
                ("code_snapshots", "captured_ts"),
                ("shell_commands", "executed_ts"),
                ("screen_insights", "captured_ts"),
            ):
                cur = self._conn.execute(f"DELETE FROM {table} WHERE {ts_col} < ?", (cutoff,))
                counts[table] = max(0, int(cur.rowcount))
            self._conn.commit()

        for img_path in image_paths:
            self._remove_screenshot_if_managed(img_path)
        return counts

    # ---------- Reports ----------

    def save_report(
        self,
        period_type: str,
        period_key: str,
        title: str,
        start_ts: float,
        end_ts: float,
        generator: str,
        content_md: str,
    ) -> int:
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM reports WHERE period_type = ? AND period_key = ?",
                (period_type, period_key),
            ).fetchone()
            if existing:
                self._conn.execute(
                    """
                    UPDATE reports
                    SET title = ?, start_ts = ?, end_ts = ?, generator = ?, content_md = ?, updated_ts = ?
                    WHERE id = ?
                    """,
                    (title, start_ts, end_ts, generator, content_md, now, existing["id"]),
                )
                self._conn.commit()
                return int(existing["id"])
            cur = self._conn.execute(
                """
                INSERT INTO reports (period_type, period_key, title, start_ts, end_ts, generator, content_md, created_ts, updated_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (period_type, period_key, title, start_ts, end_ts, generator, content_md, now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_report(self, period_type: str, period_key: str) -> Optional[ReportRecord]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, period_type, period_key, title, start_ts, end_ts, generator, content_md, created_ts, updated_ts
                FROM reports
                WHERE period_type = ? AND period_key = ?
                """,
                (period_type, period_key),
            ).fetchone()
        return ReportRecord(**dict(row)) if row else None

    def list_reports(self, period_type: Optional[str] = None, limit: int = 100) -> List[ReportRecord]:
        sql = """
            SELECT id, period_type, period_key, title, start_ts, end_ts, generator, content_md, created_ts, updated_ts
            FROM reports
        """
        params: List[Any] = []
        if period_type:
            sql += " WHERE period_type = ?"
            params.append(period_type)
        sql += " ORDER BY period_key DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [ReportRecord(**dict(r)) for r in rows]

    def delete_report(self, report_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM reports WHERE id = ?", (report_id,))
            self._conn.commit()
