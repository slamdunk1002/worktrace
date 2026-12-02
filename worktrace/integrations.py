"""External integrations: Obsidian Daily Note sync and Feishu/DingTalk/WeCom Webhook push."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict

from .summarizer import build_url_opener

WEBHOOK_TYPES = ("飞书", "钉钉", "企业微信", "通用 JSON")


def _resolve_obsidian_relpath(template: str, period_type: str, period_key: str) -> str:
    tpl = (template or "Daily/{date}.md").strip().lstrip("/\\")
    if not tpl:
        tpl = "Daily/{date}.md"
    rel = (
        tpl.replace("{date}", period_key)
        .replace("{period_key}", period_key)
        .replace("{period_type}", period_type)
    )
    if not rel.endswith(".md"):
        rel += ".md"
    return rel


def sync_report_to_obsidian(
    vault_dir: str,
    template: str,
    period_type: str,
    period_key: str,
    title: str,
    content_md: str,
) -> Path:
    """
    Idempotently write or update a WorkTrace summary section inside an Obsidian Markdown note.
    Preserves any manual notes written outside the WORKTRACE marker comments.
    """
    vault_str = (vault_dir or "").strip()
    if not vault_str:
        raise ValueError("请先在「偏好设置」中配置 Obsidian Vault 根目录")
    vault_root = Path(vault_str).expanduser().resolve()
    if not vault_root.is_dir():
        raise ValueError(f"Obsidian Vault 目录不存在：{vault_root}")

    rel_path = _resolve_obsidian_relpath(template, period_type, period_key)
    target = (vault_root / rel_path).resolve()
    if target != vault_root and vault_root not in target.parents:
        raise ValueError("Obsidian 笔记路径不能超出 Vault 根目录")

    target.parent.mkdir(parents=True, exist_ok=True)
    start_mark = f"<!-- WORKTRACE:START {period_type}:{period_key} -->"
    end_mark = f"<!-- WORKTRACE:END {period_type}:{period_key} -->"
    block = f"{start_mark}\n{content_md.strip()}\n{end_mark}"

    if target.is_file():
        existing = target.read_text(encoding="utf-8", errors="ignore")
        pattern = re.compile(
            re.escape(start_mark) + r"[\s\S]*?" + re.escape(end_mark),
            re.MULTILINE,
        )
        if pattern.search(existing):
            updated = pattern.sub(lambda _m: block, existing, count=1)
        else:
            sep = "\n\n" if existing.strip() else ""
            updated = existing.rstrip() + sep + block + "\n"
    else:
        updated = f"# {period_key}\n\n{block}\n"

    target.write_text(updated, encoding="utf-8")
    return target


def build_webhook_payload(webhook_type: str, title: str, content_md: str) -> Dict[str, Any]:
    """Build platform-specific Markdown/Card payload for Feishu, DingTalk, WeCom, or generic JSON."""
    wtype = (webhook_type or "飞书").strip()
    clean_title = (title or "WorkTrace 工作总结").strip()[:120]
    body = (content_md or "").strip()

    if wtype == "飞书":
        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": clean_title},
                    "template": "indigo",
                },
                "elements": [
                    {"tag": "markdown", "content": body[:6000]},
                ],
            },
        }

    if wtype == "钉钉":
        text = body[:4000]
        if not text.lstrip().startswith("#"):
            text = f"### {clean_title}\n\n{text}"
        return {
            "msgtype": "markdown",
            "markdown": {
                "title": clean_title,
                "text": text,
            },
        }

    if wtype == "企业微信":
        # WeCom markdown limit is ~4096 bytes
        text = body[:3200]
        return {
            "msgtype": "markdown",
            "markdown": {
                "content": text,
            },
        }

    return {
        "title": clean_title,
        "content": body,
    }


def push_report_to_webhook(
    webhook_type: str,
    webhook_url: str,
    title: str,
    content_md: str,
    proxy: str = "",
    timeout: int = 20,
) -> str:
    """Push a report to Feishu / DingTalk / WeCom / generic webhook endpoint."""
    url = (webhook_url or "").strip()
    if not url:
        raise ValueError("请先在「偏好设置」中填写 Webhook URL")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("Webhook URL 必须以 http:// 或 https:// 开头")

    payload = build_webhook_payload(webhook_type, title, content_md)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "WorkTrace/1.1",
        },
        method="POST",
    )
    opener = build_url_opener(proxy)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:240]
        except Exception:
            pass
        raise RuntimeError(f"Webhook 推送失败 (HTTP {e.code}): {err_body or e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接 Webhook 地址: {e.reason}") from e

    if raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                code = parsed.get("code", parsed.get("errcode", parsed.get("StatusCode", 0)))
                if code not in (0, None, "0"):
                    msg = parsed.get("msg") or parsed.get("errmsg") or parsed.get("StatusMessage") or raw[:200]
                    raise RuntimeError(f"Webhook 返回错误 (code={code}): {msg}")
        except json.JSONDecodeError:
            pass
    return raw.strip() or "OK"
