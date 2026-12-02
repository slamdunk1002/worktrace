"""Settings tab with sticky footer bar, debounced auto-save, proxy support, and LLM connection test."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Optional

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..collector import is_wayland_session
from ..config import AppConfig, LLM_PRESETS, is_autostart_enabled, set_autostart
from ..integrations import WEBHOOK_TYPES, push_report_to_webhook
from ..summarizer import test_llm_connection
from ..wayland import (
    install_gnome_extension,
    is_gnome_extension_enabled,
    is_gnome_extension_installed,
    uninstall_gnome_extension,
)


class LlmTestWorker(QThread):
    result = pyqtSignal(bool, str)

    def __init__(self, base_url: str, api_key: str, model: str, proxy: str = "") -> None:
        super().__init__()
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.proxy = proxy

    def run(self) -> None:
        try:
            reply = test_llm_connection(self.base_url, self.api_key, self.model, proxy=self.proxy)
            self.result.emit(True, reply[:140])
        except Exception as e:
            self.result.emit(False, str(e))


class SettingsTab(QWidget):
    settings_saved = pyqtSignal()

    def __init__(
        self,
        config: AppConfig,
        exec_path: str,
        icon_path: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.exec_path = exec_path
        self.icon_path = icon_path
        self._test_worker: Optional[LlmTestWorker] = None
        self._loading = False
        self._dirty = False
        self._last_autostart_enabled = is_autostart_enabled()

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(500)
        self._autosave_timer.timeout.connect(self.save_silently)

        self._build_ui()
        self._load_values()
        self._connect_autosave_signals()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        lay = QVBoxLayout(container)
        lay.setContentsMargins(18, 16, 18, 18)
        lay.setSpacing(14)

        # ---- 1. LLM API Settings (Put right near top for easy access!) ----
        g_llm = QGroupBox("大模型智能总结配置（支持 DeepSeek / OpenAI / 通义千问 / Gemini / 本地 Ollama）")
        f_llm = QFormLayout(g_llm)
        f_llm.setSpacing(10)

        self.chk_llm_enabled = QCheckBox("启用大模型智能总结（基于代码 Diff、命令和笔记总结“做了什么功能/解决了什么问题”）")
        f_llm.addRow("", self.chk_llm_enabled)

        self.provider_combo = QComboBox()
        self.provider_combo.addItems(list(LLM_PRESETS.keys()))
        self.provider_combo.currentTextChanged.connect(self._on_provider_changed)
        f_llm.addRow("快捷预设：", self.provider_combo)

        self.base_url_edit = QLineEdit()
        self.base_url_edit.setPlaceholderText("例如：https://api.deepseek.com/v1 或 http://127.0.0.1:11434/v1")
        f_llm.addRow("API Base URL：", self.base_url_edit)

        key_row = QHBoxLayout()
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.api_key_edit.setPlaceholderText("sk-...（本地 Ollama 可留空）")
        self.show_key_btn = QPushButton("显示")
        self.show_key_btn.setCheckable(True)
        self.show_key_btn.toggled.connect(
            lambda checked: self.api_key_edit.setEchoMode(
                QLineEdit.Normal if checked else QLineEdit.Password
            )
        )
        key_row.addWidget(self.api_key_edit, 1)
        key_row.addWidget(self.show_key_btn)
        f_llm.addRow("API Key：", key_row)

        self.model_edit = QLineEdit()
        self.model_edit.setPlaceholderText("例如：deepseek-chat / gpt-4o-mini / gemini-2.5-flash / qwen2.5:7b")
        f_llm.addRow("模型名称：", self.model_edit)

        self.proxy_edit = QLineEdit()
        self.proxy_edit.setPlaceholderText("可选，直连请留空；访问 Gemini/OpenAI 需代理时填如 http://127.0.0.1:7890")
        f_llm.addRow("网络代理 (可选)：", self.proxy_edit)

        self.custom_prompt_edit = QLineEdit()
        self.custom_prompt_edit.setPlaceholderText("可选：例如“偏机器人算法研发风格，按项目分点，突出解决的 Bug 与实验指标”")
        f_llm.addRow("自定义总结风格：", self.custom_prompt_edit)

        self.temp_spin = QDoubleSpinBox()
        self.temp_spin.setRange(0.0, 2.0)
        self.temp_spin.setSingleStep(0.1)
        self.temp_spin.setDecimals(2)
        self.temp_spin.setToolTip("越低越严谨忠实，推荐 0.2 ~ 0.4")
        f_llm.addRow("生成温度 (Temperature)：", self.temp_spin)

        test_row = QHBoxLayout()
        self.test_llm_btn = QPushButton("🔌 测试大模型连接")
        self.test_llm_btn.clicked.connect(self._test_llm)
        self.test_llm_status = QLabel("")
        self.test_llm_status.setWordWrap(True)
        self.test_llm_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.test_llm_status.setStyleSheet("color: #64748B;")
        test_row.addWidget(self.test_llm_btn)
        test_row.addWidget(self.test_llm_status, 1)
        f_llm.addRow("", test_row)
        lay.addWidget(g_llm)

        # ---- 2. General & Tracking ----
        g_track = QGroupBox("基础运行与后台记录")
        f_track = QFormLayout(g_track)
        f_track.setSpacing(10)

        self.poll_spin = QSpinBox()
        self.poll_spin.setRange(2, 60)
        self.poll_spin.setSuffix(" 秒")
        f_track.addRow("窗口采样间隔：", self.poll_spin)

        self.idle_spin = QSpinBox()
        self.idle_spin.setRange(1, 60)
        self.idle_spin.setSuffix(" 分钟")
        f_track.addRow("无操作空闲阈值：", self.idle_spin)

        self.min_session_spin = QSpinBox()
        self.min_session_spin.setRange(0, 60)
        self.min_session_spin.setSuffix(" 秒")
        self.min_session_spin.setToolTip("低于该时长的短暂切窗在离开时将被过滤（0 表示不过滤）")
        f_track.addRow("最短有效会话时长：", self.min_session_spin)

        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(0, 3650)
        self.retention_spin.setSpecialValueText("永久保留")
        self.retention_spin.setSuffix(" 天")
        self.retention_spin.setToolTip("定期清理早于该天数的原始流水记录（工作总结与笔记永久保留）")
        f_track.addRow("原始数据保留天数：", self.retention_spin)

        self.chk_auto_record = QCheckBox("打开软件时自动开始后台记录")
        self.chk_start_minimized = QCheckBox("启动后直接最小化到系统托盘（不弹出主窗口）")
        self.chk_close_tray = QCheckBox("点击关闭按钮时最小化到 Ubuntu 顶部托盘（继续后台记录）")
        self.chk_autostart = QCheckBox("Ubuntu 开机登录时自动后台启动 WorkTrace")
        self.chk_auto_reports = QCheckBox("自动补全缺失的昨日日报 / 上周周报 / 上月月报")
        f_track.addRow("", self.chk_auto_record)
        f_track.addRow("", self.chk_start_minimized)
        f_track.addRow("", self.chk_close_tray)
        f_track.addRow("", self.chk_autostart)
        f_track.addRow("", self.chk_auto_reports)

        exp_row = QHBoxLayout()
        self.export_dir_edit = QLineEdit()
        exp_btn = QPushButton("浏览...")
        exp_btn.clicked.connect(self._browse_export_dir)
        exp_row.addWidget(self.export_dir_edit, 1)
        exp_row.addWidget(exp_btn)
        f_track.addRow("默认报告导出目录：", exp_row)

        wl_row = QHBoxLayout()
        self.wayland_ext_status = QLabel("")
        self.wayland_ext_status.setWordWrap(True)
        self.wayland_ext_btn = QPushButton("")
        self.wayland_ext_btn.clicked.connect(self._toggle_gnome_extension)
        wl_row.addWidget(self.wayland_ext_status, 1)
        wl_row.addWidget(self.wayland_ext_btn)
        f_track.addRow("GNOME Wayland 窗口采集：", wl_row)
        self._refresh_wayland_ext_status()
        lay.addWidget(g_track)

        # ---- 3. Deep Work Perception: Git Diff + Uncommitted + Shell History ----
        g_git = QGroupBox("深度工作内容感知（代码 Diff · 未提交改动 · 终端命令）")
        v_git = QVBoxLayout(g_git)
        v_git.setSpacing(8)

        self.chk_git_enabled = QCheckBox("自动扫描本地 Git 仓库")
        self.chk_git_diff = QCheckBox("提取每次 Git 提交的修改文件与函数级代码 Diff 摘要")
        self.chk_git_uncommitted = QCheckBox("定时记录未提交的工作区代码改动快照（没 commit 也知道改了哪些代码）")
        self.chk_shell_enabled = QCheckBox("增量采集终端关键命令（自动过滤敏感密钥与 ls/cd 噪音）")
        v_git.addWidget(self.chk_git_enabled)
        v_git.addWidget(self.chk_git_diff)
        v_git.addWidget(self.chk_git_uncommitted)
        v_git.addWidget(self.chk_shell_enabled)

        self.git_roots_list = QListWidget()
        self.git_roots_list.setMaximumHeight(88)
        v_git.addWidget(self.git_roots_list)

        git_btns = QHBoxLayout()
        add_dir_btn = QPushButton("＋ 添加代码扫描目录")
        add_dir_btn.clicked.connect(self._add_git_dir)
        rm_dir_btn = QPushButton("－ 移除选中目录")
        rm_dir_btn.clicked.connect(self._remove_git_dir)
        git_btns.addWidget(add_dir_btn)
        git_btns.addWidget(rm_dir_btn)
        git_btns.addStretch(1)
        v_git.addLayout(git_btns)

        git_opts = QFormLayout()
        self.git_depth_spin = QSpinBox()
        self.git_depth_spin.setRange(1, 6)
        git_opts.addRow("目录扫描最大深度：", self.git_depth_spin)

        self.chk_git_only_mine = QCheckBox("仅统计我自己的 Git 提交")
        git_opts.addRow("", self.chk_git_only_mine)

        self.git_author_edit = QLineEdit()
        self.git_author_edit.setPlaceholderText("留空则自动读取 git config --global user.email / user.name")
        git_opts.addRow("提交作者过滤：", self.git_author_edit)
        v_git.addLayout(git_opts)
        lay.addWidget(g_git)

        # ---- 4. Optional Vision Screen Understanding ----
        g_vis = QGroupBox("可选：定时屏幕视觉理解（看懂浏览器文档 / 报错界面 / 仿真软件等非代码工作）")
        f_vis = QFormLayout(g_vis)
        f_vis.setSpacing(8)

        self.chk_vision_enabled = QCheckBox("启用定时截屏 + 多模态视觉模型语义提炼（画面无变化或命中隐私规则自动跳过）")
        f_vis.addRow("", self.chk_vision_enabled)

        self.vision_interval_spin = QSpinBox()
        self.vision_interval_spin.setRange(1, 60)
        self.vision_interval_spin.setSuffix(" 分钟")
        f_vis.addRow("截屏分析间隔：", self.vision_interval_spin)

        self.chk_vision_delete = QCheckBox("分析完成后立即删除截屏原图，仅保留文字摘要（推荐，省空间且保护隐私）")
        f_vis.addRow("", self.chk_vision_delete)

        self.chk_vision_active_window = QCheckBox("仅截取当前活动窗口（避免将分屏或后台敏感窗口截入图片）")
        f_vis.addRow("", self.chk_vision_active_window)

        self.chk_vision_same = QCheckBox("复用上方主大模型接口（要求该模型支持图片输入，如 Gemini / GPT-4o / Qwen-VL / Ollama VL）")
        self.chk_vision_same.toggled.connect(self._toggle_vision_custom_fields)
        f_vis.addRow("", self.chk_vision_same)

        self.vision_url_edit = QLineEdit()
        self.vision_url_edit.setPlaceholderText("独立视觉模型 Base URL（例如本地 Ollama: http://127.0.0.1:11434/v1）")
        self.vision_key_edit = QLineEdit()
        self.vision_key_edit.setEchoMode(QLineEdit.Password)
        self.vision_key_edit.setPlaceholderText("独立视觉模型 API Key（本地 Ollama 留空）")
        self.vision_model_edit = QLineEdit()
        self.vision_model_edit.setPlaceholderText("例如：gemini-2.5-flash / gpt-4o-mini / qwen-vl-plus / qwen2.5vl:7b")
        f_vis.addRow("视觉 Base URL：", self.vision_url_edit)
        f_vis.addRow("视觉 API Key：", self.vision_key_edit)
        f_vis.addRow("视觉模型名称：", self.vision_model_edit)
        lay.addWidget(g_vis)

        # ---- 5. Privacy Filters ----
        g_priv = QGroupBox("隐私过滤规则（命中的窗口不记录、也不截屏）")
        f_priv = QFormLayout(g_priv)
        f_priv.setSpacing(8)

        self.ignored_apps_edit = QPlainTextEdit()
        self.ignored_apps_edit.setMaximumHeight(72)
        self.ignored_apps_edit.setPlaceholderText("每行一个应用名或进程关键词，如 keepassxc")
        f_priv.addRow("忽略的应用：", self.ignored_apps_edit)

        self.ignored_kw_edit = QPlainTextEdit()
        self.ignored_kw_edit.setMaximumHeight(72)
        self.ignored_kw_edit.setPlaceholderText("每行一个窗口标题关键词，如 无痕、Incognito")
        f_priv.addRow("忽略的标题关键词：", self.ignored_kw_edit)
        lay.addWidget(g_priv)

        # ---- 6. External Integrations & MCP Server ----
        g_ext = QGroupBox("外部集成与 MCP 服务（Obsidian · 飞书/钉钉/企微 · AI Agent MCP）")
        f_ext = QFormLayout(g_ext)
        f_ext.setSpacing(8)

        obs_row = QHBoxLayout()
        self.obsidian_dir_edit = QLineEdit()
        self.obsidian_dir_edit.setPlaceholderText("选择 Obsidian Vault 根目录（留空则不启用）")
        obs_btn = QPushButton("浏览...")
        obs_btn.clicked.connect(self._browse_obsidian_dir)
        obs_row.addWidget(self.obsidian_dir_edit, 1)
        obs_row.addWidget(obs_btn)
        f_ext.addRow("Obsidian Vault 目录：", obs_row)

        self.obsidian_tpl_edit = QLineEdit()
        self.obsidian_tpl_edit.setPlaceholderText("Daily/{date}.md")
        f_ext.addRow("Obsidian 笔记路径模板：", self.obsidian_tpl_edit)

        self.chk_obsidian_auto = QCheckBox("自动生成日报/周报后自动写入 Obsidian 笔记")
        f_ext.addRow("", self.chk_obsidian_auto)

        self.webhook_type_combo = QComboBox()
        self.webhook_type_combo.addItems(list(WEBHOOK_TYPES))
        f_ext.addRow("IM 机器人类型：", self.webhook_type_combo)

        wh_row = QHBoxLayout()
        self.webhook_url_edit = QLineEdit()
        self.webhook_url_edit.setPlaceholderText("https://open.feishu.cn/open-apis/bot/v2/hook/...")
        self.webhook_test_btn = QPushButton("发送测试")
        self.webhook_test_btn.clicked.connect(self._test_webhook)
        wh_row.addWidget(self.webhook_url_edit, 1)
        wh_row.addWidget(self.webhook_test_btn)
        f_ext.addRow("Webhook URL：", wh_row)

        self.chk_webhook_auto = QCheckBox("自动补全报告后自动推送到 IM 群机器人")
        f_ext.addRow("", self.chk_webhook_auto)

        mcp_row = QHBoxLayout()
        repo_root = str(Path(self.exec_path).resolve().parent)
        self._mcp_snippet = (
            '{\n'
            '  "mcpServers": {\n'
            '    "worktrace": {\n'
            '      "command": "/usr/bin/python3",\n'
            '      "args": ["-m", "worktrace.mcp_server"],\n'
            f'      "env": {{"PYTHONPATH": "{repo_root}"}}\n'
            '    }\n'
            '  }\n'
            '}'
        )
        self.mcp_preview = QLabel(f"<code>python3 -m worktrace.mcp_server</code>（只读 stdio MCP，支持 Claude/Cursor/Antigravity）")
        self.mcp_preview.setWordWrap(True)
        self.mcp_copy_btn = QPushButton("📋 复制 MCP 配置 JSON")
        self.mcp_copy_btn.clicked.connect(self._copy_mcp_config)
        mcp_row.addWidget(self.mcp_preview, 1)
        mcp_row.addWidget(self.mcp_copy_btn)
        f_ext.addRow("本地 MCP Server：", mcp_row)
        lay.addWidget(g_ext)

        scroll.setWidget(container)
        outer.addWidget(scroll, 1)

        # ---- Sticky Bottom Save Bar (Always Visible!) ----
        footer = QFrame()
        footer.setStyleSheet("QFrame { background-color: #FFFFFF; border-top: 1px solid #E2E8F0; }")
        save_row = QHBoxLayout(footer)
        save_row.setContentsMargins(18, 10, 18, 10)
        self.save_hint = QLabel("修改后将自动保存至 ~/.config/worktrace/config.json")
        self.save_hint.setStyleSheet("color: #64748B; font-size: 12px; border: none;")
        self.save_btn = QPushButton("💾 立即保存所有设置")
        self.save_btn.setObjectName("PrimaryButton")
        self.save_btn.setMinimumHeight(34)
        self.save_btn.clicked.connect(self._save_with_dialog)
        save_row.addWidget(self.save_hint, 1)
        save_row.addWidget(self.save_btn)
        outer.addWidget(footer)

    def _toggle_vision_custom_fields(self, use_same: bool) -> None:
        self.vision_url_edit.setEnabled(not use_same)
        self.vision_key_edit.setEnabled(not use_same)
        self.vision_model_edit.setEnabled(not use_same)

    def _load_values(self) -> None:
        self._loading = True
        try:
            self.poll_spin.setValue(max(2, int(self.config.poll_interval_sec)))
            self.idle_spin.setValue(max(1, int(self.config.idle_threshold_sec // 60)))
            self.min_session_spin.setValue(max(0, int(self.config.min_session_sec)))
            self.retention_spin.setValue(max(0, int(self.config.data_retention_days)))
            self.chk_auto_record.setChecked(self.config.auto_start_recording)
            self.chk_start_minimized.setChecked(self.config.start_minimized)
            self.chk_close_tray.setChecked(self.config.close_to_tray)
            self._last_autostart_enabled = is_autostart_enabled()
            self.chk_autostart.setChecked(self._last_autostart_enabled)
            self.chk_auto_reports.setChecked(self.config.auto_generate_reports)
            self.export_dir_edit.setText(self.config.export_dir)

            self.chk_git_enabled.setChecked(self.config.git_enabled)
            self.chk_git_diff.setChecked(self.config.git_capture_diff)
            self.chk_git_uncommitted.setChecked(self.config.git_capture_uncommitted)
            self.chk_shell_enabled.setChecked(self.config.shell_history_enabled)
            self.git_roots_list.clear()
            for r in self.config.git_scan_roots:
                self.git_roots_list.addItem(r)
            self.git_depth_spin.setValue(self.config.git_scan_depth)
            self.chk_git_only_mine.setChecked(self.config.git_only_my_commits)
            self.git_author_edit.setText(self.config.git_author_filter)

            self.chk_llm_enabled.setChecked(self.config.llm_enabled)
            idx = self.provider_combo.findText(self.config.llm_provider)
            if idx >= 0:
                self.provider_combo.blockSignals(True)
                self.provider_combo.setCurrentIndex(idx)
                self.provider_combo.blockSignals(False)
            self.base_url_edit.setText(self.config.llm_base_url)
            self.api_key_edit.setText(self.config.llm_api_key)
            self.model_edit.setText(self.config.llm_model)
            self.proxy_edit.setText(self.config.llm_proxy)
            self.custom_prompt_edit.setText(self.config.llm_custom_prompt)
            self.temp_spin.setValue(float(self.config.llm_temperature))

            self.chk_vision_enabled.setChecked(self.config.vision_enabled)
            self.vision_interval_spin.setValue(max(1, int(self.config.vision_interval_min)))
            self.chk_vision_delete.setChecked(self.config.vision_delete_after_analysis)
            self.chk_vision_active_window.setChecked(self.config.vision_capture_active_window_only)
            self.chk_vision_same.setChecked(self.config.vision_use_same_llm)
            self.vision_url_edit.setText(self.config.vision_base_url)
            self.vision_key_edit.setText(self.config.vision_api_key)
            self.vision_model_edit.setText(self.config.vision_model)
            self._toggle_vision_custom_fields(self.config.vision_use_same_llm)

            self.ignored_apps_edit.setPlainText("\n".join(self.config.ignored_apps))
            self.ignored_kw_edit.setPlainText("\n".join(self.config.ignored_title_keywords))

            self.obsidian_dir_edit.setText(self.config.obsidian_vault_dir)
            self.obsidian_tpl_edit.setText(self.config.obsidian_daily_template)
            self.chk_obsidian_auto.setChecked(self.config.obsidian_auto_sync)
            wh_idx = self.webhook_type_combo.findText(self.config.webhook_type)
            if wh_idx >= 0:
                self.webhook_type_combo.blockSignals(True)
                self.webhook_type_combo.setCurrentIndex(wh_idx)
                self.webhook_type_combo.blockSignals(False)
            self.webhook_url_edit.setText(self.config.webhook_url)
            self.chk_webhook_auto.setChecked(self.config.webhook_auto_push)
        finally:
            self._loading = False
            self._dirty = False

    def _connect_autosave_signals(self) -> None:
        for spin in (
            self.poll_spin,
            self.idle_spin,
            self.min_session_spin,
            self.retention_spin,
            self.git_depth_spin,
            self.vision_interval_spin,
            self.temp_spin,
        ):
            spin.valueChanged.connect(self._schedule_autosave)
        for chk in (
            self.chk_auto_record,
            self.chk_start_minimized,
            self.chk_close_tray,
            self.chk_autostart,
            self.chk_auto_reports,
            self.chk_git_enabled,
            self.chk_git_diff,
            self.chk_git_uncommitted,
            self.chk_shell_enabled,
            self.chk_git_only_mine,
            self.chk_llm_enabled,
            self.chk_vision_enabled,
            self.chk_vision_delete,
            self.chk_vision_active_window,
            self.chk_vision_same,
            self.chk_obsidian_auto,
            self.chk_webhook_auto,
        ):
            chk.toggled.connect(self._schedule_autosave)
        for le in (
            self.export_dir_edit,
            self.base_url_edit,
            self.api_key_edit,
            self.model_edit,
            self.proxy_edit,
            self.custom_prompt_edit,
            self.git_author_edit,
            self.vision_url_edit,
            self.vision_key_edit,
            self.vision_model_edit,
            self.obsidian_dir_edit,
            self.obsidian_tpl_edit,
            self.webhook_url_edit,
        ):
            le.textChanged.connect(self._schedule_autosave)
        self.webhook_type_combo.currentTextChanged.connect(self._schedule_autosave)
        self.ignored_apps_edit.textChanged.connect(self._schedule_autosave)
        self.ignored_kw_edit.textChanged.connect(self._schedule_autosave)

    def _schedule_autosave(self, *_args) -> None:
        if self._loading:
            return
        self._dirty = True
        self.save_hint.setText("⏳ 检测到修改，正在自动保存...")
        self._autosave_timer.start()

    def _on_provider_changed(self, name: str) -> None:
        preset = LLM_PRESETS.get(name)
        if preset:
            if preset["base_url"]:
                self.base_url_edit.setText(preset["base_url"])
            if preset["model"]:
                self.model_edit.setText(preset["model"])
        self._schedule_autosave()

    def _browse_export_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择默认报告导出目录", self.export_dir_edit.text())
        if d:
            self.export_dir_edit.setText(d)

    def _browse_obsidian_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择 Obsidian Vault 根目录", self.obsidian_dir_edit.text() or str(Path.home()))
        if d:
            self.obsidian_dir_edit.setText(d)

    def _refresh_wayland_ext_status(self) -> None:
        installed = is_gnome_extension_installed()
        enabled = is_gnome_extension_enabled()
        sess = "Wayland" if is_wayland_session() else "X11/Xorg"
        if installed and enabled:
            self.wayland_ext_status.setText(f"✅ 已安装并启用（当前会话：{sess}）")
            self.wayland_ext_btn.setText("卸载 GNOME 扩展")
        elif installed:
            self.wayland_ext_status.setText(f"⚠️ 已安装但未激活（当前会话：{sess}，重登桌面后生效）")
            self.wayland_ext_btn.setText("卸载 GNOME 扩展")
        else:
            self.wayland_ext_status.setText(f"未安装（当前会话：{sess}；Wayland 下建议开启以采集前台窗口）")
            self.wayland_ext_btn.setText("⚡ 一键安装并开启扩展")

    def _toggle_gnome_extension(self) -> None:
        if is_gnome_extension_installed():
            ok, msg = uninstall_gnome_extension()
        else:
            ok, msg = install_gnome_extension(enable=True)
        self._refresh_wayland_ext_status()
        if ok:
            QMessageBox.information(self, "GNOME Wayland 扩展", msg)
        else:
            QMessageBox.warning(self, "GNOME Wayland 扩展", msg)

    def _test_webhook(self) -> None:
        self.save_silently()
        try:
            push_report_to_webhook(
                self.webhook_type_combo.currentText(),
                self.webhook_url_edit.text(),
                "WorkTrace Webhook 测试",
                "### WorkTrace 工作迹\n- 连接测试成功！后续日报/周报可一键推送到本群。",
                proxy=self.proxy_edit.text(),
            )
            QMessageBox.information(self, "测试成功", "测试消息已发送，请检查群聊是否收到。")
        except Exception as exc:
            QMessageBox.warning(self, "测试失败", str(exc))

    def _copy_mcp_config(self) -> None:
        QApplication.clipboard().setText(self._mcp_snippet)
        QMessageBox.information(self, "已复制", "已将 WorkTrace 只读 MCP Server 配置复制到剪贴板。")

    def _add_git_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择包含 Git 项目的目录", str(Path.home()))
        if not d:
            return
        existing = [self.git_roots_list.item(i).text() for i in range(self.git_roots_list.count())]
        if d not in existing:
            self.git_roots_list.addItem(d)
            self._schedule_autosave()

    def _remove_git_dir(self) -> None:
        row = self.git_roots_list.currentRow()
        if row >= 0:
            self.git_roots_list.takeItem(row)
            self._schedule_autosave()

    def _test_llm(self) -> None:
        if self._test_worker and self._test_worker.isRunning():
            return
        # Persist current edits first so tested credentials are never lost
        self.save_silently()

        url = self.base_url_edit.text().strip()
        key = self.api_key_edit.text().strip()
        model = self.model_edit.text().strip()
        proxy = self.proxy_edit.text().strip()

        self.test_llm_btn.setEnabled(False)
        self.test_llm_status.setText("正在连接...")
        self.test_llm_status.setStyleSheet("color: #475569;")

        self._test_worker = LlmTestWorker(url, key, model, proxy=proxy)
        self._test_worker.result.connect(self._on_test_done)
        self._test_worker.start()

    def _on_test_done(self, ok: bool, msg: str) -> None:
        self.test_llm_btn.setEnabled(True)
        if ok:
            if not self.chk_llm_enabled.isChecked():
                self.chk_llm_enabled.setChecked(True)
            self.save_silently()
            self.test_llm_status.setText(f"✅ 连接成功（已自动启用并保存）：{msg}")
            self.test_llm_status.setStyleSheet("color: #15803D; font-weight: 600;")
        else:
            self.test_llm_status.setText(f"❌ 连接失败：{msg}")
            self.test_llm_status.setStyleSheet("color: #B91C1C;")

    def _apply_and_persist(self, force_autostart: bool = False) -> Optional[str]:
        self._autosave_timer.stop()
        self.config.poll_interval_sec = self.poll_spin.value()
        self.config.idle_threshold_sec = self.idle_spin.value() * 60
        self.config.min_session_sec = self.min_session_spin.value()
        self.config.data_retention_days = self.retention_spin.value()
        self.config.auto_start_recording = self.chk_auto_record.isChecked()
        self.config.start_minimized = self.chk_start_minimized.isChecked()
        self.config.close_to_tray = self.chk_close_tray.isChecked()
        self.config.auto_generate_reports = self.chk_auto_reports.isChecked()
        self.config.export_dir = self.export_dir_edit.text().strip() or self.config.export_dir

        self.config.git_enabled = self.chk_git_enabled.isChecked()
        self.config.git_capture_diff = self.chk_git_diff.isChecked()
        self.config.git_capture_uncommitted = self.chk_git_uncommitted.isChecked()
        self.config.shell_history_enabled = self.chk_shell_enabled.isChecked()
        self.config.git_scan_roots = [
            self.git_roots_list.item(i).text() for i in range(self.git_roots_list.count())
        ]
        self.config.git_scan_depth = self.git_depth_spin.value()
        self.config.git_only_my_commits = self.chk_git_only_mine.isChecked()
        self.config.git_author_filter = self.git_author_edit.text().strip()

        self.config.llm_enabled = self.chk_llm_enabled.isChecked()
        self.config.llm_provider = self.provider_combo.currentText()
        self.config.llm_base_url = self.base_url_edit.text().strip()
        self.config.llm_api_key = self.api_key_edit.text().strip()
        self.config.llm_model = self.model_edit.text().strip()
        self.config.llm_proxy = self.proxy_edit.text().strip()
        self.config.llm_custom_prompt = self.custom_prompt_edit.text().strip()
        self.config.llm_temperature = float(self.temp_spin.value())

        self.config.vision_enabled = self.chk_vision_enabled.isChecked()
        self.config.vision_interval_min = self.vision_interval_spin.value()
        self.config.vision_delete_after_analysis = self.chk_vision_delete.isChecked()
        self.config.vision_capture_active_window_only = self.chk_vision_active_window.isChecked()
        self.config.vision_use_same_llm = self.chk_vision_same.isChecked()
        self.config.vision_base_url = self.vision_url_edit.text().strip()
        self.config.vision_api_key = self.vision_key_edit.text().strip()
        self.config.vision_model = self.vision_model_edit.text().strip()

        self.config.ignored_apps = [
            s.strip() for s in self.ignored_apps_edit.toPlainText().splitlines() if s.strip()
        ]
        self.config.ignored_title_keywords = [
            s.strip() for s in self.ignored_kw_edit.toPlainText().splitlines() if s.strip()
        ]

        self.config.obsidian_vault_dir = self.obsidian_dir_edit.text().strip()
        self.config.obsidian_daily_template = self.obsidian_tpl_edit.text().strip() or "Daily/{date}.md"
        self.config.obsidian_auto_sync = self.chk_obsidian_auto.isChecked()
        self.config.webhook_type = self.webhook_type_combo.currentText()
        self.config.webhook_url = self.webhook_url_edit.text().strip()
        self.config.webhook_auto_push = self.chk_webhook_auto.isChecked()

        self.config.save()
        self._dirty = False

        autostart_err = None
        want_autostart = self.chk_autostart.isChecked()
        if force_autostart or want_autostart != self._last_autostart_enabled:
            try:
                set_autostart(want_autostart, self.exec_path, self.icon_path)
                self._last_autostart_enabled = want_autostart
            except Exception as e:
                autostart_err = str(e)

        now_str = dt.datetime.now().strftime("%H:%M:%S")
        self.save_hint.setText(f"✅ 已保存至 ~/.config/worktrace/config.json（{now_str}）")
        self.save_hint.setStyleSheet("color: #166534; font-size: 12px; border: none;")
        self.settings_saved.emit()
        return autostart_err

    def save_silently(self) -> None:
        """Persist settings without showing a modal popup (used by auto-save, tab switch, and exit)."""
        if self._loading:
            return
        self._apply_and_persist(force_autostart=False)

    def _save_with_dialog(self) -> None:
        autostart_err = self._apply_and_persist(force_autostart=True)
        if autostart_err:
            QMessageBox.warning(self, "开机自启设置提示", f"配置已保存，但写入开机自启文件失败：\n{autostart_err}")
        else:
            QMessageBox.information(self, "保存成功", "所有设置已保存至本地配置文件并立即生效。")
