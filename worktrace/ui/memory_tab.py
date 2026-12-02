"""Work Memory Search & AI Q&A tab (FTS5 retrieval + LLM grounded answers)."""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..config import AppConfig
from ..memory_qa import ask_work_memory
from ..privacy import redact_secrets
from ..storage import Storage

SOURCE_FILTER_ITEMS = [
    ("全部来源", None),
    ("Git 提交", ["commit"]),
    ("未提交改动", ["snapshot"]),
    ("终端命令", ["shell"]),
    ("工作笔记", ["note"]),
    ("视觉洞察", ["vision"]),
    ("窗口活动", ["activity"]),
    ("历史报告", ["report"]),
]

SOURCE_BADGE = {
    "commit": "Git提交",
    "snapshot": "未提交",
    "shell": "终端命令",
    "note": "笔记",
    "vision": "视觉洞察",
    "activity": "窗口活动",
    "report": "历史报告",
}


class MemoryQAWorker(QThread):
    finished_ok = pyqtSignal(str, list)  # markdown_answer, hits
    failed = pyqtSignal(str)

    def __init__(self, storage: Storage, config: AppConfig, question: str, days: int = 90) -> None:
        super().__init__()
        self.storage = storage
        self.config = config
        self.question = question
        self.days = days

    def run(self) -> None:
        try:
            answer, hits = ask_work_memory(self.storage, self.config, self.question, days=self.days)
            self.finished_ok.emit(answer, hits)
        except Exception as exc:
            self.failed.emit(str(exc))


class MemoryTab(QWidget):
    def __init__(self, storage: Storage, config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self.config = config
        self._qa_worker: Optional[MemoryQAWorker] = None
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        hdr = QLabel("工作记忆全文检索 & AI 问答（基于本地 SQLite FTS5 索引）")
        hdr.setObjectName("SectionTitle")
        root.addWidget(hdr)

        bar_card = QFrame()
        bar_card.setObjectName("Card")
        bar = QHBoxLayout(bar_card)
        bar.setContentsMargins(12, 10, 12, 10)
        bar.setSpacing(8)

        self.query_input = QLineEdit()
        self.query_input.setPlaceholderText("输入关键词秒查（如 bridge_node、pytest），或直接提问（如：我上周改了什么 ROS2 模块？）...")
        self.query_input.returnPressed.connect(self._run_search)

        self.days_combo = QComboBox()
        self.days_combo.addItems(["最近 7 天", "最近 30 天", "最近 90 天", "最近 365 天"])
        self.days_combo.setCurrentIndex(2)

        self.source_combo = QComboBox()
        for label, _ in SOURCE_FILTER_ITEMS:
            self.source_combo.addItem(label)

        self.search_btn = QPushButton("🔍 全文检索")
        self.search_btn.clicked.connect(self._run_search)

        self.ask_btn = QPushButton("✨ AI 回答")
        self.ask_btn.setObjectName("PrimaryButton")
        self.ask_btn.clicked.connect(self._run_qa)

        bar.addWidget(self.query_input, 1)
        bar.addWidget(self.days_combo)
        bar.addWidget(self.source_combo)
        bar.addWidget(self.search_btn)
        bar.addWidget(self.ask_btn)
        root.addWidget(bar_card)

        self.status_lbl = QLabel("提示：支持搜索代码提交、未提交 Diff、终端命令、窗口标题、视觉洞察、笔记与历史报告。")
        self.status_lbl.setStyleSheet("color: #64748B; font-size: 12px;")
        root.addWidget(self.status_lbl)

        main_split = QSplitter(Qt.Horizontal)
        main_split.setHandleWidth(8)

        # Left: hits table + detail preview
        left_split = QSplitter(Qt.Vertical)

        table_card = QFrame()
        table_card.setObjectName("Card")
        tl = QVBoxLayout(table_card)
        tl.setContentsMargins(10, 8, 10, 8)
        tl.addWidget(QLabel("📚 命中的本地证据（点击查看完整上下文）"))
        self.hits_table = QTableWidget(0, 3)
        self.hits_table.setHorizontalHeaderLabels(["时间", "来源", "摘要标题"])
        self.hits_table.setAlternatingRowColors(True)
        self.hits_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.hits_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.hits_table.verticalHeader().setVisible(False)
        self.hits_table.cellClicked.connect(self._on_hit_clicked)
        hh = self.hits_table.horizontalHeader()
        for col, w in ((0, 125), (1, 80)):
            hh.setSectionResizeMode(col, QHeaderView.Interactive)
            self.hits_table.setColumnWidth(col, w)
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        tl.addWidget(self.hits_table, 1)
        left_split.addWidget(table_card)

        detail_card = QFrame()
        detail_card.setObjectName("Card")
        dl = QVBoxLayout(detail_card)
        dl.setContentsMargins(10, 8, 10, 8)
        dl.addWidget(QLabel("🔎 证据详情"))
        self.detail_view = QPlainTextEdit()
        self.detail_view.setReadOnly(True)
        self.detail_view.setStyleSheet("font-family: monospace; font-size: 12px;")
        self.detail_view.setPlaceholderText("点击上方命中条目查看具体代码 Diff、命令或笔记原文...")
        dl.addWidget(self.detail_view, 1)
        left_split.addWidget(detail_card)
        left_split.setStretchFactor(0, 6)
        left_split.setStretchFactor(1, 4)

        main_split.addWidget(left_split)

        # Right: AI Q&A answer pane
        qa_card = QFrame()
        qa_card.setObjectName("Card")
        ql = QVBoxLayout(qa_card)
        ql.setContentsMargins(12, 10, 12, 10)
        ql.addWidget(QLabel("🤖 工作记忆问答结果"))
        self.answer_view = QTextBrowser()
        self.answer_view.setOpenExternalLinks(True)
        self.answer_view.setMarkdown(
            "在上方输入任何关键词或问题，例如：\n\n"
            "- `colcon build`\n"
            "- `我上周修复了哪些 Bug？`\n"
            "- `最近在哪个仓库改过什么接口？`\n\n"
            "点击 **🔍 全文检索** 立即秒搜本地索引；点击 **✨ AI 回答** 结合证据生成总结回答。"
        )
        ql.addWidget(self.answer_view, 1)
        main_split.addWidget(qa_card)

        main_split.setStretchFactor(0, 5)
        main_split.setStretchFactor(1, 5)
        root.addWidget(main_split, 1)

    def _selected_days(self) -> int:
        return [7, 30, 90, 365][self.days_combo.currentIndex()]

    def _selected_source_types(self) -> Optional[List[str]]:
        return SOURCE_FILTER_ITEMS[self.source_combo.currentIndex()][1]

    def _populate_hits(self, hits: List[Dict[str, Any]]) -> None:
        self.hits_table.setUpdatesEnabled(False)
        try:
            self.hits_table.setRowCount(len(hits))
            for i, h in enumerate(hits):
                t_str = dt.datetime.fromtimestamp(float(h["ts"])).strftime("%m-%d %H:%M")
                src = SOURCE_BADGE.get(str(h["source_type"]), str(h["source_type"]))
                title = redact_secrets(str(h["title"]))
                body = redact_secrets(str(h["body"]))

                it0 = QTableWidgetItem(t_str)
                it0.setData(Qt.UserRole, f"[{src}] {t_str}\n{title}\n\n{body}")
                self.hits_table.setItem(i, 0, it0)
                self.hits_table.setItem(i, 1, QTableWidgetItem(src))
                self.hits_table.setItem(i, 2, QTableWidgetItem(title))
        finally:
            self.hits_table.setUpdatesEnabled(True)

    def _on_hit_clicked(self, row: int, _col: int) -> None:
        it = self.hits_table.item(row, 0)
        if it:
            self.detail_view.setPlainText(str(it.data(Qt.UserRole) or ""))

    def _run_search(self) -> None:
        q = self.query_input.text().strip()
        if not q:
            return
        hits = self.storage.search_work_memory(
            q,
            days=self._selected_days(),
            source_types=self._selected_source_types(),
            limit=50,
        )
        self._populate_hits(hits)
        self.status_lbl.setText(f"🔍 关键词「{q}」共匹配 {len(hits)} 条本地工作记录")
        if hits:
            first = self.hits_table.item(0, 0)
            if first:
                self.detail_view.setPlainText(str(first.data(Qt.UserRole) or ""))
        else:
            self.detail_view.setPlainText("未找到匹配的本地记录。")

    def _run_qa(self) -> None:
        if self._qa_worker and self._qa_worker.isRunning():
            return
        q = self.query_input.text().strip()
        if not q:
            return
        self.ask_btn.setEnabled(False)
        self.ask_btn.setText("⏳ 检索并思考中...")
        self.status_lbl.setText("正在检索本地证据并生成回答...")
        self._qa_worker = MemoryQAWorker(
            self.storage,
            self.config.clone(),
            question=q,
            days=self._selected_days(),
        )
        self._qa_worker.finished_ok.connect(self._on_qa_ok)
        self._qa_worker.failed.connect(self._on_qa_failed)
        self._qa_worker.start()

    def _on_qa_ok(self, answer_md: str, hits: list) -> None:
        self.ask_btn.setEnabled(True)
        self.ask_btn.setText("✨ AI 回答")
        self._populate_hits(hits)
        self.answer_view.setMarkdown(answer_md)
        self.status_lbl.setText(f"✅ 已结合 {len(hits)} 条本地工作证据生成回答")

    def _on_qa_failed(self, err: str) -> None:
        self.ask_btn.setEnabled(True)
        self.ask_btn.setText("✨ AI 回答")
        self.status_lbl.setText(f"❌ 问答失败：{err}")
        QMessageBox.warning(self, "工作记忆问答失败", err)
