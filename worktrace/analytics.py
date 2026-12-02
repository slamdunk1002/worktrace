"""Focus metrics and semantic work-block timeline merging (inspired by Rize / Dayflow)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .storage import ActivityRecord

DEEP_FOCUS_CATEGORIES = {"编程开发", "文档与笔记"}
DEEP_FOCUS_MIN_SEC = 1200.0  # 20 minutes


@dataclass
class WorkBlock:
    start_ts: float
    end_ts: float
    duration_sec: float
    label: str
    category: str
    project_name: str = ""
    apps: List[str] = field(default_factory=list)
    files: List[str] = field(default_factory=list)
    switches: int = 1
    is_deep_focus: bool = False


@dataclass
class FocusMetrics:
    total_sec: float
    deep_focus_sec: float
    deep_focus_blocks: int
    longest_focus_sec: float
    context_switches: int
    switches_per_hour: float
    focus_score: int


def _block_key(rec: ActivityRecord) -> Tuple[str, str]:
    proj = (rec.project_name or "").strip()
    if proj:
        return ("proj", proj)
    return ("cat", (rec.category or "其他").strip())


def _block_label(rec: ActivityRecord) -> str:
    proj = (rec.project_name or "").strip()
    if proj:
        return f"{proj} · {rec.category}"
    return f"{rec.category}（{rec.app_name}）"


def _add_unique(items: List[str], value: str, max_items: int = 8) -> None:
    v = (value or "").strip()
    if v and v not in items and len(items) < max_items:
        items.append(v)


def _new_block(rec: ActivityRecord) -> WorkBlock:
    dur = max(0.0, float(rec.end_ts) - float(rec.start_ts))
    if dur <= 0.0:
        dur = max(0.0, float(rec.duration_sec))
    apps: List[str] = []
    files: List[str] = []
    _add_unique(apps, rec.app_name)
    _add_unique(files, rec.file_name)
    return WorkBlock(
        start_ts=float(rec.start_ts),
        end_ts=float(rec.end_ts),
        duration_sec=dur,
        label=_block_label(rec),
        category=rec.category,
        project_name=rec.project_name or "",
        apps=apps,
        files=files,
        switches=1,
        is_deep_focus=False,
    )


def build_work_blocks(
    activities: List[ActivityRecord],
    max_gap_sec: float = 180.0,
    min_block_sec: float = 15.0,
    brief_glance_sec: float = 45.0,
) -> List[WorkBlock]:
    """
    Merge fragmented activity rows into contiguous semantic work blocks.
    Brief glances (< 45s) between two activities of the same project/category are absorbed
    while still counting context switches.
    """
    if not activities:
        return []

    ordered = sorted(activities, key=lambda r: (r.start_ts, r.end_ts))
    n = len(ordered)

    blocks: List[WorkBlock] = []
    cur_block: Optional[WorkBlock] = None
    cur_key: Optional[Tuple[str, str]] = None
    prev_app: str = ""

    for idx, rec in enumerate(ordered):
        rec_dur = max(0.0, float(rec.duration_sec) or (float(rec.end_ts) - float(rec.start_ts)))
        key = _block_key(rec)

        if cur_block is None:
            cur_block = _new_block(rec)
            cur_key = key
            prev_app = rec.app_name
            continue

        gap = float(rec.start_ts) - cur_block.end_ts
        same_context = key == cur_key
        # If switching to a same-project activity with a different category or vice versa,
        # also treat as same context if both share the same non-empty project_name.
        if not same_context and cur_block.project_name and rec.project_name == cur_block.project_name:
            same_context = True

        # Check if this is a brief (< 45s) glance surrounded by the current context
        is_absorbed_glance = False
        if not same_context and gap <= max_gap_sec and rec_dur < brief_glance_sec and idx + 1 < n:
            nxt = ordered[idx + 1]
            nxt_gap = float(nxt.start_ts) - float(rec.end_ts)
            nxt_same = (_block_key(nxt) == cur_key) or (
                cur_block.project_name and nxt.project_name == cur_block.project_name
            )
            if nxt_gap <= max_gap_sec and nxt_same:
                is_absorbed_glance = True

        if gap <= max_gap_sec and (same_context or is_absorbed_glance):
            cur_block.end_ts = max(cur_block.end_ts, float(rec.end_ts))
            cur_block.duration_sec += rec_dur
            if rec.app_name != prev_app:
                cur_block.switches += 1
            _add_unique(cur_block.apps, rec.app_name)
            _add_unique(cur_block.files, rec.file_name)
            if not cur_block.project_name and rec.project_name:
                cur_block.project_name = rec.project_name
                cur_block.label = _block_label(rec)
            prev_app = rec.app_name
        else:
            blocks.append(cur_block)
            cur_block = _new_block(rec)
            cur_key = key
            prev_app = rec.app_name

    if cur_block is not None:
        blocks.append(cur_block)

    filtered: List[WorkBlock] = []
    for blk in blocks:
        if blk.duration_sec < min_block_sec and len(blocks) > 1:
            continue
        blk.is_deep_focus = blk.category in DEEP_FOCUS_CATEGORIES and blk.duration_sec >= DEEP_FOCUS_MIN_SEC
        filtered.append(blk)

    return filtered


def compute_focus_metrics(
    activities: List[ActivityRecord],
    blocks: Optional[List[WorkBlock]] = None,
) -> FocusMetrics:
    """Compute deep focus time, context switching frequency, and an overall 0-100 focus score."""
    if not activities:
        return FocusMetrics(
            total_sec=0.0,
            deep_focus_sec=0.0,
            deep_focus_blocks=0,
            longest_focus_sec=0.0,
            context_switches=0,
            switches_per_hour=0.0,
            focus_score=0,
        )

    ordered = sorted(activities, key=lambda r: (r.start_ts, r.end_ts))
    work_blocks = blocks if blocks is not None else build_work_blocks(ordered)

    total_sec = sum(max(0.0, float(r.duration_sec)) for r in ordered)
    context_switches = 0
    for i in range(1, len(ordered)):
        if ordered[i].app_name != ordered[i - 1].app_name:
            context_switches += 1

    focus_blocks = [b for b in work_blocks if b.category in DEEP_FOCUS_CATEGORIES]
    longest_focus_sec = max((b.duration_sec for b in focus_blocks), default=0.0)
    deep_blocks = [b for b in focus_blocks if b.duration_sec >= DEEP_FOCUS_MIN_SEC]
    deep_focus_sec = sum(b.duration_sec for b in deep_blocks)

    hours = total_sec / 3600.0
    switches_per_hour = (context_switches / hours) if hours >= (1.0 / 60.0) else float(context_switches)

    if total_sec < 60.0:
        score = 0
    else:
        deep_ratio = min(1.0, deep_focus_sec / total_sec)
        # Reward sustained deep focus blocks + penalize excessive app switching (>15/hr)
        switch_penalty = min(40.0, max(0.0, switches_per_hour - 8.0) * 1.2)
        base_score = 45.0 + deep_ratio * 55.0 - switch_penalty
        score = int(round(max(0.0, min(100.0, base_score))))

    return FocusMetrics(
        total_sec=total_sec,
        deep_focus_sec=deep_focus_sec,
        deep_focus_blocks=len(deep_blocks),
        longest_focus_sec=longest_focus_sec,
        context_switches=context_switches,
        switches_per_hour=round(switches_per_hour, 1),
        focus_score=score,
    )
