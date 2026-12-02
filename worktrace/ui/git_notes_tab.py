"""Deep work evidence tab: Code diffs (committed + uncommitted), shell commands, vision insights, and notes."""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path
from typing import Optional

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..config import AppConfig
from ..git_scanner import sync_git_commits
from ..shell_tracker import (
    import_recent_history,
    install_shell_hook,
    is_shell_hook_installed,
    sync_shell_history,
    uninstall_shell_hook,
)
from ..storage import Storage


class GitSyncWorker(QThread):
    done = pyqtSignal(dict)

    def __init__(self, storage: Storage, config: AppConfig, lookback_days: int = 35, force_rediscover: bool = True) -> None:
        super().__init__()
        self.storage = storage
        self.config = config
        self.lookback_days = lookback_days
        self.force_rediscover = force_rediscover

    def run(self) -> None:
        res = sync_git_commits(
            self.storage,
            self.config,
            lookback_days=self.lookback_days,
            force_rediscover=self.force_rediscover,
        )
        self.done.emit(res)


class ShellSyncWorker(QThread):
    done = pyqtSignal(str, int)  # mode ('import' | 'sync'), added_count

    def __init__(self, storage: Storage, config: AppConfig, mode: str = "sync") -> None:
        super().__init__()
        self.storage = storage
        self.config = config
        self.mode = mode

    def run(self) -> None:
        if self.mode == "import":
            added = import_recent_history(self.storage, limit=50)
        else:
            added = sync_shell_history(self.storage, self.config)
        self.done.emit(self.mode, added)


class GitNotesTab(QWidget):
    data_changed = pyqtSignal()
    vision_capture_requested = pyqtSignal()

    def __init__(self, storage: Storage, config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self.config = config
        self._git_worker: Optional[GitSyncWorker] = None
        self._shell_worker: Optional[ShellSyncWorker] = None
        self._build_ui()
        self.refresh_all()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        hdr = QLabel("工作内容明细（代码 Diff · 终端命令 · 屏幕视觉理解 · 工作笔记）")
        hdr.setObjectName("SectionTitle")
        root.addWidget(hdr)

        self.subtabs = QTabWidget()
        self.subtabs.addTab(self._build_code_tab(), "🌿 代码改动与 Git Diff")
        self.subtabs.addTab(self._build_shell_tab(), "💻 终端关键命令")
        self.subtabs.addTab(self._build_vision_tab(), "👁 屏幕视觉洞察")
        self.subtabs.addTab(self._build_notes_tab(), "📝 手动工作笔记")
        root.addWidget(self.subtabs, 1)

    # ---- Subtab 1: Git Commits + Uncommitted Snapshots + Diff Preview ----
    def _build_code_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        bar = QHBoxLayout()
        self.git_status_lbl = QLabel("点击任意提交或未提交快照，可在下方查看具体修改的代码 Diff 摘要")
        self.git_status_lbl.setStyleSheet("color: #64748B; font-size: 12px;")
        self.git_range = QComboBox()
        self.git_range.addItems(["最近 7 天", "最近 30 天", "最近 90 天"])
        self.git_range.setCurrentIndex(1)
        self.git_range.currentIndexChanged.connect(self.refresh_git)

        self.scan_git_btn = QPushButton("🔄 立即扫描代码改动与 Git")
        self.scan_git_btn.setObjectName("PrimaryButton")
        self.scan_git_btn.clicked.connect(self.trigger_git_sync)

        bar.addWidget(self.git_status_lbl, 1)
        bar.addWidget(self.git_range)
        bar.addWidget(self.scan_git_btn)
        lay.addLayout(bar)

        splitter = QSplitter(Qt.Vertical)
        splitter.setHandleWidth(8)

        # Top split: Uncommitted Snapshots + Commits
        top_split = QSplitter(Qt.Vertical)

        # Uncommitted Working-Tree Snapshots
        snap_card = QFrame()
        snap_card.setObjectName("Card")
        sl = QVBoxLayout(snap_card)
        sl.setContentsMargins(10, 8, 10, 8)
        sl.addWidget(QLabel("⚡ 未提交的工作区代码改动快照（没 commit 也知道你在改什么）"))
        self.snap_table = QTableWidget(0, 5)
        self.snap_table.setHorizontalHeaderLabels(["采样时间", "仓库", "分支", "变更行数", "修改的文件"])
        self.snap_table.setAlternatingRowColors(True)
        self.snap_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.snap_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.snap_table.verticalHeader().setVisible(False)
        self.snap_table.cellClicked.connect(self._on_snap_clicked)
        sh = self.snap_table.horizontalHeader()
        for col, width in ((0, 110), (1, 155), (2, 105), (3, 95)):
            sh.setSectionResizeMode(col, QHeaderView.Interactive)
            self.snap_table.setColumnWidth(col, width)
        sh.setSectionResizeMode(4, QHeaderView.Stretch)
        sl.addWidget(self.snap_table, 1)
        top_split.addWidget(snap_card)

        # Committed Git Log
        git_card = QFrame()
        git_card.setObjectName("Card")
        gl = QVBoxLayout(git_card)
        gl.setContentsMargins(10, 8, 10, 8)
        gl.addWidget(QLabel("✅ 已提交的 Git 记录"))
        self.git_table = QTableWidget(0, 5)
        self.git_table.setHorizontalHeaderLabels(["提交时间", "仓库", "提交说明", "变更", "改动文件"])
        self.git_table.setAlternatingRowColors(True)
        self.git_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.git_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.git_table.verticalHeader().setVisible(False)
        self.git_table.cellClicked.connect(self._on_commit_clicked)
        gh = self.git_table.horizontalHeader()
        for col, width in ((0, 110), (1, 145), (3, 120), (4, 220)):
            gh.setSectionResizeMode(col, QHeaderView.Interactive)
            self.git_table.setColumnWidth(col, width)
        gh.setSectionResizeMode(2, QHeaderView.Stretch)
        gl.addWidget(self.git_table, 1)
        top_split.addWidget(git_card)
        splitter.addWidget(top_split)

        # Bottom: Diff preview pane
        diff_card = QFrame()
        diff_card.setObjectName("Card")
        dl = QVBoxLayout(diff_card)
        dl.setContentsMargins(10, 8, 10, 8)
        self.diff_title = QLabel("🔍 代码改动 Diff 摘要预览")
        self.diff_title.setStyleSheet("font-weight: 600;")
        dl.addWidget(self.diff_title)
        self.diff_viewer = QPlainTextEdit()
        self.diff_viewer.setReadOnly(True)
        self.diff_viewer.setStyleSheet("font-family: monospace; font-size: 12px;")
        self.diff_viewer.setPlaceholderText("点击上方任意一条未提交快照或 Git 提交，即可查看提取出的函数级 Diff 摘要...")
        dl.addWidget(self.diff_viewer, 1)
        splitter.addWidget(diff_card)

        splitter.setStretchFactor(0, 6)
        splitter.setStretchFactor(1, 4)
        lay.addWidget(splitter, 1)
        return page

    # ---- Subtab 2: Shell Commands ----
    def _build_shell_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        # Hook status banner
        hook_card = QFrame()
        hook_card.setObjectName("Card")
        hl = QHBoxLayout(hook_card)
        hl.setContentsMargins(12, 8, 12, 8)
        hl.setSpacing(10)

        self.shell_hook_lbl = QLabel("")
        self.shell_hook_lbl.setWordWrap(True)
        self.shell_hook_btn = QPushButton("")
        self.shell_hook_btn.clicked.connect(self._toggle_shell_hook)
        hl.addWidget(self.shell_hook_lbl, 1)
        hl.addWidget(self.shell_hook_btn)
        lay.addWidget(hook_card)

        bar = QHBoxLayout()
        self.shell_status_lbl = QLabel("已自动过滤敏感密钥与 ls/cd 等高频噪音命令")
        self.shell_status_lbl.setStyleSheet("color: #64748B; font-size: 12px;")
        self.shell_range = QComboBox()
        self.shell_range.addItems(["最近 7 天", "最近 30 天", "最近 90 天"])
        self.shell_range.currentIndexChanged.connect(self.refresh_shell)

        self.import_shell_btn = QPushButton("📥 导入最近 50 条历史")
        self.import_shell_btn.clicked.connect(self._import_recent_shell)

        self.sync_shell_btn = QPushButton("🔄 立即同步终端历史")
        self.sync_shell_btn.setObjectName("PrimaryButton")
        self.sync_shell_btn.clicked.connect(self._sync_shell_now)

        bar.addWidget(self.shell_status_lbl, 1)
        bar.addWidget(self.shell_range)
        bar.addWidget(self.import_shell_btn)
        bar.addWidget(self.sync_shell_btn)
        lay.addLayout(bar)

        self.shell_table = QTableWidget(0, 5)
        self.shell_table.setHorizontalHeaderLabels(["记录时间", "分类", "来源", "工作目录", "执行命令"])
        self.shell_table.setAlternatingRowColors(True)
        self.shell_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.shell_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.shell_table.verticalHeader().setVisible(False)
        hh = self.shell_table.horizontalHeader()
        for col, width in ((0, 110), (1, 90), (2, 85), (3, 185)):
            hh.setSectionResizeMode(col, QHeaderView.Interactive)
            self.shell_table.setColumnWidth(col, width)
        hh.setSectionResizeMode(4, QHeaderView.Stretch)
        lay.addWidget(self.shell_table, 1)

        self._refresh_shell_hook_banner()
        return page

    # ---- Subtab 3: Screen Vision Insights ----
    def _build_vision_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        bar = QHBoxLayout()
        self.vision_status_lbl = QLabel(
            "开启「偏好设置 -> 屏幕视觉理解」后，定时截屏由多模态大模型提炼“你在屏幕里具体在做什么”，分析完自动删图"
        )
        self.vision_status_lbl.setStyleSheet("color: #64748B; font-size: 12px;")
        self.vision_range = QComboBox()
        self.vision_range.addItems(["最近 7 天", "最近 30 天", "最近 90 天"])
        self.vision_range.currentIndexChanged.connect(self.refresh_vision)

        self.capture_now_btn = QPushButton("📸 立即抓拍并分析一次")
        self.capture_now_btn.setObjectName("PrimaryButton")
        self.capture_now_btn.clicked.connect(self.vision_capture_requested.emit)

        bar.addWidget(self.vision_status_lbl, 1)
        bar.addWidget(self.vision_range)
        bar.addWidget(self.capture_now_btn)
        lay.addLayout(bar)

        self.vision_table = QTableWidget(0, 4)
        self.vision_table.setHorizontalHeaderLabels(["时间", "应用 / 项目", "视觉模型提炼的工作内容（右键删除）", "窗口标题"])
        self.vision_table.setAlternatingRowColors(True)
        self.vision_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.vision_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.vision_table.verticalHeader().setVisible(False)
        self.vision_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.vision_table.customContextMenuRequested.connect(self._vision_context_menu)
        vh = self.vision_table.horizontalHeader()
        for col, width in ((0, 110), (1, 155), (3, 185)):
            vh.setSectionResizeMode(col, QHeaderView.Interactive)
            self.vision_table.setColumnWidth(col, width)
        vh.setSectionResizeMode(2, QHeaderView.Stretch)
        lay.addWidget(self.vision_table, 1)
        return page

    # ---- Subtab 4: Manual Notes ----
    def _build_notes_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        add_row = QHBoxLayout()
        self.tag_combo = QComboBox()
        self.tag_combo.addItems(["已完成", "解决问题", "进行中", "会议", "日常"])
        self.tag_combo.setFixedWidth(105)
        self.note_input = QLineEdit()
        self.note_input.setPlaceholderText("输入今天完成的重要功能、解决的 Bug 或会议结论（按回车添加）...")
        self.note_input.returnPressed.connect(self._add_note)
        add_btn = QPushButton("添加笔记")
        add_btn.setObjectName("PrimaryButton")
        add_btn.clicked.connect(self._add_note)
        self.notes_range = QComboBox()
        self.notes_range.addItems(["最近 7 天", "最近 30 天", "最近 90 天"])
        self.notes_range.currentIndexChanged.connect(self.refresh_notes)

        add_row.addWidget(self.tag_combo)
        add_row.addWidget(self.note_input, 1)
        add_row.addWidget(add_btn)
        add_row.addWidget(self.notes_range)
        lay.addLayout(add_row)

        self.notes_table = QTableWidget(0, 3)
        self.notes_table.setHorizontalHeaderLabels(["时间", "标签", "内容（右键删除）"])
        self.notes_table.setAlternatingRowColors(True)
        self.notes_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.notes_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.notes_table.verticalHeader().setVisible(False)
        self.notes_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.notes_table.customContextMenuRequested.connect(self._note_context_menu)
        nh = self.notes_table.horizontalHeader()
        for col, width in ((0, 130), (1, 88)):
            nh.setSectionResizeMode(col, QHeaderView.Interactive)
            self.notes_table.setColumnWidth(col, width)
        nh.setSectionResizeMode(2, QHeaderView.Stretch)
        lay.addWidget(self.notes_table, 1)
        return page

    # ---- Handlers & Refreshers ----

    def _days_for_combo(self, combo: QComboBox) -> int:
        return [7, 30, 90][combo.currentIndex()]

    def _add_note(self) -> None:
        text = self.note_input.text().strip()
        if not text:
            return
        self.storage.add_note(text, tag=self.tag_combo.currentText())
        self.note_input.clear()
        self.refresh_notes()
        self.data_changed.emit()

    def _note_context_menu(self, pos) -> None:
        row = self.notes_table.rowAt(pos.y())
        if row < 0:
            return
        item = self.notes_table.item(row, 0)
        if not item:
            return
        note_id = item.data(Qt.UserRole)
        menu = QMenu(self)
        act_del = menu.addAction("删除这条笔记")
        if menu.exec_(self.notes_table.viewport().mapToGlobal(pos)) == act_del:
            self.storage.delete_note(int(note_id))
            self.refresh_notes()
            self.data_changed.emit()

    def _vision_context_menu(self, pos) -> None:
        row = self.vision_table.rowAt(pos.y())
        if row < 0:
            return
        item = self.vision_table.item(row, 0)
        if not item:
            return
        ins_id = item.data(Qt.UserRole)
        menu = QMenu(self)
        act_del = menu.addAction("删除这条视觉记录")
        if menu.exec_(self.vision_table.viewport().mapToGlobal(pos)) == act_del:
            self.storage.delete_screen_insight(int(ins_id))
            self.refresh_vision()
            self.data_changed.emit()

    def trigger_git_sync(self) -> None:
        if self._git_worker and self._git_worker.isRunning():
            return
        self.scan_git_btn.setEnabled(False)
        self.scan_git_btn.setText("⏳ 扫描中...")
        self._git_worker = GitSyncWorker(self.storage, self.config.clone(), lookback_days=90, force_rediscover=True)
        self._git_worker.done.connect(self._on_git_sync_done)
        self._git_worker.start()

    def _on_git_sync_done(self, res: dict) -> None:
        self.scan_git_btn.setEnabled(True)
        self.scan_git_btn.setText("🔄 立即扫描代码改动与 Git")
        self.git_status_lbl.setText(
            f"发现 {res.get('repos', 0)} 个仓库，新增 {res.get('new_commits', 0)} 条提交、{res.get('new_snapshots', 0)} 条未提交改动快照"
        )
        self.refresh_git()
        self.data_changed.emit()

    def _refresh_shell_hook_banner(self) -> None:
        installed = is_shell_hook_installed()
        if installed:
            self.shell_hook_lbl.setText(
                "✅ 已开启终端实时同步钩子（~/.bashrc）：新打开的终端（含 VS Code 终端）每执行一条命令都会实时记录时间与目录；已有终端可执行 source ~/.bashrc 立即生效。"
            )
            self.shell_hook_lbl.setStyleSheet("color: #166534; font-size: 12px;")
            self.shell_hook_btn.setText("关闭实时钩子")
            self.shell_hook_btn.setObjectName("")
        else:
            self.shell_hook_lbl.setText(
                "⚠️ 提示：Ubuntu Bash 默认只在「关闭终端窗口」时才写入 ~/.bash_history，所以正在打开的终端里的命令不会立刻同步。点击右侧按钮可一键开启实时记录！"
            )
            self.shell_hook_lbl.setStyleSheet("color: #92400E; font-size: 12px;")
            self.shell_hook_btn.setText("⚡ 一键开启终端实时同步")
            self.shell_hook_btn.setObjectName("PrimaryButton")
        self.shell_hook_btn.style().unpolish(self.shell_hook_btn)
        self.shell_hook_btn.style().polish(self.shell_hook_btn)

    def _toggle_shell_hook(self) -> None:
        if is_shell_hook_installed():
            uninstall_shell_hook()
            self._refresh_shell_hook_banner()
            self.shell_status_lbl.setText("已移除终端实时同步钩子")
        else:
            files = install_shell_hook()
            self._refresh_shell_hook_banner()
            files_str = "、".join(files) if files else "~/.bashrc"
            self.shell_status_lbl.setText(f"✅ 已写入实时同步钩子到 {files_str}")
            QMessageBox.information(
                self,
                "已开启终端实时同步",
                f"已将轻量级命令记录钩子写入：\n{files_str}\n\n"
                "• 之后新打开的终端（含 VS Code 内置终端）将实时记录每条命令。\n"
                "• 已经打开的终端执行一次 `source ~/.bashrc` 即可立即生效。",
            )

    def _set_shell_buttons_enabled(self, enabled: bool) -> None:
        self.import_shell_btn.setEnabled(enabled)
        self.sync_shell_btn.setEnabled(enabled)

    def _import_recent_shell(self) -> None:
        if self._shell_worker and self._shell_worker.isRunning():
            return
        self._set_shell_buttons_enabled(False)
        self.shell_status_lbl.setText("⏳ 正在从历史文件导入最近 50 条命令...")
        self._shell_worker = ShellSyncWorker(self.storage, self.config.clone(), mode="import")
        self._shell_worker.done.connect(self._on_shell_worker_done)
        self._shell_worker.start()

    def _sync_shell_now(self) -> None:
        if not self.config.shell_history_enabled:
            self.shell_status_lbl.setText("⚠️ 请先在「偏好设置」中勾选“增量采集终端关键命令”")
            return
        if self._shell_worker and self._shell_worker.isRunning():
            return
        self._set_shell_buttons_enabled(False)
        self.shell_status_lbl.setText("⏳ 正在同步终端历史与活动进程...")
        self._shell_worker = ShellSyncWorker(self.storage, self.config.clone(), mode="sync")
        self._shell_worker.done.connect(self._on_shell_worker_done)
        self._shell_worker.start()

    def _on_shell_worker_done(self, mode: str, added: int) -> None:
        self._set_shell_buttons_enabled(True)
        self.refresh_shell()
        self.data_changed.emit()
        if mode == "import":
            if added > 0:
                self.shell_status_lbl.setText(f"✅ 已从历史文件导入最近 {added} 条有效命令")
            else:
                self.shell_status_lbl.setText("最近的终端历史已全部在列表中，无新增条目")
        else:
            if added > 0:
                self.shell_status_lbl.setText(f"✅ 同步成功：新增 {added} 条命令")
            elif is_shell_hook_installed():
                self.shell_status_lbl.setText("已是最新（暂无新执行命令；若在旧终端中执行，请先运行 source ~/.bashrc）")
            else:
                self.shell_status_lbl.setText("未发现新落盘的命令（Bash 关闭终端才会写入历史；可点击上方「⚡ 一键开启终端实时同步」或「📥 导入最近 50 条历史」）")

    def _on_snap_clicked(self, row: int, _col: int) -> None:
        it = self.snap_table.item(row, 0)
        if not it:
            return
        title, diff = it.data(Qt.UserRole) or ("", "")
        self.diff_title.setText(f"🔍 未提交改动 Diff：{title}")
        self.diff_viewer.setPlainText(diff or "(无文本 Diff 摘要)")

    def _on_commit_clicked(self, row: int, _col: int) -> None:
        it = self.git_table.item(row, 0)
        if not it:
            return
        title, diff = it.data(Qt.UserRole) or ("", "")
        self.diff_title.setText(f"🔍 提交 Diff：{title}")
        self.diff_viewer.setPlainText(diff or "(该提交无文本 Diff 摘要，可点击右上角重新扫描)")

    def set_vision_busy(self, busy: bool, message: str = "") -> None:
        self.capture_now_btn.setEnabled(not busy)
        self.capture_now_btn.setText("⏳ 分析屏幕中..." if busy else "📸 立即抓拍并分析一次")
        if message:
            self.vision_status_lbl.setText(message)

    def refresh_notes(self) -> None:
        days = self._days_for_combo(self.notes_range)
        now = time.time()
        notes = self.storage.get_notes(now - days * 86400, now + 60)
        self.notes_table.setUpdatesEnabled(False)
        try:
            self.notes_table.setRowCount(len(notes))
            for i, n in enumerate(notes):
                t_str = dt.datetime.fromtimestamp(n.created_ts).strftime("%Y-%m-%d %H:%M")
                it0 = QTableWidgetItem(t_str)
                it0.setData(Qt.UserRole, n.id)
                self.notes_table.setItem(i, 0, it0)
                self.notes_table.setItem(i, 1, QTableWidgetItem(n.tag))
                self.notes_table.setItem(i, 2, QTableWidgetItem(n.content))
        finally:
            self.notes_table.setUpdatesEnabled(True)

    def refresh_git(self) -> None:
        days = self._days_for_combo(self.git_range)
        now = time.time()

        snaps = self.storage.get_code_snapshots(now - days * 86400, now + 60, limit=50)
        self.snap_table.setUpdatesEnabled(False)
        try:
            self.snap_table.setRowCount(len(snaps))
            for i, s in enumerate(snaps):
                t_str = dt.datetime.fromtimestamp(s.captured_ts).strftime("%m-%d %H:%M")
                it0 = QTableWidgetItem(t_str)
                it0.setData(Qt.UserRole, (f"{s.repo_name} ({s.branch})", s.diff_summary))
                self.snap_table.setItem(i, 0, it0)
                self.snap_table.setItem(i, 1, QTableWidgetItem(s.repo_name))
                self.snap_table.setItem(i, 2, QTableWidgetItem(s.branch))
                self.snap_table.setItem(i, 3, QTableWidgetItem(f"+{s.insertions}/-{s.deletions}"))
                self.snap_table.setItem(i, 4, QTableWidgetItem(s.changed_files))
        finally:
            self.snap_table.setUpdatesEnabled(True)

        commits = self.storage.get_git_commits(now - days * 86400, now + 60)
        self.git_table.setUpdatesEnabled(False)
        try:
            self.git_table.setRowCount(len(commits))
            for i, c in enumerate(commits):
                t_str = dt.datetime.fromtimestamp(c.committed_ts).strftime("%m-%d %H:%M")
                stat = f"+{c.insertions}/-{c.deletions} ({c.files_changed}f)"
                it0 = QTableWidgetItem(t_str)
                it0.setData(Qt.UserRole, (f"{c.repo_name} {c.commit_hash[:7]} - {c.message}", c.diff_summary))
                self.git_table.setItem(i, 0, it0)
                self.git_table.setItem(i, 1, QTableWidgetItem(c.repo_name))
                self.git_table.setItem(i, 2, QTableWidgetItem(c.message))
                self.git_table.setItem(i, 3, QTableWidgetItem(stat))
                self.git_table.setItem(i, 4, QTableWidgetItem(c.changed_files or "-"))
        finally:
            self.git_table.setUpdatesEnabled(True)

    def refresh_shell(self) -> None:
        days = self._days_for_combo(self.shell_range)
        now = time.time()
        cmds = self.storage.get_shell_commands(now - days * 86400, now + 60, limit=150)
        home_str = str(Path.home())
        src_map = {"realtime": "实时钩子", "proc": "运行进程", "bash": "bash历史", "zsh": "zsh历史"}
        self.shell_table.setUpdatesEnabled(False)
        try:
            self.shell_table.setRowCount(len(cmds))
            for i, c in enumerate(cmds):
                t_str = dt.datetime.fromtimestamp(c.executed_ts).strftime("%m-%d %H:%M")
                cwd_disp = c.cwd.replace(home_str, "~", 1) if c.cwd else "-"
                self.shell_table.setItem(i, 0, QTableWidgetItem(t_str))
                self.shell_table.setItem(i, 1, QTableWidgetItem(c.category))
                self.shell_table.setItem(i, 2, QTableWidgetItem(src_map.get(c.shell, c.shell)))
                self.shell_table.setItem(i, 3, QTableWidgetItem(cwd_disp))
                self.shell_table.setItem(i, 4, QTableWidgetItem(c.command))
        finally:
            self.shell_table.setUpdatesEnabled(True)

    def refresh_vision(self) -> None:
        days = self._days_for_combo(self.vision_range)
        now = time.time()
        rows = self.storage.get_screen_insights(now - days * 86400, now + 60, limit=80)
        self.vision_table.setUpdatesEnabled(False)
        try:
            self.vision_table.setRowCount(len(rows))
            for i, r in enumerate(rows):
                t_str = dt.datetime.fromtimestamp(r.captured_ts).strftime("%m-%d %H:%M")
                it0 = QTableWidgetItem(t_str)
                it0.setData(Qt.UserRole, r.id)
                self.vision_table.setItem(i, 0, it0)
                ctx = f"{r.app_name} / {r.project_name}" if r.project_name else r.app_name
                self.vision_table.setItem(i, 1, QTableWidgetItem(ctx))
                self.vision_table.setItem(i, 2, QTableWidgetItem(r.summary))
                self.vision_table.setItem(i, 3, QTableWidgetItem(r.window_title))
        finally:
            self.vision_table.setUpdatesEnabled(True)

    def refresh_all(self) -> None:
        self.refresh_git()
        self.refresh_shell()
        self.refresh_vision()
        self.refresh_notes()
