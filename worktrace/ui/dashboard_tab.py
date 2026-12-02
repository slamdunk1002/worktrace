"""Dashboard tab: live status with project/file context, daily metrics, bar chart, quick note, and timeline."""

from __future__ import annotations

import datetime as dt
from typing import List, Tuple

from PyQt5.QtCore import QDate, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QPainter, QPainterPath
from PyQt5.QtWidgets import (
    QComboBox,
    QDateEdit,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..analytics import build_work_blocks, compute_focus_metrics
from ..collector import WindowSnapshot, is_wayland_session
from ..storage import Storage
from ..summarizer import format_duration, make_daily_period


BAR_PALETTE = [
    "#4F46E5",
    "#2563EB",
    "#0891B2",
    "#059669",
    "#D97706",
    "#DC2626",
    "#7C3AED",
    "#64748B",
]


class HorizontalBarChart(QWidget):
    """Lightweight custom-painted horizontal bar chart for app/category/project durations."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: List[Tuple[str, float, str]] = []
        self.setMinimumHeight(175)

    def set_data(self, items: List[Tuple[str, float, str]]) -> None:
        self._items = items[:8]
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect()

        if not self._items:
            p.setPen(QColor("#94A3B8"))
            p.drawText(rect, Qt.AlignCenter, "暂无活跃记录，保持软件运行即可自动统计")
            p.end()
            return

        max_val = max(v for _, v, _ in self._items) or 1.0
        n = len(self._items)
        pad_top = 8
        pad_bottom = 8
        avail_h = max(1, rect.height() - pad_top - pad_bottom)
        row_h = min(32, avail_h / max(n, 1))

        label_w = 145
        value_w = 110
        bar_x = label_w + 10
        bar_max_w = max(40, rect.width() - bar_x - value_w - 12)

        font = QFont(self.font())
        font.setPointSize(9)
        p.setFont(font)

        for idx, (label, val, right_text) in enumerate(self._items):
            y = pad_top + idx * row_h
            bar_h = min(16, row_h * 0.56)
            bar_y = y + (row_h - bar_h) / 2.0

            p.setPen(QColor("#334155"))
            elided = p.fontMetrics().elidedText(label, Qt.ElideRight, label_w)
            p.drawText(0, int(y), label_w, int(row_h), Qt.AlignVCenter | Qt.AlignRight, elided)

            track = QPainterPath()
            track.addRoundedRect(bar_x, bar_y, bar_max_w, bar_h, 5, 5)
            p.fillPath(track, QColor("#F1F5F9"))

            fill_w = max(6.0, bar_max_w * (val / max_val))
            fill = QPainterPath()
            fill.addRoundedRect(bar_x, bar_y, fill_w, bar_h, 5, 5)
            p.fillPath(fill, QColor(BAR_PALETTE[idx % len(BAR_PALETTE)]))

            p.setPen(QColor("#475569"))
            p.drawText(
                int(bar_x + bar_max_w + 8),
                int(y),
                value_w,
                int(row_h),
                Qt.AlignVCenter | Qt.AlignLeft,
                right_text,
            )

        p.end()


class DashboardTab(QWidget):
    toggle_recording_requested = pyqtSignal()
    note_added = pyqtSignal()

    def __init__(self, storage: Storage, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self._last_today = dt.date.today()
        self._current_date = self._last_today
        self._chart_mode = "project"  # "project" | "app" | "category"
        self._last_pill_state: str | None = None
        self._build_ui()
        self.refresh_data()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        # 1. Live tracking banner
        banner = QFrame()
        banner.setObjectName("BannerCard")
        b_lay = QHBoxLayout(banner)
        b_lay.setContentsMargins(14, 10, 14, 10)
        b_lay.setSpacing(12)

        self.status_pill = QLabel("● 记录中")
        self.status_pill.setObjectName("StatusPill")
        self.status_pill.setProperty("state", "recording")

        self.live_window_label = QLabel("正在等待首次采样...")
        self.live_window_label.setStyleSheet("color: #334155; font-weight: 500;")

        self.toggle_btn = QPushButton("⏸ 暂停记录")
        self.toggle_btn.clicked.connect(self.toggle_recording_requested.emit)

        b_lay.addWidget(self.status_pill)
        b_lay.addWidget(self.live_window_label, 1)
        b_lay.addWidget(self.toggle_btn)
        root.addWidget(banner)

        # 2. Date selector
        date_row = QHBoxLayout()
        title_lbl = QLabel("每日工作概览")
        title_lbl.setObjectName("SectionTitle")

        self.prev_day_btn = QPushButton("◀ 前一天")
        self.prev_day_btn.clicked.connect(lambda: self._shift_date(-1))

        self.date_edit = QDateEdit()
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDisplayFormat("yyyy-MM-dd")
        self.date_edit.setDate(QDate.currentDate())
        self.date_edit.dateChanged.connect(self._on_date_changed)

        self.next_day_btn = QPushButton("后一天 ▶")
        self.next_day_btn.clicked.connect(lambda: self._shift_date(1))

        self.today_btn = QPushButton("回到今天")
        self.today_btn.clicked.connect(self._go_today)

        self.refresh_btn = QPushButton("🔄 刷新")
        self.refresh_btn.clicked.connect(self.refresh_data)

        date_row.addWidget(title_lbl)
        date_row.addStretch(1)
        date_row.addWidget(self.prev_day_btn)
        date_row.addWidget(self.date_edit)
        date_row.addWidget(self.next_day_btn)
        date_row.addWidget(self.today_btn)
        date_row.addWidget(self.refresh_btn)
        root.addLayout(date_row)

        # 3. 5 Metric Cards
        cards_row = QHBoxLayout()
        cards_row.setSpacing(10)
        self.card_active_val = self._make_stat_card(cards_row, "有效工作时长", "0分钟")
        self.card_focus_val = self._make_stat_card(cards_row, "深度专注 / 评分", "0分钟 / -")
        self.card_code_val = self._make_stat_card(cards_row, "代码改动 (提交/未提交)", "0 / 0")
        self.card_cmd_val = self._make_stat_card(cards_row, "关键终端命令", "0 条")
        self.card_notes_val = self._make_stat_card(cards_row, "笔记 / 视觉洞察", "0 / 0")
        root.addLayout(cards_row)

        # 4. Quick work note input card
        note_card = QFrame()
        note_card.setObjectName("Card")
        n_lay = QHBoxLayout(note_card)
        n_lay.setContentsMargins(12, 8, 12, 8)
        n_lay.setSpacing(8)

        n_lbl = QLabel("✍️ 快捷记一笔:")
        n_lbl.setStyleSheet("font-weight: 600; color: #334155;")
        self.note_tag_combo = QComboBox()
        self.note_tag_combo.addItems(["已完成", "解决问题", "进行中", "会议", "日常"])
        self.note_tag_combo.setFixedWidth(105)

        self.quick_note_input = QLineEdit()
        self.quick_note_input.setPlaceholderText("随时补记重要成果或解决的 Bug（回车保存，会自动写入日报/周报）...")
        self.quick_note_input.returnPressed.connect(self._submit_quick_note)

        self.quick_note_btn = QPushButton("保存笔记")
        self.quick_note_btn.setObjectName("PrimaryButton")
        self.quick_note_btn.clicked.connect(self._submit_quick_note)

        n_lay.addWidget(n_lbl)
        n_lay.addWidget(self.note_tag_combo)
        n_lay.addWidget(self.quick_note_input, 1)
        n_lay.addWidget(self.quick_note_btn)
        root.addWidget(note_card)

        # 5. Splitter: Chart on top, Timeline table on bottom
        splitter = QSplitter(Qt.Vertical)
        splitter.setHandleWidth(8)

        chart_card = QFrame()
        chart_card.setObjectName("Card")
        c_lay = QVBoxLayout(chart_card)
        c_lay.setContentsMargins(14, 10, 14, 10)
        c_hdr = QHBoxLayout()
        c_title = QLabel("耗时分布")
        c_title.setStyleSheet("font-weight: 700; font-size: 13px;")
        self.chart_mode_combo = QComboBox()
        self.chart_mode_combo.addItems(["按应用软件", "按工作分类", "按识别项目"])
        self.chart_mode_combo.currentIndexChanged.connect(self._on_chart_mode_changed)
        self._chart_mode = "app"
        c_hdr.addWidget(c_title)
        c_hdr.addStretch(1)
        c_hdr.addWidget(self.chart_mode_combo)
        c_lay.addLayout(c_hdr)

        self.bar_chart = HorizontalBarChart()
        c_lay.addWidget(self.bar_chart, 1)
        splitter.addWidget(chart_card)

        table_card = QFrame()
        table_card.setObjectName("Card")
        t_lay = QVBoxLayout(table_card)
        t_lay.setContentsMargins(14, 10, 14, 10)
        t_hdr = QHBoxLayout()
        t_title = QLabel("活动时间线（自动合并工作块，切到原始流水可右键删除）")
        t_title.setStyleSheet("font-weight: 700; font-size: 13px;")
        self.timeline_mode_combo = QComboBox()
        self.timeline_mode_combo.addItems(["语义工作块（推荐）", "原始活动流水"])
        self.timeline_mode_combo.currentIndexChanged.connect(self._on_timeline_mode_changed)
        self._timeline_mode = "blocks"
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("搜索应用、项目、文件名或标题...")
        self.search_input.setFixedWidth(230)
        self.search_input.textChanged.connect(self._refresh_table_only)
        t_hdr.addWidget(t_title)
        t_hdr.addStretch(1)
        t_hdr.addWidget(self.timeline_mode_combo)
        t_hdr.addWidget(self.search_input)
        t_lay.addLayout(t_hdr)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["时间段", "应用", "项目 / 文件", "分类", "窗口标题", "时长"])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_table_context_menu)

        hdr = self.table.horizontalHeader()
        for col, width in ((0, 145), (1, 115), (2, 190), (3, 92), (5, 84)):
            hdr.setSectionResizeMode(col, QHeaderView.Interactive)
            self.table.setColumnWidth(col, width)
        hdr.setSectionResizeMode(4, QHeaderView.Stretch)

        t_lay.addWidget(self.table, 1)
        splitter.addWidget(table_card)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 6)

        root.addWidget(splitter, 1)

    def _make_stat_card(self, parent_layout: QHBoxLayout, label: str, initial: str) -> QLabel:
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(3)
        lbl = QLabel(label)
        lbl.setObjectName("StatLabel")
        val = QLabel(initial)
        val.setObjectName("StatValue")
        lay.addWidget(lbl)
        lay.addWidget(val)
        parent_layout.addWidget(card, 1)
        return val

    def _shift_date(self, days: int) -> None:
        new_date = self._current_date + dt.timedelta(days=days)
        self.date_edit.setDate(QDate(new_date.year, new_date.month, new_date.day))

    def _go_today(self) -> None:
        today = dt.date.today()
        self._last_today = today
        self.date_edit.setDate(QDate(today.year, today.month, today.day))

    def sync_date_if_midnight_passed(self) -> None:
        """Advance selected date automatically after midnight when tracking 'today'."""
        today = dt.date.today()
        if today != self._last_today:
            was_viewing_today = self._current_date == self._last_today
            self._last_today = today
            if was_viewing_today:
                self.date_edit.setDate(QDate(today.year, today.month, today.day))

    def _on_date_changed(self, qdate: QDate) -> None:
        self._current_date = dt.date(qdate.year(), qdate.month(), qdate.day())
        self.refresh_data()

    def _on_chart_mode_changed(self, idx: int) -> None:
        self._chart_mode = ["app", "category", "project"][idx]
        self.refresh_data()

    def _on_timeline_mode_changed(self, idx: int) -> None:
        self._timeline_mode = "blocks" if idx == 0 else "raw"
        self._refresh_table_only()

    def _submit_quick_note(self) -> None:
        text = self.quick_note_input.text().strip()
        if not text:
            return
        tag = self.note_tag_combo.currentText()
        if self._current_date == dt.date.today():
            self.storage.add_note(text, tag=tag)
        else:
            ts = dt.datetime.combine(self._current_date, dt.time(18, 0)).timestamp()
            self.storage.add_note(text, tag=tag, created_ts=ts)
        self.quick_note_input.clear()
        self.refresh_data()
        self.note_added.emit()

    def update_live_status(self, recording: bool, snapshot: WindowSnapshot | None) -> None:
        if not recording:
            new_state = "paused"
            self.status_pill.setText("● 已暂停")
            self.toggle_btn.setText("▶ 继续记录")
            self.live_window_label.setText("后台记录已暂停，点击右侧按钮可恢复")
        elif snapshot and snapshot.is_idle:
            new_state = "idle"
            self.status_pill.setText("● 空闲中")
            self.toggle_btn.setText("⏸ 暂停记录")
            self.live_window_label.setText(f"检测到暂无键鼠操作：{snapshot.window_title}")
        else:
            new_state = "recording"
            self.status_pill.setText("● 记录中")
            self.toggle_btn.setText("⏸ 暂停记录")
            if snapshot:
                ctx = ""
                if snapshot.project_name and snapshot.file_name:
                    ctx = f" · 项目 {snapshot.project_name} / {snapshot.file_name}"
                elif snapshot.project_name:
                    ctx = f" · 项目 {snapshot.project_name}"
                elif snapshot.file_name:
                    ctx = f" · 文件 {snapshot.file_name}"
                title = snapshot.window_title
                if len(title) > 65:
                    title = title[:62] + "..."
                if not snapshot.app_class and is_wayland_session():
                    self.live_window_label.setText(
                        "当前为 Wayland 会话：可在「偏好设置」一键开启 GNOME Wayland 扩展以采集前台窗口"
                    )
                else:
                    self.live_window_label.setText(f"当前：[{snapshot.app_name}{ctx}]  {title}")
            else:
                self.live_window_label.setText("后台正在监测活动窗口...")

        if new_state != self._last_pill_state:
            self._last_pill_state = new_state
            self.status_pill.setProperty("state", new_state)
            self.status_pill.style().unpolish(self.status_pill)
            self.status_pill.style().polish(self.status_pill)

    def refresh_data(self) -> None:
        period = make_daily_period(self._current_date)
        s_ts, e_ts = period.start_ts, period.end_ts

        total_sec = self.storage.get_total_active_seconds(s_ts, e_ts)
        commits = self.storage.get_git_commits(s_ts, e_ts)
        snaps = self.storage.get_code_snapshots(s_ts, e_ts)
        cmds = self.storage.get_shell_commands(s_ts, e_ts)
        notes = self.storage.get_notes(s_ts, e_ts)
        insights = self.storage.get_screen_insights(s_ts, e_ts)
        all_acts = self.storage.get_activities(s_ts, e_ts, limit=None)
        blocks = build_work_blocks(all_acts)
        focus = compute_focus_metrics(all_acts, blocks=blocks)

        self.card_active_val.setText(format_duration(total_sec))
        if focus.total_sec >= 60:
            self.card_focus_val.setText(f"{format_duration(focus.deep_focus_sec)} / {focus.focus_score}分")
            self.card_focus_val.setToolTip(
                f"深度专注块：{focus.deep_focus_blocks} 个（≥20分钟）\n"
                f"最长专注：{format_duration(focus.longest_focus_sec)}\n"
                f"应用切换：{focus.context_switches} 次（{focus.switches_per_hour}/小时）"
            )
        else:
            self.card_focus_val.setText("0分钟 / -")
            self.card_focus_val.setToolTip("累计活跃满 1 分钟后自动计算专注度评分")
        uncommitted_repos = len({s.repo_path for s in snaps})
        self.card_code_val.setText(f"{len(commits)} 提交 / {uncommitted_repos} 仓库在研")
        self.card_cmd_val.setText(f"{len(cmds)} 条")
        self.card_notes_val.setText(f"{len(notes)} 笔记 / {len(insights)} 洞察")

        chart_items: List[Tuple[str, float, str]] = []
        if self._chart_mode == "app":
            rows = self.storage.get_app_breakdown(s_ts, e_ts, limit=8)
            for r in rows:
                pct = (r["total_sec"] / total_sec * 100) if total_sec > 0 else 0
                chart_items.append(
                    (r["app_name"], r["total_sec"], f"{format_duration(r['total_sec'])} ({pct:.0f}%)")
                )
        elif self._chart_mode == "category":
            rows = self.storage.get_category_breakdown(s_ts, e_ts)
            for r in rows:
                pct = (r["total_sec"] / total_sec * 100) if total_sec > 0 else 0
                chart_items.append(
                    (r["category"], r["total_sec"], f"{format_duration(r['total_sec'])} ({pct:.0f}%)")
                )
        else:
            pf_rows = self.storage.get_project_file_breakdown(s_ts, e_ts, limit=50)
            proj_totals: dict[str, float] = {}
            for r in pf_rows:
                pname = r["project_name"] or r["file_name"] or "未归类"
                proj_totals[pname] = proj_totals.get(pname, 0.0) + float(r["total_sec"])
            for pname, sec in sorted(proj_totals.items(), key=lambda kv: kv[1], reverse=True)[:8]:
                pct = (sec / total_sec * 100) if total_sec > 0 else 0
                chart_items.append((pname, sec, f"{format_duration(sec)} ({pct:.0f}%)"))

        self.bar_chart.set_data(chart_items)
        self._refresh_table_only()

    def _refresh_table_only(self) -> None:
        period = make_daily_period(self._current_date)
        search_q = self.search_input.text().strip()
        self.table.setUpdatesEnabled(False)
        try:
            if self._timeline_mode == "blocks":
                self.table.setHorizontalHeaderLabels(["时间段", "工作主题", "涉及应用", "分类", "核心文件 / 详情", "时长"])
                acts = self.storage.get_activities(period.start_ts, period.end_ts, limit=None)
                blocks = build_work_blocks(acts)
                blocks.reverse()  # newest first
                if search_q:
                    q_low = search_q.lower()
                    blocks = [
                        b for b in blocks
                        if q_low in b.label.lower()
                        or q_low in b.category.lower()
                        or any(q_low in a.lower() for a in b.apps)
                        or any(q_low in f.lower() for f in b.files)
                    ]
                self.table.setRowCount(len(blocks))
                for i, blk in enumerate(blocks[:200]):
                    s_str = dt.datetime.fromtimestamp(blk.start_ts).strftime("%H:%M:%S")
                    e_str = dt.datetime.fromtimestamp(blk.end_ts).strftime("%H:%M:%S")
                    item0 = QTableWidgetItem(f"{s_str} - {e_str}")
                    item0.setData(Qt.UserRole, None)
                    self.table.setItem(i, 0, item0)
                    prefix = "🔥 " if blk.is_deep_focus else ""
                    self.table.setItem(i, 1, QTableWidgetItem(f"{prefix}{blk.label}"))
                    self.table.setItem(i, 2, QTableWidgetItem(", ".join(blk.apps[:3]) or "-"))
                    self.table.setItem(i, 3, QTableWidgetItem(blk.category))
                    detail = ", ".join(blk.files[:4]) if blk.files else f"切换 {blk.switches} 次"
                    self.table.setItem(i, 4, QTableWidgetItem(detail))
                    self.table.setItem(i, 5, QTableWidgetItem(format_duration(blk.duration_sec)))
            else:
                self.table.setHorizontalHeaderLabels(["时间段", "应用", "项目 / 文件", "分类", "窗口标题", "时长"])
                rows = self.storage.get_activities(
                    period.start_ts,
                    period.end_ts,
                    search=search_q,
                    limit=300,
                )
                self.table.setRowCount(len(rows))
                for i, rec in enumerate(rows):
                    s_str = dt.datetime.fromtimestamp(rec.start_ts).strftime("%H:%M:%S")
                    e_str = dt.datetime.fromtimestamp(rec.end_ts).strftime("%H:%M:%S")
                    item0 = QTableWidgetItem(f"{s_str} - {e_str}")
                    item0.setData(Qt.UserRole, rec.id)
                    self.table.setItem(i, 0, item0)
                    self.table.setItem(i, 1, QTableWidgetItem(rec.app_name))

                    if rec.project_name and rec.file_name:
                        ctx = f"{rec.project_name} / {rec.file_name}"
                    else:
                        ctx = rec.project_name or rec.file_name or "-"
                    self.table.setItem(i, 2, QTableWidgetItem(ctx))
                    self.table.setItem(i, 3, QTableWidgetItem(rec.category))
                    self.table.setItem(i, 4, QTableWidgetItem(rec.window_title))
                    self.table.setItem(i, 5, QTableWidgetItem(format_duration(rec.duration_sec)))
        finally:
            self.table.setUpdatesEnabled(True)

    def _show_table_context_menu(self, pos) -> None:
        row = self.table.rowAt(pos.y())
        if row < 0:
            return
        item = self.table.item(row, 0)
        if not item:
            return
        rec_id = item.data(Qt.UserRole)
        if rec_id is None:
            return
        menu = QMenu(self)
        act_del = menu.addAction("删除此条记录")
        if menu.exec_(self.table.viewport().mapToGlobal(pos)) == act_del:
            self.storage.delete_activity(int(rec_id))
            self.refresh_data()
