"""Work summary aggregation, local Markdown generator, and LLM API client."""

from __future__ import annotations

import calendar
import datetime as dt
import json
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .analytics import FocusMetrics, WorkBlock, build_work_blocks, compute_focus_metrics
from .config import AppConfig
from .privacy import redact_secrets
from .storage import (
    CodeSnapshotRecord,
    GitCommitRecord,
    NoteRecord,
    ScreenInsightRecord,
    ShellCommandRecord,
    Storage,
)


@dataclass
class PeriodSpec:
    period_type: str  # "daily" | "weekly" | "monthly"
    period_key: str   # "2026-11-26" | "2026-W48" | "2026-11"
    title: str
    start_dt: dt.datetime
    end_dt: dt.datetime

    @property
    def start_ts(self) -> float:
        return self.start_dt.timestamp()

    @property
    def end_ts(self) -> float:
        return self.end_dt.timestamp()


def make_daily_period(date_obj: dt.date) -> PeriodSpec:
    start_dt = dt.datetime.combine(date_obj, dt.time.min)
    end_dt = dt.datetime.combine(date_obj, dt.time.max)
    weekday_cn = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][date_obj.weekday()]
    key = date_obj.strftime("%Y-%m-%d")
    return PeriodSpec(
        period_type="daily",
        period_key=key,
        title=f"工作日报 · {key} ({weekday_cn})",
        start_dt=start_dt,
        end_dt=end_dt,
    )


def make_weekly_period(anchor_date: dt.date) -> PeriodSpec:
    monday = anchor_date - dt.timedelta(days=anchor_date.weekday())
    sunday = monday + dt.timedelta(days=6)
    iso_year, iso_week, _ = monday.isocalendar()
    key = f"{iso_year}-W{iso_week:02d}"
    return PeriodSpec(
        period_type="weekly",
        period_key=key,
        title=f"工作周报 · {key} ({monday.strftime('%m/%d')} - {sunday.strftime('%m/%d')})",
        start_dt=dt.datetime.combine(monday, dt.time.min),
        end_dt=dt.datetime.combine(sunday, dt.time.max),
    )


def make_monthly_period(year: int, month: int) -> PeriodSpec:
    last_day = calendar.monthrange(year, month)[1]
    start_d = dt.date(year, month, 1)
    end_d = dt.date(year, month, last_day)
    key = f"{year}-{month:02d}"
    return PeriodSpec(
        period_type="monthly",
        period_key=key,
        title=f"工作月报 · {year}年{month:02d}月",
        start_dt=dt.datetime.combine(start_d, dt.time.min),
        end_dt=dt.datetime.combine(end_d, dt.time.max),
    )


def format_duration(seconds: float) -> str:
    sec = int(max(0, round(seconds)))
    hours = sec // 3600
    minutes = (sec % 3600) // 60
    rem = sec % 60
    if hours > 0:
        return f"{hours}小时{minutes:02d}分"
    if minutes > 0:
        return f"{minutes}分钟"
    return f"{rem}秒"


def collect_period_data(storage: Storage, period: PeriodSpec) -> Dict[str, Any]:
    """Gather structured metrics, project/file contexts, git diffs, uncommitted snapshots, commands, vision insights, and notes."""
    s_ts, e_ts = period.start_ts, period.end_ts
    total_sec = storage.get_total_active_seconds(s_ts, e_ts)
    first_ts, last_ts = storage.get_time_span(s_ts, e_ts)
    categories = storage.get_category_breakdown(s_ts, e_ts)
    apps = storage.get_app_breakdown(s_ts, e_ts, limit=15)
    project_files = storage.get_project_file_breakdown(s_ts, e_ts, limit=30)
    windows = storage.get_window_breakdown(s_ts, e_ts, limit=30)
    notes = storage.get_notes(s_ts, e_ts)
    commits = storage.get_git_commits(s_ts, e_ts)
    code_snapshots = storage.get_code_snapshots(s_ts, e_ts, limit=40)
    shell_commands = storage.get_shell_commands(s_ts, e_ts, limit=120)
    screen_insights = storage.get_screen_insights(s_ts, e_ts, limit=80)
    activities = storage.get_activities(s_ts, e_ts, limit=None)
    work_blocks = build_work_blocks(activities)
    focus_metrics = compute_focus_metrics(activities, blocks=work_blocks)

    daily_map = storage.get_daily_active_seconds(s_ts, e_ts)
    daily_stats: List[Dict[str, Any]] = []
    cur = period.start_dt.date()
    end_d = period.end_dt.date()
    active_days = 0
    while cur <= end_d:
        date_str = cur.strftime("%Y-%m-%d")
        d_sec = float(daily_map.get(date_str, 0.0))
        if d_sec >= 60:
            active_days += 1
        daily_stats.append(
            {
                "date": date_str,
                "weekday": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][cur.weekday()],
                "total_sec": d_sec,
            }
        )
        cur += dt.timedelta(days=1)

    return {
        "period": period,
        "total_sec": total_sec,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "active_days": active_days,
        "categories": categories,
        "apps": apps,
        "project_files": project_files,
        "windows": windows,
        "notes": notes,
        "commits": commits,
        "code_snapshots": code_snapshots,
        "shell_commands": shell_commands,
        "screen_insights": screen_insights,
        "daily_stats": daily_stats,
        "work_blocks": work_blocks,
        "focus_metrics": focus_metrics,
    }


def _group_commits_by_repo(commits: List[GitCommitRecord]) -> Dict[str, List[GitCommitRecord]]:
    grouped: Dict[str, List[GitCommitRecord]] = defaultdict(list)
    for c in commits:
        grouped[c.repo_name].append(c)
    return dict(grouped)


def _latest_snapshots_by_repo(snapshots: List[CodeSnapshotRecord]) -> Dict[str, CodeSnapshotRecord]:
    latest: Dict[str, CodeSnapshotRecord] = {}
    for s in snapshots:
        if s.repo_path not in latest:
            latest[s.repo_path] = s
    return latest


def _group_project_files(project_files: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for pf in project_files:
        proj = pf["project_name"] or "未归类项目"
        grouped[proj].append(pf)
    return dict(grouped)


def generate_local_markdown(data: Dict[str, Any]) -> str:
    """Generate a rich, evidence-backed Chinese Markdown work report completely offline."""
    period: PeriodSpec = data["period"]
    total_sec: float = data["total_sec"]
    first_ts: Optional[float] = data["first_ts"]
    last_ts: Optional[float] = data["last_ts"]
    categories: List[Dict[str, Any]] = data["categories"]
    apps: List[Dict[str, Any]] = data["apps"]
    project_files: List[Dict[str, Any]] = data["project_files"]
    windows: List[Dict[str, Any]] = data["windows"]
    notes: List[NoteRecord] = data["notes"]
    commits: List[GitCommitRecord] = data["commits"]
    code_snapshots: List[CodeSnapshotRecord] = data["code_snapshots"]
    shell_commands: List[ShellCommandRecord] = data["shell_commands"]
    screen_insights: List[ScreenInsightRecord] = data["screen_insights"]
    daily_stats: List[Dict[str, Any]] = data["daily_stats"]
    active_days: int = data["active_days"]
    work_blocks: List[WorkBlock] = data.get("work_blocks") or []
    focus_metrics: Optional[FocusMetrics] = data.get("focus_metrics")

    lines: List[str] = [f"# {period.title}", ""]

    has_any = any([total_sec > 0, notes, commits, code_snapshots, shell_commands, screen_insights])
    lines.append("## 一、工作投入概览")
    if not has_any:
        lines.append("> 该时间段暂无记录到的工作活动、代码改动、终端命令或笔记。")
        return "\n".join(lines)

    lines.append(f"- **有效活跃时长**：{format_duration(total_sec)}")
    if focus_metrics and focus_metrics.total_sec >= 60:
        lines.append(
            f"- **深度专注时长**：{format_duration(focus_metrics.deep_focus_sec)}"
            f"（{focus_metrics.deep_focus_blocks} 个专注块，最长 {format_duration(focus_metrics.longest_focus_sec)}，"
            f"专注评分 {focus_metrics.focus_score}/100，切窗 {focus_metrics.switches_per_hour}/小时）"
        )
    if period.period_type == "daily" and first_ts and last_ts:
        f_str = dt.datetime.fromtimestamp(first_ts).strftime("%H:%M")
        l_str = dt.datetime.fromtimestamp(last_ts).strftime("%H:%M")
        lines.append(f"- **活跃时间跨度**：{f_str} ~ {l_str}")
    elif period.period_type in ("weekly", "monthly"):
        avg_sec = total_sec / active_days if active_days > 0 else 0
        lines.append(f"- **有效工作天数**：{active_days} 天（日均 {format_duration(avg_sec)}）")

    if commits:
        total_ins = sum(c.insertions for c in commits)
        total_del = sum(c.deletions for c in commits)
        repos_cnt = len({c.repo_name for c in commits})
        lines.append(f"- **Git 已提交代码**：{len(commits)} 次提交（涉及 {repos_cnt} 个仓库，+{total_ins} / -{total_del} 行）")
    latest_snaps = _latest_snapshots_by_repo(code_snapshots)
    if latest_snaps:
        lines.append(f"- **未提交代码改动**：涉及 {len(latest_snaps)} 个仓库的在研代码修改")
    if shell_commands:
        lines.append(f"- **关键终端命令**：{len(shell_commands)} 条构建/运行/调试命令")
    if screen_insights:
        lines.append(f"- **屏幕视觉工作洞察**：{len(screen_insights)} 条")
    if notes:
        lines.append(f"- **手动工作笔记**：{len(notes)} 条")
    lines.append("")

    # 2. Manual Notes
    if notes:
        lines.append("## 二、重点事项与手动记录")
        for n in reversed(notes):
            t_str = dt.datetime.fromtimestamp(n.created_ts).strftime(
                "%H:%M" if period.period_type == "daily" else "%m-%d %H:%M"
            )
            lines.append(f"- [{n.tag}] ({t_str}) {n.content}")
        lines.append("")

    # 3. Screen Vision Insights (if enabled)
    if screen_insights:
        lines.append("## 屏幕视觉工作流记录")
        for ins in reversed(screen_insights[:25]):
            t_str = dt.datetime.fromtimestamp(ins.captured_ts).strftime(
                "%H:%M" if period.period_type == "daily" else "%m-%d %H:%M"
            )
            proj_tag = f"/{ins.project_name}" if ins.project_name else ""
            lines.append(f"- ({t_str}) **[{ins.app_name}{proj_tag}]** {ins.summary}")
        lines.append("")

    # 4. Concrete Code Changes (Commits + Uncommitted Working Tree)
    if commits or latest_snaps:
        lines.append("## 三、具体代码开发与修改内容")
        if commits:
            grouped = _group_commits_by_repo(commits)
            for repo_name, repo_commits in grouped.items():
                lines.append(f"### 仓库 `{repo_name}` · 已提交（{len(repo_commits)} 次）")
                for c in repo_commits[:18]:
                    t_str = dt.datetime.fromtimestamp(c.committed_ts).strftime(
                        "%H:%M" if period.period_type == "daily" else "%m-%d %H:%M"
                    )
                    stat = f" (+{c.insertions}/-{c.deletions})" if (c.insertions or c.deletions) else ""
                    files_note = f" | 改动文件: `{c.changed_files}`" if c.changed_files else ""
                    lines.append(f"- `{c.commit_hash[:7]}` ({t_str}) **{c.message}**{stat}{files_note}")
                lines.append("")

        if latest_snaps:
            lines.append("### 工作区进行中 / 未提交改动")
            for snap in latest_snaps.values():
                t_str = dt.datetime.fromtimestamp(snap.captured_ts).strftime("%m-%d %H:%M")
                lines.append(
                    f"- 仓库 **`{snap.repo_name}`** (`{snap.branch}`, 采样于 {t_str}, +{snap.insertions}/-{snap.deletions})："
                    f"修改文件 `{snap.changed_files}`"
                )
            lines.append("")

    # 5. Projects & Files Worked On in IDE/Editor
    if project_files:
        lines.append("## 四、主要参与项目与编辑文件")
        grouped_pf = _group_project_files(project_files)
        for proj, items in list(grouped_pf.items())[:10]:
            proj_sec = sum(x["total_sec"] for x in items)
            files_str = "、".join(
                f"`{x['file_name']}`({format_duration(x['total_sec'])})"
                for x in items
                if x["file_name"]
            )[:240]
            if files_str:
                lines.append(f"- **项目 `{proj}`**（合计 {format_duration(proj_sec)}）：涉及文件 {files_str}")
            else:
                lines.append(f"- **项目 `{proj}`**（合计 {format_duration(proj_sec)}）")
        lines.append("")

    # 6. Terminal commands (deduplicated)
    if shell_commands:
        lines.append("## 五、关键终端编译 / 调试 / 运行记录")
        seen_cmds: List[str] = []
        for sc in shell_commands:
            if sc.command not in seen_cmds:
                seen_cmds.append(sc.command)
                cwd_part = f" (目录: `{sc.cwd}`)" if sc.cwd else ""
                lines.append(f"- [{sc.category}] `{sc.command}`{cwd_part}")
            if len(seen_cmds) >= 15:
                break
        lines.append("")

    # 7. Category & App Breakdown
    if categories:
        lines.append("## 六、工作类别与软件耗时分布")
        lines.append("| 类别 | 耗时 | 占比 |")
        lines.append("| :--- | :---: | :---: |")
        for cat in categories:
            pct = (cat["total_sec"] / total_sec * 100) if total_sec > 0 else 0
            lines.append(f"| {cat['category']} | {format_duration(cat['total_sec'])} | {pct:.1f}% |")
        lines.append("")

    if apps:
        top_apps = "、".join(f"{a['app_name']}({format_duration(a['total_sec'])})" for a in apps[:6])
        lines.append(f"**常用软件**：{top_apps}")
        lines.append("")

    if work_blocks:
        top_blocks = sorted(work_blocks, key=lambda b: b.duration_sec, reverse=True)[:10]
        lines.append("### 核心工作时段（语义合并）")
        for blk in sorted(top_blocks, key=lambda b: b.start_ts):
            fmt = "%H:%M" if period.period_type == "daily" else "%m-%d %H:%M"
            s_str = dt.datetime.fromtimestamp(blk.start_ts).strftime(fmt)
            e_str = dt.datetime.fromtimestamp(blk.end_ts).strftime("%H:%M")
            badge = " [深度专注]" if blk.is_deep_focus else ""
            lines.append(f"- {s_str}~{e_str} **{blk.label}**（{format_duration(blk.duration_sec)}）{badge}")
        lines.append("")

    if period.period_type in ("weekly", "monthly") and any(d["total_sec"] > 0 for d in daily_stats):
        lines.append("## 七、每日活跃趋势")
        lines.append("| 日期 | 星期 | 活跃时长 |")
        lines.append("| :--- | :---: | :---: |")
        for d in daily_stats:
            if d["total_sec"] >= 60 or period.period_type == "weekly":
                lines.append(f"| {d['date']} | {d['weekday']} | {format_duration(d['total_sec'])} |")
        lines.append("")

    next_label = {"daily": "明日计划", "weekly": "下周计划", "monthly": "下月规划"}[period.period_type]
    lines.append(f"## {next_label}（可补充）")
    lines.append("- [ ] ")
    lines.append("")
    return "\n".join(lines)


def _truncate_section(lines: List[str], budget: int) -> str:
    """Join lines within a per-section character budget without truncating unrelated sections."""
    if not lines:
        return ""
    out: List[str] = []
    used = 0
    truncated = False
    for line in lines:
        add_len = len(line) + (1 if out else 0)
        if used + add_len > budget:
            truncated = True
            break
        out.append(line)
        used += add_len
    if not out:
        return lines[0][: max(0, budget - 20)] + "\n...(该部分内容过长已截断)"
    if truncated:
        out.append("...(该部分其余条目已省略以控制上下文长度)")
    return "\n".join(out)


def _build_llm_prompt(data: Dict[str, Any], custom_prompt: str = "") -> Tuple[str, str]:
    period: PeriodSpec = data["period"]
    period_cn = {"daily": "日报", "weekly": "周报", "monthly": "月报"}[period.period_type]

    system_msg = (
        "你是一位资深研发与工程管理视角的中文工作总结助手。你会基于电脑采集到的真实多维证据——"
        "包括【Git 代码提交及 Diff 代码片段】【未提交的工作区代码 Diff】【IDE 编辑的项目与文件】"
        "【终端构建/调试/运行命令】【屏幕视觉工作流洞察】【用户手动笔记】以及【软件耗时】——"
        f"生成一份高质量、具体落地、可直接用于向上汇报或个人复盘的工作{period_cn}（Markdown 格式）。\n"
        "核心要求：\n"
        "1. **回答“干了什么事”而不是“用了什么软件”**：从代码 Diff、文件名、函数名、提交说明、终端命令和视觉洞察中，"
        "归纳出具体【完成了什么功能】【修改/重构了哪些模块】【排查并解决了什么问题】【运行了什么实验/测试】。\n"
        "2. 按项目/主题归类合并同类工作，不要机械罗列原始窗口标题或逐条照抄命令。\n"
        "3. 严格忠实于所给证据，不编造数据中没有出现的功能或结论。\n"
        "4. 推荐结构：\n"
        "   - 核心完成事项与产出（按项目分点，说清功能/问题/改动点）\n"
        "   - 进行中与未提交工作进展\n"
        "   - 时间投入与效率分析（简明概括）\n"
        "   - 下一步计划建议"
    )
    if custom_prompt.strip():
        system_msg += f"\n用户附加要求：{custom_prompt.strip()}"

    sections: List[str] = []

    header_lines = [
        f"报告标题：{period.title}",
        f"总活跃时长：{format_duration(data['total_sec'])}（活跃天数：{data['active_days']} 天）",
    ]
    focus_metrics: Optional[FocusMetrics] = data.get("focus_metrics")
    if focus_metrics and focus_metrics.total_sec >= 60:
        header_lines.append(
            f"专注指标：深度专注 {format_duration(focus_metrics.deep_focus_sec)}（{focus_metrics.deep_focus_blocks} 个专注时段），"
            f"专注评分 {focus_metrics.focus_score}/100，平均每小时切换应用 {focus_metrics.switches_per_hour} 次"
        )
    if data["categories"]:
        cats = ", ".join(f"{c['category']} {format_duration(c['total_sec'])}" for c in data["categories"])
        header_lines.append(f"分类时长：{cats}")
    sections.append(_truncate_section(header_lines, 600))

    # 1. Manual notes (highest authority)
    if data["notes"]:
        note_lines = ["【用户手动工作笔记】"]
        for n in reversed(data["notes"]):
            t_str = dt.datetime.fromtimestamp(n.created_ts).strftime("%m-%d %H:%M")
            note_lines.append(f"- [{n.tag}] ({t_str}) {n.content}")
        sections.append(_truncate_section(note_lines, 1500))

    # 2. Vision insights (semantic ground truth of screen content)
    if data["screen_insights"]:
        vis_lines = ["【屏幕视觉理解记录（AI看屏提取的具体活动）】"]
        for ins in reversed(data["screen_insights"][:30]):
            t_str = dt.datetime.fromtimestamp(ins.captured_ts).strftime("%m-%d %H:%M")
            proj = f"/{ins.project_name}" if ins.project_name else ""
            vis_lines.append(f"- ({t_str}) [{ins.app_name}{proj}] {ins.summary}")
        sections.append(_truncate_section(vis_lines, 1800))

    # 3. Git commits with concrete files & diff hunks
    if data["commits"]:
        commit_lines = ["【Git 代码提交及改动详情】"]
        for c in data["commits"][:25]:
            t_str = dt.datetime.fromtimestamp(c.committed_ts).strftime("%m-%d %H:%M")
            commit_lines.append(
                f"- 仓库 {c.repo_name} ({t_str}) 提交「{c.message}」 (+{c.insertions}/-{c.deletions})"
            )
            if c.changed_files:
                commit_lines.append(f"  涉及文件: {c.changed_files}")
            if c.diff_summary:
                snippet = c.diff_summary[:650].replace("\n", "\n  ")
                commit_lines.append(f"  代码改动摘要:\n  {snippet}")
        sections.append(_truncate_section(commit_lines, 3200))

    # 4. Uncommitted working-tree snapshots
    latest_snaps = _latest_snapshots_by_repo(data["code_snapshots"])
    if latest_snaps:
        snap_lines = ["【未提交的工作区代码改动快照（正在编写/修改的代码）】"]
        for snap in latest_snaps.values():
            snap_lines.append(
                f"- 仓库 {snap.repo_name} (分支 {snap.branch}, +{snap.insertions}/-{snap.deletions}) 文件: {snap.changed_files}"
            )
            if snap.diff_summary:
                snippet = snap.diff_summary[:900].replace("\n", "\n  ")
                snap_lines.append(f"  未提交 Diff 摘要:\n  {snippet}")
        sections.append(_truncate_section(snap_lines, 2000))

    # 5. IDE / Editor Projects & Files
    if data["project_files"]:
        pf_lines = ["【IDE/编辑器中打开和编辑的项目与文件】"]
        for pf in data["project_files"][:25]:
            pf_lines.append(
                f"- 项目={pf['project_name'] or '未知'} | 文件={pf['file_name'] or '无'} | 软件={pf['app_name']} | 耗时={format_duration(pf['total_sec'])}"
            )
        sections.append(_truncate_section(pf_lines, 1200))

    # 6. Terminal commands
    if data["shell_commands"]:
        cmd_lines = ["【终端执行的构建/测试/运行命令】"]
        seen: set[str] = set()
        count = 0
        for sc in data["shell_commands"]:
            if sc.command in seen:
                continue
            seen.add(sc.command)
            cwd_note = f" (in {sc.cwd})" if sc.cwd else ""
            cmd_lines.append(f"- [{sc.category}] {sc.command}{cwd_note}")
            count += 1
            if count >= 25:
                break
        sections.append(_truncate_section(cmd_lines, 1000))

    # 7. Browser / other top windows (for research / docs / communication context)
    non_ide_windows = [w for w in data["windows"] if not w.get("file_name")][:15]
    if non_ide_windows:
        win_lines = ["【浏览器调研 / 文档 / 其他高频窗口】"]
        for w in non_ide_windows:
            win_lines.append(f"- [{w['app_name']}] {w['window_title']} ({format_duration(w['total_sec'])})")
        sections.append(_truncate_section(win_lines, 700))

    user_msg = redact_secrets("\n\n".join(s for s in sections if s))
    return system_msg, user_msg


def normalize_chat_url(base_url: str) -> str:
    """Normalize user-entered OpenAI-compatible base URL into a /chat/completions endpoint."""
    url = base_url.strip().rstrip("/")
    if not url:
        raise ValueError("未配置大模型 API Base URL")
    if not (url.startswith("http://") or url.startswith("https://")):
        url = "https://" + url
    if url.endswith("/chat/completions"):
        return url
    # If user entered bare domain like https://api.deepseek.com, append /v1/chat/completions
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if not parsed.path or parsed.path == "/":
        return url + "/v1/chat/completions"
    return url + "/chat/completions"


def build_url_opener(proxy: str = "") -> urllib.request.OpenerDirector:
    """Build urllib opener with optional explicit HTTP/HTTPS proxy."""
    proxy = proxy.strip()
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener()


def extract_chat_content(parsed: Dict[str, Any], raw: str, label: str = "API") -> str:
    """Safely extract text content from an OpenAI-compatible chat completion JSON response."""
    choices = parsed.get("choices") or []
    if not choices:
        raise RuntimeError(f"{label} 返回内容异常: {raw[:240]}")
    message = choices[0].get("message") or {}
    raw_content = message.get("content")
    if isinstance(raw_content, list):
        parts: List[str] = []
        for item in raw_content:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        content = "\n".join(parts).strip()
    elif isinstance(raw_content, str):
        content = raw_content.strip()
    elif raw_content is None:
        content = ""
    else:
        content = str(raw_content).strip()
    if not content:
        raise RuntimeError(f"{label} 返回了空内容")
    return content


def call_llm_chat(
    base_url: str,
    api_key: str,
    model: str,
    system_msg: str,
    user_msg: str,
    temperature: float = 0.3,
    timeout: int = 75,
    proxy: str = "",
) -> str:
    """Call an OpenAI-compatible /chat/completions endpoint using stdlib urllib."""
    url = normalize_chat_url(base_url)
    clean_model = model.strip()
    if not clean_model:
        raise ValueError("未配置模型名称")

    payload = {
        "model": clean_model,
        "messages": [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ],
        "temperature": float(temperature),
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "WorkTrace/1.1",
    }
    clean_key = api_key.strip()
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = build_url_opener(proxy)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:320]
        except Exception:
            pass
        raise RuntimeError(f"API 请求失败 (HTTP {e.code} @ {url}): {err_body or e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接 API 服务 ({url}): {e.reason}") from e
    except TimeoutError as e:
        raise RuntimeError(f"连接 API 超时 ({timeout}秒 @ {url})，请检查网络或配置代理") from e

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"API 返回了非 JSON 内容 ({url}): {raw[:200]}") from e

    return extract_chat_content(parsed, raw, label="API")


def generate_summary(
    storage: Storage,
    config: AppConfig,
    period: PeriodSpec,
    use_llm: Optional[bool] = None,
) -> Tuple[str, str]:
    """
    Generate summary Markdown for the given period.
    Returns (markdown_text, generator_used: 'llm' | 'local').
    """
    data = collect_period_data(storage, period)
    want_llm = config.llm_enabled if use_llm is None else use_llm

    if want_llm and config.llm_base_url.strip() and config.llm_model.strip():
        has_any_data = any(
            [
                data["total_sec"] > 0,
                data["commits"],
                data["code_snapshots"],
                data["shell_commands"],
                data["screen_insights"],
                data["notes"],
            ]
        )
        if not has_any_data:
            return generate_local_markdown(data), "local"
        sys_msg, usr_msg = _build_llm_prompt(data, config.llm_custom_prompt)
        md = call_llm_chat(
            base_url=config.llm_base_url,
            api_key=config.llm_api_key,
            model=config.llm_model,
            system_msg=sys_msg,
            user_msg=usr_msg,
            temperature=config.llm_temperature,
            proxy=config.llm_proxy,
        )
        return md, "llm"

    return generate_local_markdown(data), "local"


def test_llm_connection(base_url: str, api_key: str, model: str, proxy: str = "") -> str:
    """Send a minimal probe request to verify LLM API connectivity."""
    return call_llm_chat(
        base_url=base_url,
        api_key=api_key,
        model=model,
        system_msg="你是一个测试助手。",
        user_msg="请简短回复：连接成功",
        temperature=0.0,
        timeout=25,
        proxy=proxy,
    )
