"""Main application window, background polling, code/shell/vision workers, and Ubuntu tray integration."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import List, Optional, Tuple

from PyQt5.QtCore import QBuffer, QIODevice, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .. import APP_DISPLAY_NAME, APP_VERSION
from ..collector import ActivityRecorder, WindowSnapshot, get_active_window_id_x11
from ..config import AppConfig
from ..git_scanner import sync_git_commits
from ..logging_utils import get_logger
from ..scheduler import auto_generate_missing_reports
from ..screen_analyzer import ScreenAnalyzer
from ..shell_tracker import sync_shell_history
from ..storage import Storage
from .dashboard_tab import DashboardTab
from .git_notes_tab import GitNotesTab
from .icons import ensure_desktop_icon_file, make_app_icon, make_tray_icon
from .memory_tab import MemoryTab
from .reports_tab import ReportsTab
from .settings_tab import SettingsTab

_logger = get_logger(__name__)


class PollLoopWorker(QThread):
    """Persistent background worker that samples active windows without per-tick thread churn."""

    polled = pyqtSignal(object)  # WindowSnapshot

    def __init__(self, recorder: ActivityRecorder, interval_sec: int = 5, recording: bool = True) -> None:
        super().__init__()
        self.recorder = recorder
        self._interval_sec = max(2, int(interval_sec))
        self._recording = bool(recording)
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._state_lock = threading.Lock()

    def set_recording(self, recording: bool) -> None:
        with self._state_lock:
            self._recording = bool(recording)
        if recording:
            self._wake_event.set()

    def set_interval(self, interval_sec: int) -> None:
        with self._state_lock:
            self._interval_sec = max(2, int(interval_sec))
        self._wake_event.set()

    def trigger_now(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def run(self) -> None:
        # Brief initial delay matching previous startup behavior
        if self._wake_event.wait(timeout=0.8):
            self._wake_event.clear()
        while not self._stop_event.is_set():
            with self._state_lock:
                is_rec = self._recording
                interval = self._interval_sec
            if is_rec:
                try:
                    snap = self.recorder.poll_once()
                    if not self._stop_event.is_set():
                        self.polled.emit(snap)
                except Exception as exc:
                    _logger.warning("Window poll error: %s", exc)
            self._wake_event.wait(timeout=float(interval))
            self._wake_event.clear()


class MaintenanceWorker(QThread):
    finished_task = pyqtSignal(dict)  # {generated, git_changed, shell_added}

    def __init__(self, storage: Storage, config: AppConfig, do_git: bool = True, do_reports: bool = True) -> None:
        super().__init__()
        self.storage = storage
        self.config = config
        self.do_git = do_git
        self.do_reports = do_reports
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        shell_added = 0
        if self.config.shell_history_enabled and not self._cancelled.is_set():
            try:
                shell_added = sync_shell_history(self.storage, self.config)
            except Exception as exc:
                _logger.warning("Background shell sync failed: %s", exc)
        git_changed = False
        if self.do_git and self.config.git_enabled and not self._cancelled.is_set():
            try:
                res = sync_git_commits(self.storage, self.config, lookback_days=35)
                git_changed = bool(res.get("new_commits", 0) or res.get("new_snapshots", 0))
            except Exception as exc:
                _logger.warning("Background git sync failed: %s", exc)
        generated: List[Tuple[str, str]] = []
        if self.do_reports and self.config.auto_generate_reports and not self._cancelled.is_set():
            try:
                generated = auto_generate_missing_reports(self.storage, self.config)
            except Exception as exc:
                _logger.warning("Background auto report failed: %s", exc)
        if self.do_reports and self.config.data_retention_days > 0 and not self._cancelled.is_set():
            try:
                self.storage.prune_old_data(self.config.data_retention_days)
            except Exception as exc:
                _logger.warning("Data retention prune failed: %s", exc)
        if not self._cancelled.is_set():
            self.finished_task.emit(
                {
                    "generated": generated,
                    "git_changed": git_changed,
                    "shell_added": shell_added,
                }
            )


class VisionWorker(QThread):
    done = pyqtSignal(bool, str, bool)  # ok, summary_or_error, manual

    def __init__(
        self,
        analyzer: ScreenAnalyzer,
        png_bytes: bytes,
        snapshot: Optional[WindowSnapshot],
        manual: bool = False,
    ) -> None:
        super().__init__()
        self.analyzer = analyzer
        self.png_bytes = png_bytes
        self.snapshot = snapshot
        self.manual = manual

    def run(self) -> None:
        try:
            summary = self.analyzer.analyze_png_bytes(self.png_bytes, self.snapshot, force=self.manual)
            if summary is None:
                self.done.emit(True, "", self.manual)
            else:
                self.done.emit(True, summary, self.manual)
        except Exception as e:
            self.done.emit(False, str(e), self.manual)


class MainWindow(QMainWindow):
    def __init__(self, project_root: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.project_root = project_root
        self.exec_path = str(project_root / "run.sh")
        self.icon_path = str(ensure_desktop_icon_file(project_root / "assets" / "icon.png"))

        self.config = AppConfig.load()
        self.storage = Storage()
        self.recorder = ActivityRecorder(self.storage, self.config)
        self.screen_analyzer = ScreenAnalyzer(self.storage, self.config)
        self.recording = bool(self.config.auto_start_recording)
        self._force_quit = False
        self._cleaned_up = False
        self._tray_hint_shown = False
        self._poll_worker = PollLoopWorker(
            self.recorder,
            interval_sec=self.config.poll_interval_sec,
            recording=self.recording,
        )
        self._poll_worker.polled.connect(self._on_polled)
        self._maint_worker: Optional[MaintenanceWorker] = None
        self._vision_worker: Optional[VisionWorker] = None
        self._tick_counter = 0

        self.setWindowTitle(f"{APP_DISPLAY_NAME}  v{APP_VERSION}")
        self.setWindowIcon(make_app_icon())
        self.resize(1160, 760)
        self.setMinimumSize(900, 620)

        self._build_ui()
        self._setup_tray()
        self._setup_timers()

        self._poll_worker.start()
        QTimer.singleShot(2500, lambda: self._run_maintenance(do_git=True, do_reports=True))

    def _build_ui(self) -> None:
        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Left Sidebar ----
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(205)
        s_lay = QVBoxLayout(sidebar)
        s_lay.setContentsMargins(14, 18, 14, 14)
        s_lay.setSpacing(6)

        brand = QLabel("WorkTrace")
        brand.setObjectName("BrandTitle")
        brand_sub = QLabel("工作迹 · 深度感知与总结")
        brand_sub.setObjectName("BrandSub")
        s_lay.addWidget(brand)
        s_lay.addWidget(brand_sub)
        s_lay.addSpacing(16)

        self.nav_buttons: List[QPushButton] = []
        nav_items = [
            ("📊  今日概览", 0),
            ("📑  工作总结", 1),
            ("🔍  工作内容明细", 2),
            ("🧠  记忆搜索与问答", 3),
            ("⚙️  偏好设置", 4),
        ]
        for label, idx in nav_items:
            btn = QPushButton(label)
            btn.setObjectName("NavButton")
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, i=idx: self.switch_page(i))
            s_lay.addWidget(btn)
            self.nav_buttons.append(btn)

        s_lay.addStretch(1)

        self.sidebar_status = QLabel("● 后台记录运行中")
        self.sidebar_status.setStyleSheet("color: #16A34A; font-size: 12px; font-weight: 600; padding: 6px;")
        s_lay.addWidget(self.sidebar_status)

        self.sidebar_quick_report_btn = QPushButton("✨ 一键生成今日日报")
        self.sidebar_quick_report_btn.setObjectName("PrimaryButton")
        self.sidebar_quick_report_btn.clicked.connect(self._quick_generate_today)
        s_lay.addWidget(self.sidebar_quick_report_btn)

        root.addWidget(sidebar)

        # ---- Right Stacked Pages ----
        self.pages = QStackedWidget()
        self.dashboard_tab = DashboardTab(self.storage)
        self.reports_tab = ReportsTab(self.storage, self.config)
        self.git_notes_tab = GitNotesTab(self.storage, self.config)
        self.memory_tab = MemoryTab(self.storage, self.config)
        self.settings_tab = SettingsTab(self.config, self.exec_path, self.icon_path)

        self.dashboard_tab.toggle_recording_requested.connect(self.toggle_recording)
        self.dashboard_tab.note_added.connect(self.git_notes_tab.refresh_notes)
        self.git_notes_tab.data_changed.connect(self.dashboard_tab.refresh_data)
        self.git_notes_tab.vision_capture_requested.connect(lambda: self._trigger_vision_capture(manual=True))
        self.settings_tab.settings_saved.connect(self._on_settings_saved)

        self.pages.addWidget(self.dashboard_tab)
        self.pages.addWidget(self.reports_tab)
        self.pages.addWidget(self.git_notes_tab)
        self.pages.addWidget(self.memory_tab)
        self.pages.addWidget(self.settings_tab)
        root.addWidget(self.pages, 1)

        self.setCentralWidget(central)
        self.switch_page(0)

    def switch_page(self, idx: int) -> None:
        # Auto-flush any pending settings edits before leaving Settings page
        if self.pages.currentIndex() == 4 and idx != 4:
            self.settings_tab.save_silently()
        self.pages.setCurrentIndex(idx)
        for i, btn in enumerate(self.nav_buttons):
            btn.setProperty("active", i == idx)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if idx == 0:
            self.dashboard_tab.refresh_data()
        elif idx == 1:
            self.reports_tab.refresh_history()
        elif idx == 2:
            self.git_notes_tab.refresh_all()

    def _setup_tray(self) -> None:
        self.tray = QSystemTrayIcon(make_tray_icon(self.recording), self)
        self.tray.setToolTip(f"{APP_DISPLAY_NAME} - 记录中" if self.recording else f"{APP_DISPLAY_NAME} - 已暂停")

        self.tray_menu = QMenu(self)
        self.act_show = QAction("打开主界面", self)
        self.act_show.triggered.connect(self.bring_to_front)

        self.act_toggle = QAction("暂停后台记录" if self.recording else "继续后台记录", self)
        self.act_toggle.triggered.connect(self.toggle_recording)

        self.act_quick_note = QAction("快速记一条工作...", self)
        self.act_quick_note.triggered.connect(self._tray_quick_note)

        self.act_today_report = QAction("生成今日工作日报", self)
        self.act_today_report.triggered.connect(self._quick_generate_today)

        self.act_quit = QAction("完全退出", self)
        self.act_quit.triggered.connect(self.quit_app)

        self.tray_menu.addAction(self.act_show)
        self.tray_menu.addAction(self.act_toggle)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.act_quick_note)
        self.tray_menu.addAction(self.act_today_report)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.act_quit)

        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.isVisible() and not self.isMinimized():
                self.hide()
            else:
                self.bring_to_front()

    def _setup_timers(self) -> None:
        # Fast shell sync every 30s (realtime hook + active /proc terminal commands)
        self.shell_timer = QTimer(self)
        self.shell_timer.timeout.connect(lambda: self._run_maintenance(do_git=False, do_reports=False))
        self.shell_timer.start(30 * 1000)

        # Periodic maintenance: sync git commits, uncommitted code diffs, shell history every 5 min
        self.maint_timer = QTimer(self)
        self.maint_timer.timeout.connect(lambda: self._run_maintenance(do_git=True, do_reports=True))
        self.maint_timer.start(5 * 60 * 1000)

        # Optional periodic vision screen analysis
        self.vision_timer = QTimer(self)
        self.vision_timer.timeout.connect(self._on_vision_timer)
        self._apply_vision_timer()

    def _apply_vision_timer(self) -> None:
        if self.config.vision_enabled:
            interval_ms = max(1, int(self.config.vision_interval_min)) * 60 * 1000
            self.vision_timer.start(interval_ms)
        else:
            self.vision_timer.stop()

    def _on_polled(self, snap: WindowSnapshot) -> None:
        self.dashboard_tab.sync_date_if_midnight_passed()
        self.dashboard_tab.update_live_status(self.recording, snap)
        self._tick_counter += 1
        if self.isVisible() and self.pages.currentIndex() == 0 and self._tick_counter % 3 == 0:
            self.dashboard_tab.refresh_data()

    def _on_vision_timer(self) -> None:
        if not self.recording or not self.config.vision_enabled:
            return
        snap = self.recorder.last_snapshot
        if snap and (snap.is_idle or snap.is_ignored):
            return
        self._trigger_vision_capture(manual=False)

    def _capture_screen_png(self) -> Optional[bytes]:
        """Capture active window (if configured) or primary screen via Qt5 native X11 grabWindow."""
        screen = QApplication.primaryScreen()
        if not screen:
            return None
        pixmap = None
        if self.config.vision_capture_active_window_only:
            wid = get_active_window_id_x11()
            if wid is not None:
                candidate = screen.grabWindow(wid)
                if not candidate.isNull():
                    pixmap = candidate
        if pixmap is None:
            pixmap = screen.grabWindow(0)
        if pixmap.isNull():
            return None
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        pixmap.save(buf, "PNG")
        return bytes(buf.data())

    def _trigger_vision_capture(self, manual: bool = False) -> None:
        if self._vision_worker and self._vision_worker.isRunning():
            return
        base_url, _api_key, model = self.config.effective_vision_endpoint()
        if not base_url.strip() or not model.strip():
            if manual:
                QMessageBox.warning(
                    self,
                    "未配置视觉模型",
                    "请先在「偏好设置」中配置支持图片输入的大模型（如 Gemini 2.5 Flash、GPT-4o-mini、Qwen-VL 或本地 Ollama VL）。",
                )
            return

        png_bytes = self._capture_screen_png()
        if not png_bytes:
            if manual:
                QMessageBox.warning(self, "截屏失败", "无法获取当前屏幕画面。")
            return

        if manual:
            self.git_notes_tab.set_vision_busy(True, "正在调用视觉模型分析当前屏幕工作内容...")

        self.screen_analyzer.config = self.config.clone()
        self._vision_worker = VisionWorker(
            self.screen_analyzer,
            png_bytes=png_bytes,
            snapshot=self.recorder.last_snapshot,
            manual=manual,
        )
        self._vision_worker.done.connect(self._on_vision_done)
        self._vision_worker.start()

    def _on_vision_done(self, ok: bool, msg: str, manual: bool) -> None:
        if manual:
            if ok:
                self.git_notes_tab.set_vision_busy(False, f"✅ 最新识别：{msg}" if msg else "画面无明显变化，已跳过")
            else:
                self.git_notes_tab.set_vision_busy(False, f"❌ 视觉分析失败：{msg}")
                QMessageBox.warning(self, "视觉分析失败", msg)
        if ok and msg:
            self.git_notes_tab.refresh_vision()
            self.dashboard_tab.refresh_data()

    def _run_maintenance(self, do_git: bool = True, do_reports: bool = True) -> None:
        if self._maint_worker and self._maint_worker.isRunning():
            return
        self._maint_worker = MaintenanceWorker(self.storage, self.config.clone(), do_git=do_git, do_reports=do_reports)
        self._maint_worker.finished_task.connect(self._on_maintenance_done)
        self._maint_worker.start()

    def _on_maintenance_done(self, info: dict) -> None:
        generated = info.get("generated") or []
        git_changed = bool(info.get("git_changed"))
        shell_added = int(info.get("shell_added") or 0)

        if self.isVisible():
            idx = self.pages.currentIndex()
            if idx == 0 and (git_changed or shell_added > 0):
                self.dashboard_tab.refresh_data()
            elif idx == 1 and generated:
                self.reports_tab.refresh_history()
            elif idx == 2:
                if git_changed:
                    self.git_notes_tab.refresh_git()
                if shell_added > 0:
                    self.git_notes_tab.refresh_shell()

        if generated and self.tray.isVisible():
            desc = ", ".join(f"{p[1]}" for p in generated)
            self.tray.showMessage(
                APP_DISPLAY_NAME,
                f"已自动生成工作总结：{desc}",
                QSystemTrayIcon.Information,
                4000,
            )

    def toggle_recording(self) -> None:
        self.recording = not self.recording
        self._poll_worker.set_recording(self.recording)
        if not self.recording:
            self.recorder.reset_session()
            self.sidebar_status.setText("● 后台记录已暂停")
            self.sidebar_status.setStyleSheet("color: #D97706; font-size: 12px; font-weight: 600; padding: 6px;")
            self.act_toggle.setText("继续后台记录")
            self.tray.setToolTip(f"{APP_DISPLAY_NAME} - 已暂停")
        else:
            self.sidebar_status.setText("● 后台记录运行中")
            self.sidebar_status.setStyleSheet("color: #16A34A; font-size: 12px; font-weight: 600; padding: 6px;")
            self.act_toggle.setText("暂停后台记录")
            self.tray.setToolTip(f"{APP_DISPLAY_NAME} - 记录中")

        self.tray.setIcon(make_tray_icon(self.recording))
        self.dashboard_tab.update_live_status(self.recording, self.recorder.last_snapshot)

    def _tray_quick_note(self) -> None:
        text, ok = QInputDialog.getText(
            self,
            "快速记一条工作",
            "刚刚完成了什么功能或解决了什么问题？（会自动汇总到日报/周报/月报）",
        )
        if ok and text.strip():
            self.storage.add_note(text.strip(), tag="已完成")
            self.dashboard_tab.refresh_data()
            self.git_notes_tab.refresh_notes()

    def _quick_generate_today(self) -> None:
        self.bring_to_front()
        self.switch_page(1)
        self.reports_tab.generate_today_daily()

    def _on_settings_saved(self) -> None:
        self._poll_worker.set_interval(self.config.poll_interval_sec)
        self._apply_vision_timer()

    def bring_to_front(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.dashboard_tab.sync_date_if_midnight_passed()
        if self.pages.currentIndex() == 0:
            self.dashboard_tab.refresh_data()

    def closeEvent(self, event) -> None:
        if not self._force_quit and self.config.close_to_tray and self.tray.isVisible():
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage(
                    APP_DISPLAY_NAME,
                    "WorkTrace 已最小化到顶部托盘，继续在后台静默记录你的工作。",
                    QSystemTrayIcon.Information,
                    3000,
                )
            return
        self._cleanup_before_exit()
        event.accept()

    def quit_app(self) -> None:
        self._force_quit = True
        self._cleanup_before_exit()
        self.hide()
        QApplication.quit()

    def _cleanup_before_exit(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True

        try:
            self.settings_tab.save_silently()
        except Exception:
            pass
        self.shell_timer.stop()
        self.maint_timer.stop()
        self.vision_timer.stop()

        self._poll_worker.stop()
        if self._maint_worker:
            self._maint_worker.cancel()

        workers = (
            self._poll_worker,
            self._maint_worker,
            self._vision_worker,
            self.reports_tab._worker,
            self.reports_tab._push_worker,
            self.git_notes_tab._git_worker,
            self.git_notes_tab._shell_worker,
            self.memory_tab._qa_worker,
            self.settings_tab._test_worker,
        )
        still_running = False
        for w in workers:
            if w and w.isRunning():
                if not w.wait(3000):
                    still_running = True
                    _logger.warning("Background worker %s did not finish before exit timeout", type(w).__name__)

        self.recorder.close()
        self.tray.hide()
        if not still_running:
            self.storage.close()
