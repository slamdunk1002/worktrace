"""Automatic periodic report check (daily / weekly / monthly)."""

from __future__ import annotations

import datetime as dt
from typing import List, Tuple

from .config import AppConfig
from .storage import Storage
from .summarizer import (
    PeriodSpec,
    collect_period_data,
    generate_summary,
    make_daily_period,
    make_monthly_period,
    make_weekly_period,
)


def _has_period_data(storage: Storage, period: PeriodSpec) -> bool:
    data = collect_period_data(storage, period)
    return data["total_sec"] >= 60 or bool(data["commits"]) or bool(data["notes"])


def auto_generate_missing_reports(
    storage: Storage,
    config: AppConfig,
    today: dt.date | None = None,
) -> List[Tuple[str, str]]:
    """
    Check yesterday's daily report, last week's weekly report, and last month's monthly report.
    If data exists and the report has not been created yet, generate and store it.
    Returns list of (period_type, period_key) newly generated.
    """
    if not config.auto_generate_reports:
        return []

    ref = today or dt.date.today()
    candidates: List[PeriodSpec] = []

    # 1. Yesterday's daily report
    yesterday = ref - dt.timedelta(days=1)
    candidates.append(make_daily_period(yesterday))

    # 2. Previous week's weekly report
    last_week_anchor = ref - dt.timedelta(days=7)
    candidates.append(make_weekly_period(last_week_anchor))

    # 3. Previous month's monthly report
    first_this_month = ref.replace(day=1)
    last_day_prev_month = first_this_month - dt.timedelta(days=1)
    candidates.append(make_monthly_period(last_day_prev_month.year, last_day_prev_month.month))

    generated: List[Tuple[str, str]] = []
    for period in candidates:
        if storage.get_report(period.period_type, period.period_key) is not None:
            continue
        if not _has_period_data(storage, period):
            continue
        try:
            md, gen = generate_summary(storage, config, period, use_llm=config.llm_enabled)
        except Exception:
            # Fallback to local report so scheduled summaries never silently fail
            md, gen = generate_summary(storage, config, period, use_llm=False)

        storage.save_report(
            period_type=period.period_type,
            period_key=period.period_key,
            title=period.title,
            start_ts=period.start_ts,
            end_ts=period.end_ts,
            generator=gen,
            content_md=md,
        )
        generated.append((period.period_type, period.period_key))

    return generated
