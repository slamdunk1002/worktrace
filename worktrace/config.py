"""Configuration management for WorkTrace."""

from __future__ import annotations

import copy
import json
import os
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List

from .logging_utils import ensure_secure_dir, get_logger

_logger = get_logger(__name__)


CONFIG_DIR = Path.home() / ".config" / "worktrace"
CONFIG_FILE = CONFIG_DIR / "config.json"
DATA_DIR = Path.home() / ".local" / "share" / "worktrace"
DB_FILE = DATA_DIR / "worktrace.db"
SCREENSHOT_DIR = DATA_DIR / "screenshots"
DEFAULT_EXPORT_DIR = Path.home() / "Documents" / "WorkTraceReports"
AUTOSTART_FILE = Path.home() / ".config" / "autostart" / "worktrace.desktop"


LLM_PRESETS: Dict[str, Dict[str, str]] = {
    "DeepSeek": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    "OpenAI": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
    "通义千问 (DashScope)": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
    },
    "Gemini (OpenAI 兼容)": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
    },
    "本地 Ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
    },
    "自定义 (OpenAI 兼容)": {
        "base_url": "",
        "model": "",
    },
}


@dataclass
class AppConfig:
    # Tracking settings
    poll_interval_sec: int = 5
    idle_threshold_sec: int = 300  # 5 minutes without input -> idle
    min_session_sec: int = 3
    auto_start_recording: bool = True
    close_to_tray: bool = True
    start_minimized: bool = False

    # Privacy filters
    ignored_apps: List[str] = field(
        default_factory=lambda: [
            "gnome-screensaver",
            "org.gnome.ScreenSaver",
            "gdm-password",
            "keepassxc",
            "bitwarden",
            "1password",
        ]
    )
    ignored_title_keywords: List[str] = field(
        default_factory=lambda: [
            "Incognito",
            "InPrivate",
            "无痕",
            "隐私浏览",
            "Private Browsing",
        ]
    )

    # Git & deep code tracking
    git_enabled: bool = True
    git_capture_diff: bool = True
    git_capture_uncommitted: bool = True
    git_scan_roots: List[str] = field(default_factory=lambda: [str(Path.home())])
    git_scan_depth: int = 3
    git_only_my_commits: bool = False
    git_author_filter: str = ""

    # Shell command history tracking
    shell_history_enabled: bool = True

    # Optional visual screen understanding (screenshot + Vision LLM)
    vision_enabled: bool = False
    vision_interval_min: int = 5
    vision_delete_after_analysis: bool = True
    vision_capture_active_window_only: bool = False
    vision_use_same_llm: bool = True
    vision_base_url: str = ""
    vision_api_key: str = ""
    vision_model: str = ""

    # LLM summary settings
    llm_enabled: bool = False
    llm_provider: str = "DeepSeek"
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_proxy: str = ""
    llm_temperature: float = 0.3
    llm_custom_prompt: str = ""

    # Auto report, export & retention
    auto_generate_reports: bool = True
    export_dir: str = str(DEFAULT_EXPORT_DIR)
    data_retention_days: int = 0

    # External integrations (Obsidian & IM Webhooks)
    obsidian_vault_dir: str = ""
    obsidian_daily_template: str = "Daily/{date}.md"
    obsidian_auto_sync: bool = False
    webhook_type: str = "飞书"
    webhook_url: str = ""
    webhook_auto_push: bool = False

    def clone(self) -> "AppConfig":
        """Return an isolated deep copy safe to pass to background worker threads."""
        return copy.deepcopy(self)

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> "AppConfig":
        if not path.exists():
            cfg = cls()
            cfg.save(path)
            return cfg
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("config root is not a JSON object")
            valid_fields = cls.__dataclass_fields__.keys()
            filtered = {k: v for k, v in raw.items() if k in valid_fields}
            return cls(**filtered)
        except Exception as exc:
            backup_path = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
            try:
                shutil.copy2(path, backup_path)
                try:
                    os.chmod(backup_path, 0o600)
                except OSError:
                    pass
                _logger.warning("Failed to load config %s (%s); backed up to %s", path, exc, backup_path)
            except OSError:
                _logger.warning("Failed to load config %s (%s); backup also failed", path, exc)
            return cls()

    def save(self, path: Path = CONFIG_FILE) -> None:
        ensure_secure_dir(path.parent)
        tmp_path = path.with_suffix(".json.tmp")
        payload = json.dumps(asdict(self), ensure_ascii=False, indent=2)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(str(tmp_path), flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)

    def effective_vision_endpoint(self) -> tuple[str, str, str]:
        """Return (base_url, api_key, model) for vision analysis."""
        if self.vision_use_same_llm:
            return self.llm_base_url, self.llm_api_key, self.llm_model
        return self.vision_base_url, self.vision_api_key, self.vision_model


def is_autostart_enabled() -> bool:
    return AUTOSTART_FILE.exists()


def set_autostart(enabled: bool, exec_path: str, icon_path: str) -> None:
    if enabled:
        AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=WorkTrace 工作迹\n"
            "Comment=后台自动记录工作活动并生成日报/周报/月报\n"
            f"Exec={exec_path} --minimized\n"
            f"Icon={icon_path}\n"
            "Terminal=false\n"
            "Categories=Utility;Office;\n"
            "X-GNOME-Autostart-enabled=true\n"
        )
        AUTOSTART_FILE.write_text(content, encoding="utf-8")
    else:
        if AUTOSTART_FILE.exists():
            AUTOSTART_FILE.unlink()
