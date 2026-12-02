"""Zero-dependency read-only MCP (Model Context Protocol) stdio server for WorkTrace."""

from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import APP_VERSION
from .config import AppConfig, CONFIG_FILE, DB_FILE
from .logging_utils import get_logger, setup_logging
from .privacy import redact_secrets
from .storage import Storage
from .summarizer import (
    collect_period_data,
    generate_local_markdown,
    make_daily_period,
    make_monthly_period,
    make_weekly_period,
)

_logger = get_logger(__name__)

MCP_PROTOCOL_VERSION = "2024-11-05"


class WorkTraceMCPServer:
    """Read-only MCP tool server exposing WorkTrace history and summaries."""

    def __init__(self, storage: Storage, config: Optional[AppConfig] = None) -> None:
        self.storage = storage
        self.config = config or AppConfig()

    @staticmethod
    def tool_definitions() -> List[Dict[str, Any]]:
        return [
            {
                "name": "get_work_summary",
                "description": "Get structured work summary (active hours, focus score, git diffs, shell commands, notes) for a day/week/month.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "period_type": {
                            "type": "string",
                            "enum": ["daily", "weekly", "monthly"],
                            "default": "daily",
                        },
                        "date": {
                            "type": "string",
                            "description": "Anchor date in YYYY-MM-DD format (defaults to today).",
                        },
                    },
                },
            },
            {
                "name": "search_work_history",
                "description": "Full-text search across WorkTrace commits, uncommitted diffs, shell commands, window titles, vision insights, notes, and reports.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query or keywords."},
                        "days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 365},
                        "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "get_recent_code_changes",
                "description": "List recent git commits and uncommitted working-tree snapshots captured by WorkTrace.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "days": {"type": "integer", "default": 7, "minimum": 1, "maximum": 90},
                        "repo_name": {"type": "string", "description": "Optional repository name filter."},
                    },
                },
            },
            {
                "name": "get_saved_report",
                "description": "Retrieve a previously generated/edited daily, weekly, or monthly report.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "period_type": {
                            "type": "string",
                            "enum": ["daily", "weekly", "monthly"],
                            "default": "daily",
                        },
                        "period_key": {
                            "type": "string",
                            "description": "Optional key like '2026-12-02', '2026-W49', or '2026-12'. Defaults to latest.",
                        },
                    },
                },
            },
        ]

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> str:
        args = arguments or {}
        if name == "get_work_summary":
            period_type = str(args.get("period_type") or "daily").lower()
            date_str = str(args.get("date") or "").strip()
            anchor = dt.date.fromisoformat(date_str) if date_str else dt.date.today()
            if period_type == "weekly":
                period = make_weekly_period(anchor)
            elif period_type == "monthly":
                period = make_monthly_period(anchor.year, anchor.month)
            else:
                period = make_daily_period(anchor)
            data = collect_period_data(self.storage, period)
            return redact_secrets(generate_local_markdown(data))

        if name == "search_work_history":
            query = str(args.get("query") or "").strip()
            days = max(1, min(365, int(args.get("days") or 30)))
            limit = max(1, min(100, int(args.get("limit") or 20)))
            hits = self.storage.search_work_memory(query, days=days, limit=limit)
            cleaned = []
            for h in hits:
                cleaned.append(
                    {
                        "source_type": h["source_type"],
                        "time": dt.datetime.fromtimestamp(float(h["ts"])).strftime("%Y-%m-%d %H:%M:%S"),
                        "title": redact_secrets(str(h["title"])),
                        "body": redact_secrets(str(h["body"]))[:800],
                    }
                )
            return json.dumps({"query": query, "count": len(cleaned), "results": cleaned}, ensure_ascii=False, indent=2)

        if name == "get_recent_code_changes":
            days = max(1, min(90, int(args.get("days") or 7)))
            repo_filter = str(args.get("repo_name") or "").strip().lower()
            now = time.time()
            start_ts = now - days * 86400
            commits = self.storage.get_git_commits(start_ts, now + 60)
            snaps = self.storage.get_code_snapshots(start_ts, now + 60, limit=30)
            if repo_filter:
                commits = [c for c in commits if repo_filter in c.repo_name.lower()]
                snaps = [s for s in snaps if repo_filter in s.repo_name.lower()]
            payload = {
                "commits": [
                    {
                        "repo": c.repo_name,
                        "hash": c.commit_hash[:7],
                        "time": dt.datetime.fromtimestamp(c.committed_ts).strftime("%Y-%m-%d %H:%M"),
                        "message": redact_secrets(c.message),
                        "files": c.changed_files,
                        "diff_summary": redact_secrets(c.diff_summary)[:800],
                    }
                    for c in commits[:25]
                ],
                "uncommitted_snapshots": [
                    {
                        "repo": s.repo_name,
                        "branch": s.branch,
                        "time": dt.datetime.fromtimestamp(s.captured_ts).strftime("%Y-%m-%d %H:%M"),
                        "files": s.changed_files,
                        "diff_summary": redact_secrets(s.diff_summary)[:800],
                    }
                    for s in snaps[:15]
                ],
            }
            return json.dumps(payload, ensure_ascii=False, indent=2)

        if name == "get_saved_report":
            period_type = str(args.get("period_type") or "daily").lower()
            period_key = str(args.get("period_key") or "").strip()
            rec = None
            if period_key:
                rec = self.storage.get_report(period_type, period_key)
            else:
                reports = self.storage.list_reports(period_type=period_type, limit=1)
                rec = reports[0] if reports else None
            if rec is None:
                return "未找到匹配的已保存报告。"
            return redact_secrets(rec.content_md)

        raise ValueError(f"Unknown tool: {name}")

    def handle_request(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications without id do not expect a JSON-RPC response
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "worktrace-mcp", "version": APP_VERSION},
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": self.tool_definitions()},
                }
            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = params.get("arguments") or {}
                text = self.call_tool(tool_name, arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": False,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            _logger.warning("MCP request %s failed: %s", method, exc)
            if method == "tools/call":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }


def serve_stdio(db_path: Path = DB_FILE, config_path: Path = CONFIG_FILE) -> int:
    """Run newline-delimited JSON-RPC MCP server on stdin/stdout."""
    setup_logging()
    config = AppConfig.load(config_path)
    storage = Storage(db_path)
    server = WorkTraceMCPServer(storage, config)
    try:
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue
            resp = server.handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        storage.close()
    return 0


def main() -> int:
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
