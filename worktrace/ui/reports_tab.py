"""Reports tab: daily, weekly, and monthly summary generator, viewer, editor, and exporter."""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path
from typing import Optional

from PyQt5.QtCore import QDate, Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication,
    QComboBox,
    QDateEdit,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..config import AppConfig
from ..git_scanner import sync_git_commits
from ..integrations import push_report_to_webhook, sync_report_to_obsidian
from ..logging_utils import get_logger
from ..shell_tracker import sync_shell_history
from ..storage import ReportRecord, Storage
from ..summarizer import (
    PeriodSpec,
    generate_summary,
    make_daily_period,
    make_monthly_period,
    make_weekly_period,
)

_logger = get_logger(__name__)


class SummaryWorker(QThread):
    status_changed = pyqtSignal(str)
    finished_ok = pyqtSignal(object, str, str)  # PeriodSpec, markdown, generator
    failed = pyqtSignal(str)

    def __init__(
        self,
        storage: Storage,
        config: AppConfig,
        period: PeriodSpec,
        use_llm: bool,
    ) -> None:
        super().__init__()
        self.storage = storage
        self.config = config
        self.period = period
        self.use_llm = use_llm

    def run(self) -> None:
        try:
            # Grab freshest uncommitted diffs & shell history right before generating summary
            if self.config.git_enabled:
                self.status_changed.emit("正在增量同步代码改动与 Git 提交...")
                try:
                    age_days = int(max(0.0, time.time() - self.period.start_ts) // 86400) + 2
                    lookback_days = min(90, max(3, age_days))
                    sync_git_commits(self.storage, self.config, lookback_days=lookback_days)
                except Exception as exc:
                    _logger.warning("Pre-summary git sync failed: %s", exc)
            if self.config.shell_history_enabled:
                try:
                    sync_shell_history(self.storage, self.config)
                except Exception as exc:
                    _logger.warning("Pre-summary shell sync failed: %s", exc)

            if self.use_llm:
                self.status_changed.emit("数据同步完成，正在等待大模型生成工作总结...")
            else:
                self.status_changed.emit("正在汇总数据并生成本地工作总结...")
            md, gen = generate_summary(self.storage, self.config, self.period, use_llm=self.use_llm)
            self.finished_ok.emit(self.period, md, gen)
        except Exception as e:
            self.failed.emit(str(e))


class WebhookPushWorker(QThread):
    done = pyqtSignal(bool, str)

    def __init__(self, webhook_type: str, webhook_url: str, title: str, content_md: str, proxy: str = "") -> None:
        super().__init__()
        self.webhook_type = webhook_type
        self.webhook_url = webhook_url
        self.title = title
        self.content_md = content_md
        self.proxy = proxy

    def run(self) -> None:
        try:
            resp = push_report_to_webhook(
                self.webhook_type,
                self.webhook_url,
                self.title,
                self.content_md,
                proxy=self.proxy,
            )
            self.done.emit(True, resp)
        except Exception as exc:
            self.done.emit(False, str(exc))


class ReportsTab(QWidget):
    def __init__(self, storage: Storage, config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self.config = config
        self._worker: Optional[SummaryWorker] = None
        self._push_worker: Optional[WebhookPushWorker] = None
        self._current_report: Optional[ReportRecord] = None
        self._current_period: Optional[PeriodSpec] = None
        self._editor_dirty = False
        self._loading_editor = False
        self._build_ui()
        self.refresh_history()
        self._load_selected_period_if_exists()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        ctrl = QFrame()
        ctrl.setObjectName("Card")
        c_lay = QHBoxLayout(ctrl)
        c_lay.setContentsMargins(14, 10, 14, 10)
        c_lay.setSpacing(10)

        c_lay.addWidget(QLabel("报告周期:"))
        self.period_combo = QComboBox()
        self.period_combo.addItems(["每日总结 (日报)", "每周总结 (周报)", "每月总结 (月报)"])
        self.period_combo.currentIndexChanged.connect(self._on_period_selector_changed)
        c_lay.addWidget(self.period_combo)

        c_lay.addWidget(QLabel("基准日期:"))
        self.date_edit = QDateEdit()
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDisplayFormat("yyyy-MM-dd")
        self.date_edit.setDate(QDate.currentDate())
        self.date_edit.dateChanged.connect(self._on_period_selector_changed)
        c_lay.addWidget(self.date_edit)

        c_lay.addWidget(QLabel("生成方式:"))
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["自动（已配大模型优先）", "大模型 AI 总结", "本地统计模板（离线）"])
        c_lay.addWidget(self.mode_combo)

        c_lay.addStretch(1)

        self.generate_btn = QPushButton("✨ 生成 / 刷新总结")
        self.generate_btn.setObjectName("PrimaryButton")
        self.generate_btn.clicked.connect(self.trigger_generate)
        c_lay.addWidget(self.generate_btn)
        root.addWidget(ctrl)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(8)

        left_card = QFrame()
        left_card.setObjectName("Card")
        left_card.setMinimumWidth(235)
        left_card.setMaximumWidth(320)
        l_lay = QVBoxLayout(left_card)
        l_lay.setContentsMargins(12, 10, 12, 10)
        l_lay.setSpacing(8)

        l_hdr = QHBoxLayout()
        l_title = QLabel("已保存的总结")
        l_title.setStyleSheet("font-weight: 700;")
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(["全部", "日报", "周报", "月报"])
        self.filter_combo.currentIndexChanged.connect(self.refresh_history)
        l_hdr.addWidget(l_title)
        l_hdr.addStretch(1)
        l_hdr.addWidget(self.filter_combo)
        l_lay.addLayout(l_hdr)

        self.history_list = QListWidget()
        self.history_list.itemClicked.connect(self._on_history_clicked)
        l_lay.addWidget(self.history_list, 1)
        splitter.addWidget(left_card)

        right_card = QFrame()
        right_card.setObjectName("Card")
        r_lay = QVBoxLayout(right_card)
        r_lay.setContentsMargins(14, 10, 14, 10)
        r_lay.setSpacing(8)

        r_hdr = QHBoxLayout()
        self.report_title_lbl = QLabel("尚未生成该周期的工作总结")
        self.report_title_lbl.setStyleSheet("font-size: 14px; font-weight: 700; color: #1E293B;")
        self.report_meta_lbl = QLabel("")
        self.report_meta_lbl.setStyleSheet("font-size: 11px; color: #64748B;")

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_col.addWidget(self.report_title_lbl)
        title_col.addWidget(self.report_meta_lbl)
        r_hdr.addLayout(title_col, 1)

        self.toggle_edit_btn = QPushButton("📝 编辑源码")
        self.toggle_edit_btn.setCheckable(True)
        self.toggle_edit_btn.toggled.connect(self._on_toggle_edit)

        self.save_edit_btn = QPushButton("💾 保存修改")
        self.save_edit_btn.clicked.connect(self._save_manual_edit)
        self.save_edit_btn.setVisible(False)

        self.copy_btn = QPushButton("📋 复制")
        self.copy_btn.clicked.connect(self._copy_markdown)

        self.export_btn = QPushButton("📤 导出 .md")
        self.export_btn.clicked.connect(self._export_markdown)

        self.obsidian_btn = QPushButton("📓 写入 Obsidian")
        self.obsidian_btn.clicked.connect(self._sync_to_obsidian)

        self.webhook_btn = QPushButton("🚀 推送到 IM")
        self.webhook_btn.clicked.connect(self._push_to_webhook)

        self.delete_btn = QPushButton("删除")
        self.delete_btn.setObjectName("DangerButton")
        self.delete_btn.clicked.connect(self._delete_current_report)

        r_hdr.addWidget(self.toggle_edit_btn)
        r_hdr.addWidget(self.save_edit_btn)
        r_hdr.addWidget(self.copy_btn)
        r_hdr.addWidget(self.export_btn)
        r_hdr.addWidget(self.obsidian_btn)
        r_hdr.addWidget(self.webhook_btn)
        r_hdr.addWidget(self.delete_btn)
        r_lay.addLayout(r_hdr)

        self.view_stack = QStackedWidget()
        self.preview = QTextBrowser()
        self.preview.setOpenExternalLinks(True)
        self.preview.setStyleSheet("QTextBrowser { padding: 10px; font-size: 13px; }")
        self.editor = QPlainTextEdit()
        self.editor.setStyleSheet("QPlainTextEdit { font-family: monospace; font-size: 13px; padding: 10px; }")
        self.editor.textChanged.connect(self._on_editor_text_changed)
        self.view_stack.addWidget(self.preview)
        self.view_stack.addWidget(self.editor)
        r_lay.addWidget(self.view_stack, 1)

        splitter.addWidget(right_card)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 7)
        root.addWidget(splitter, 1)

    def _selected_period(self) -> PeriodSpec:
        qd = self.date_edit.date()
        d = dt.date(qd.year(), qd.month(), qd.day())
        idx = self.period_combo.currentIndex()
        if idx == 0:
            return make_daily_period(d)
        if idx == 1:
            return make_weekly_period(d)
        return make_monthly_period(d.year, d.month)

    def _on_editor_text_changed(self) -> None:
        if not self._loading_editor:
            self._editor_dirty = True

    def _confirm_discard_unsaved_edits(self) -> bool:
        if not self._editor_dirty:
            return True
        reply = QMessageBox.question(
            self,
            "未保存的修改",
            "当前工作总结源码有尚未保存的手动编辑，切换后将丢失修改，是否继续？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return reply == QMessageBox.Yes

    def _on_period_selector_changed(self) -> None:
        if not self._confirm_discard_unsaved_edits():
            if self._current_period is not None:
                type_idx = {"daily": 0, "weekly": 1, "monthly": 2}.get(self._current_period.period_type, 0)
                d = self._current_period.start_dt.date()
                self.period_combo.blockSignals(True)
                self.date_edit.blockSignals(True)
                self.period_combo.setCurrentIndex(type_idx)
                self.date_edit.setDate(QDate(d.year, d.month, d.day))
                self.period_combo.blockSignals(False)
                self.date_edit.blockSignals(False)
            return
        self._load_selected_period_if_exists()

    def _load_selected_period_if_exists(self) -> None:
        period = self._selected_period()
        self._current_period = period
        rec = self.storage.get_report(period.period_type, period.period_key)
        if rec:
            self._display_report(rec)
        else:
            self._current_report = None
            self.report_title_lbl.setText(period.title)
            self.report_meta_lbl.setText("尚未生成，点击右上角「生成 / 刷新总结」立即创建")
            placeholder = (
                f"### {period.title}\n\n"
                "该周期还没有生成过总结。\n\n"
                "点击上方 **✨ 生成 / 刷新总结** 按钮，将自动扫描并融合：\n"
                "- **Git 提交与代码 Diff + 未提交工作区代码改动**\n"
                "- **VS Code / IDE 参与项目与编辑文件**\n"
                "- **终端关键编译 / 测试 / 运行命令**\n"
                "- **屏幕视觉工作流理解（如已开启）与手动笔记**\n"
            )
            self.preview.setMarkdown(placeholder)
            self._loading_editor = True
            self.editor.setPlainText("")
            self._loading_editor = False
            self._editor_dirty = False

    def generate_today_daily(self) -> None:
        self.period_combo.setCurrentIndex(0)
        self.date_edit.setDate(QDate.currentDate())
        self.trigger_generate()

    def trigger_generate(self, force_use_llm: Optional[bool] = None) -> None:
        if self._worker and self._worker.isRunning():
            return
        period = self._selected_period()
        self._current_period = period

        if force_use_llm is not None:
            use_llm = force_use_llm
        else:
            mode_idx = self.mode_combo.currentIndex()
            if mode_idx == 0:
                use_llm = bool(
                    self.config.llm_enabled
                    and self.config.llm_base_url.strip()
                    and self.config.llm_model.strip()
                )
            elif mode_idx == 1:
                if not self.config.llm_base_url.strip() or not self.config.llm_model.strip():
                    QMessageBox.warning(
                        self,
                        "未配置大模型",
                        "请先在「偏好设置」页面配置大模型 API Base URL、Key 和模型名称，或切换为「本地统计模板」。",
                    )
                    return
                use_llm = True
            else:
                use_llm = False

        self.generate_btn.setEnabled(False)
        self.generate_btn.setText("⏳ 正在同步代码并生成..." if use_llm else "⏳ 同步统计中...")
        self.report_meta_lbl.setText("正在扫描最新代码 Diff、终端命令并生成工作总结...")

        self._worker = SummaryWorker(self.storage, self.config.clone(), period, use_llm=use_llm)
        self._worker.status_changed.connect(self.report_meta_lbl.setText)
        self._worker.finished_ok.connect(self._on_generate_ok)
        self._worker.failed.connect(self._on_generate_failed)
        self._worker.start()

    def _on_generate_ok(self, period: PeriodSpec, md: str, generator: str) -> None:
        self.generate_btn.setEnabled(True)
        self.generate_btn.setText("✨ 生成 / 刷新总结")

        self.storage.save_report(
            period_type=period.period_type,
            period_key=period.period_key,
            title=period.title,
            start_ts=period.start_ts,
            end_ts=period.end_ts,
            generator=generator,
            content_md=md,
        )
        rec = self.storage.get_report(period.period_type, period.period_key)
        if rec:
            self._display_report(rec)
        self.refresh_history()

    def _on_generate_failed(self, err: str) -> None:
        self.generate_btn.setEnabled(True)
        self.generate_btn.setText("✨ 生成 / 刷新总结")
        self.report_meta_lbl.setText("大模型调用失败")
        reply = QMessageBox.question(
            self,
            "大模型生成失败",
            f"调用大模型接口时发生错误：\n{err}\n\n是否改用「本地统计模板」立即生成？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply == QMessageBox.Yes:
            self.trigger_generate(force_use_llm=False)

    def _display_report(self, rec: ReportRecord) -> None:
        self._current_report = rec
        self.report_title_lbl.setText(rec.title)
        gen_cn = "大模型 AI 生成" if rec.generator == "llm" else "本地统计模板"
        upd = dt.datetime.fromtimestamp(rec.updated_ts).strftime("%Y-%m-%d %H:%M")
        self.report_meta_lbl.setText(f"来源：{gen_cn}  ·  更新于 {upd}")
        self.preview.setMarkdown(rec.content_md)
        self._loading_editor = True
        self.editor.setPlainText(rec.content_md)
        self._loading_editor = False
        self._editor_dirty = False

    def refresh_history(self) -> None:
        selected_key = None
        cur_item = self.history_list.currentItem()
        if cur_item is not None:
            selected_key = cur_item.data(Qt.UserRole)
        elif self._current_report is not None:
            selected_key = (self._current_report.period_type, self._current_report.period_key)

        self.history_list.setUpdatesEnabled(False)
        try:
            self.history_list.clear()
            type_map = {0: None, 1: "daily", 2: "weekly", 3: "monthly"}
            ptype = type_map[self.filter_combo.currentIndex()]
            reports = self.storage.list_reports(period_type=ptype, limit=120)
            badge_map = {"daily": "日报", "weekly": "周报", "monthly": "月报"}
            for r in reports:
                badge = badge_map.get(r.period_type, r.period_type)
                tag = "AI" if r.generator == "llm" else "本地"
                item = QListWidgetItem(f"[{badge}] {r.period_key}  ({tag})")
                key = (r.period_type, r.period_key)
                item.setData(Qt.UserRole, key)
                self.history_list.addItem(item)
                if selected_key == key:
                    self.history_list.setCurrentItem(item)
        finally:
            self.history_list.setUpdatesEnabled(True)

    def _on_history_clicked(self, item: QListWidgetItem) -> None:
        if not self._confirm_discard_unsaved_edits():
            return
        ptype, pkey = item.data(Qt.UserRole)
        rec = self.storage.get_report(ptype, pkey)
        if rec:
            self._display_report(rec)

    def _on_toggle_edit(self, checked: bool) -> None:
        self.view_stack.setCurrentIndex(1 if checked else 0)
        self.save_edit_btn.setVisible(checked)
        self.toggle_edit_btn.setText("👁 预览效果" if checked else "📝 编辑源码")
        if not checked:
            self.preview.setMarkdown(self.editor.toPlainText())

    def _save_manual_edit(self) -> None:
        content = self.editor.toPlainText().strip()
        if not content:
            return
        if self._current_report:
            r = self._current_report
            self.storage.save_report(
                period_type=r.period_type,
                period_key=r.period_key,
                title=r.title,
                start_ts=r.start_ts,
                end_ts=r.end_ts,
                generator=r.generator,
                content_md=content,
            )
            updated = self.storage.get_report(r.period_type, r.period_key)
            if updated:
                self._display_report(updated)
            QMessageBox.information(self, "已保存", "总结内容已保存。")

    def _copy_markdown(self) -> None:
        text = self.editor.toPlainText()
        if not text.strip():
            return
        QApplication.clipboard().setText(text)
        self.report_meta_lbl.setText("已复制到剪贴板，可直接粘贴到飞书/钉钉/企微/Notion")

    def _export_markdown(self) -> None:
        text = self.editor.toPlainText()
        if not text.strip():
            QMessageBox.information(self, "无内容", "请先生成一份工作总结再导出。")
            return
        export_dir = Path(self.config.export_dir).expanduser()
        export_dir.mkdir(parents=True, exist_ok=True)
        default_name = (
            f"{self._current_report.period_type}_{self._current_report.period_key}.md"
            if self._current_report
            else "worktrace_report.md"
        )
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "导出 Markdown 报告",
            str(export_dir / default_name),
            "Markdown 文件 (*.md);;所有文件 (*)",
        )
        if path_str:
            Path(path_str).write_text(text, encoding="utf-8")
            QMessageBox.information(self, "导出成功", f"报告已保存至：\n{path_str}")

    def _sync_to_obsidian(self) -> None:
        text = self.editor.toPlainText().strip()
        if not text:
            QMessageBox.information(self, "无内容", "请先生成一份工作总结再写入 Obsidian。")
            return
        period = self._current_period or self._selected_period()
        ptype = self._current_report.period_type if self._current_report else period.period_type
        pkey = self._current_report.period_key if self._current_report else period.period_key
        title = self._current_report.title if self._current_report else period.title
        try:
            target = sync_report_to_obsidian(
                self.config.obsidian_vault_dir,
                self.config.obsidian_daily_template,
                ptype,
                pkey,
                title,
                text,
            )
            self.report_meta_lbl.setText(f"✅ 已同步至 Obsidian：{target}")
            QMessageBox.information(self, "写入 Obsidian 成功", f"已同步到：\n{target}")
        except Exception as exc:
            QMessageBox.warning(self, "写入 Obsidian 失败", str(exc))

    def _push_to_webhook(self) -> None:
        if self._push_worker and self._push_worker.isRunning():
            return
        text = self.editor.toPlainText().strip()
        if not text:
            QMessageBox.information(self, "无内容", "请先生成一份工作总结再推送。")
            return
        if not self.config.webhook_url.strip():
            QMessageBox.warning(self, "未配置 Webhook", "请先在「偏好设置」的「外部集成与 MCP 服务」中填写飞书/钉钉/企微 Webhook URL。")
            return
        title = self._current_report.title if self._current_report else self._selected_period().title
        self.webhook_btn.setEnabled(False)
        self.webhook_btn.setText("⏳ 推送中...")
        self._push_worker = WebhookPushWorker(
            self.config.webhook_type,
            self.config.webhook_url,
            title,
            text,
            proxy=self.config.llm_proxy,
        )
        self._push_worker.done.connect(self._on_webhook_done)
        self._push_worker.start()

    def _on_webhook_done(self, ok: bool, msg: str) -> None:
        self.webhook_btn.setEnabled(True)
        self.webhook_btn.setText("🚀 推送到 IM")
        if ok:
            self.report_meta_lbl.setText(f"✅ 已推送到 {self.config.webhook_type}")
            QMessageBox.information(self, "推送成功", f"报告已成功推送到 {self.config.webhook_type}。")
        else:
            self.report_meta_lbl.setText(f"❌ 推送失败：{msg}")
            QMessageBox.warning(self, "推送失败", msg)

    def _delete_current_report(self) -> None:
        if not self._current_report:
            return
        reply = QMessageBox.question(
            self,
            "确认删除",
            f"确定要删除「{self._current_report.title}」吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self.storage.delete_report(self._current_report.id)
            self._current_report = None
            self.refresh_history()
            self._load_selected_period_if_exists()
