"""Full-text work memory retrieval and LLM-powered Q&A (inspired by MineContext / LifeTrace)."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Dict, List, Tuple

from .config import AppConfig
from .privacy import redact_secrets
from .storage import Storage
from .summarizer import call_llm_chat

_STOPWORDS = {
    "我", "你", "他", "她", "它", "我们", "最近", "上周", "本周", "今天", "昨天", "前天",
    "上个月", "本月", "干了", "做了", "什么", "哪些", "哪个", "哪里", "怎么", "如何", "为什么",
    "改了", "修改", "用过", "跑了", "运行", "命令", "代码", "文件", "项目", "工作", "时候",
    "the", "what", "did", "when", "where", "how", "which", "last", "week", "today", "yesterday",
}

_SOURCE_LABELS = {
    "commit": "Git 提交",
    "snapshot": "未提交改动",
    "shell": "终端命令",
    "note": "工作笔记",
    "vision": "视觉洞察",
    "activity": "窗口活动",
    "report": "历史总结",
}


def extract_search_keywords(question: str) -> List[str]:
    """Extract high-signal search keywords (ASCII tokens + Chinese phrases) from a natural-language question."""
    raw = (question or "").strip()
    if not raw:
        return []
    tokens = re.findall(r"[A-Za-z0-9_./:-]{2,}|[\u4e00-\u9fff]{2,}", raw)
    keywords: List[str] = []
    seen = set()
    for tok in tokens:
        low = tok.lower()
        if low in _STOPWORDS:
            continue
        # Also trim trailing/leading common particles from Chinese chunks
        cleaned = re.sub(r"^(?:在|把|用|和|与|关于|查看|帮我|请问|一下)|(?:的|了|吗|呢|啊|吧)$", "", tok)
        if len(cleaned) < 2 or cleaned.lower() in _STOPWORDS:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            keywords.append(cleaned)
    return keywords or [raw]


def infer_lookback_days(question: str, default_days: int = 90) -> int:
    q = (question or "").lower()
    if "今天" in q or "today" in q:
        return max(2, min(default_days, 2))
    if "昨天" in q or "yesterday" in q:
        return max(3, min(default_days, 3))
    if "上周" in q or "本周" in q or "这周" in q or "week" in q:
        return max(14, min(default_days, 14))
    if "上个月" in q or "本月" in q or "month" in q:
        return max(60, min(default_days, 60))
    return default_days


def retrieve_memory_evidence(
    storage: Storage,
    question: str,
    days: int = 90,
    limit: int = 30,
) -> List[Dict[str, Any]]:
    """Retrieve deduplicated evidence rows matching a natural-language query."""
    keywords = extract_search_keywords(question)
    effective_days = infer_lookback_days(question, default_days=days)

    merged: List[Dict[str, Any]] = []
    seen: set[Tuple[str, int]] = set()

    # Search full keyword string first, then individual tokens
    queries = [" ".join(keywords[:5])]
    for kw in keywords[:5]:
        if kw not in queries:
            queries.append(kw)

    for q in queries:
        hits = storage.search_work_memory(q, days=effective_days, limit=limit)
        for h in hits:
            key = (str(h["source_type"]), int(h["source_id"]))
            if key in seen:
                continue
            seen.add(key)
            merged.append(h)
            if len(merged) >= limit:
                return merged
    return merged


def _format_offline_answer(question: str, hits: List[Dict[str, Any]]) -> str:
    if not hits:
        return f"### 检索结果：`{question}`\n\n> 未在近期本地工作记忆中找到匹配记录，可尝试缩短关键词或扩大时间范围。"
    lines = [f"### 本地工作记忆检索结果（共匹配 {len(hits)} 条）", ""]
    for h in hits[:15]:
        t_str = dt.datetime.fromtimestamp(float(h["ts"])).strftime("%Y-%m-%d %H:%M")
        src = _SOURCE_LABELS.get(str(h["source_type"]), str(h["source_type"]))
        title = redact_secrets(str(h["title"]))
        body = redact_secrets(str(h["body"]).replace("\n", " "))[:180]
        lines.append(f"- **[{src}]** `{t_str}` — {title}")
        if body:
            lines.append(f"  > {body}")
    return "\n".join(lines)


def ask_work_memory(
    storage: Storage,
    config: AppConfig,
    question: str,
    days: int = 90,
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Answer a question over local work history.
    Returns (markdown_answer, evidence_hits).
    """
    hits = retrieve_memory_evidence(storage, question, days=days, limit=25)
    if not (config.llm_enabled and config.llm_base_url.strip() and config.llm_model.strip()):
        return _format_offline_answer(question, hits), hits

    if not hits:
        return _format_offline_answer(question, hits), hits

    evidence_lines: List[str] = []
    total_chars = 0
    for h in hits:
        t_str = dt.datetime.fromtimestamp(float(h["ts"])).strftime("%Y-%m-%d %H:%M")
        src = _SOURCE_LABELS.get(str(h["source_type"]), str(h["source_type"]))
        title = redact_secrets(str(h["title"]))
        body = redact_secrets(str(h["body"]))[:500]
        entry = f"- [{src}] ({t_str}) {title}\n  {body}"
        if total_chars + len(entry) > 9000:
            break
        evidence_lines.append(entry)
        total_chars += len(entry)

    sys_msg = (
        "你是用户的个人本地工作记忆助手。请严格基于下面检索出的真实工作证据（Git 提交、代码快照、终端命令、"
        "窗口活动、视觉洞察、笔记与历史报告），用清晰准确的中文回答用户的问题。\n"
        "要求：\n"
        "1. 给出明确结论，并附上具体时间、仓库/项目名、文件名或命令作为依据。\n"
        "2. 如果证据不足以完整回答，如实说明缺口，绝不编造。"
    )
    user_msg = f"用户问题：{question.strip()}\n\n检索到的本地工作证据：\n" + "\n".join(evidence_lines)
    answer = call_llm_chat(
        base_url=config.llm_base_url,
        api_key=config.llm_api_key,
        model=config.llm_model,
        system_msg=sys_msg,
        user_msg=user_msg,
        temperature=0.2,
        proxy=config.llm_proxy,
    )
    return answer, hits
