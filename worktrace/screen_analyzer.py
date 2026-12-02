"""Optional periodic screen capture + Vision LLM semantic work analyzer."""

from __future__ import annotations

import base64
import io
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image

from .collector import WindowSnapshot
from .config import AppConfig, SCREENSHOT_DIR
from .logging_utils import ensure_secure_dir
from .privacy import redact_secrets
from .storage import Storage
from .summarizer import build_url_opener, extract_chat_content, normalize_chat_url


def compress_and_fingerprint(raw_png_bytes: bytes, max_width: int = 1280) -> Tuple[bytes, bytes]:
    """
    Convert PNG bytes to resized JPEG bytes (for low token & disk usage) and
    compute a 16x16 grayscale fingerprint for change detection.
    """
    img = Image.open(io.BytesIO(raw_png_bytes)).convert("RGB")
    w, h = img.size
    if w > max_width:
        new_h = max(1, int(h * (max_width / float(w))))
        img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=72, optimize=True)
    jpeg_bytes = buf.getvalue()

    thumb = img.convert("L").resize((16, 16), Image.Resampling.BILINEAR)
    fp = thumb.tobytes()
    return jpeg_bytes, fp


def fingerprint_diff_ratio(fp_a: Optional[bytes], fp_b: bytes) -> float:
    """Return normalized [0.0, 1.0] mean pixel difference between two 16x16 fingerprints."""
    if not fp_a or len(fp_a) != len(fp_b):
        return 1.0
    total = sum(abs(a - b) for a, b in zip(fp_a, fp_b))
    return total / (len(fp_b) * 255.0)


def call_vision_llm(
    base_url: str,
    api_key: str,
    model: str,
    jpeg_bytes: bytes,
    app_name: str,
    window_title: str,
    project_name: str = "",
    file_name: str = "",
    timeout: int = 45,
    proxy: str = "",
) -> str:
    """Send a compressed screenshot to an OpenAI-compatible multimodal endpoint."""
    url = normalize_chat_url(base_url)
    if not model.strip():
        raise ValueError("未配置视觉模型名称")

    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    safe_title = redact_secrets(window_title)
    ctx_parts = [f"应用：{app_name}", f"窗口标题：{safe_title}"]
    if project_name:
        ctx_parts.append(f"项目：{project_name}")
    if file_name:
        ctx_parts.append(f"文件：{file_name}")
    ctx_text = "；".join(ctx_parts)

    prompt = (
        f"请观察这张电脑工作截屏（上下文：{ctx_text}），用 1~2 句简洁具体的中文总结用户此刻正在做什么工作。\n"
        "重点说明：正在开发/修改什么具体功能、排查什么报错/问题、阅读什么主题的文档或论文、或者运行什么实验/仿真。\n"
        "禁止泛泛而谈（不要只说“正在使用VS Code写代码”），直接输出结论，不超过 80 字。"
    )

    payload = {
        "model": model.strip(),
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                    },
                ],
            }
        ],
        "temperature": 0.2,
        "max_tokens": 180,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "WorkTrace/1.1",
    }
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = build_url_opener(proxy)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        raise RuntimeError(f"视觉模型请求失败 (HTTP {e.code}): {err_body or e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接视觉模型服务: {e.reason}") from e

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"视觉模型返回了非 JSON 内容: {raw[:200]}") from e
    return extract_chat_content(parsed, raw, label="视觉模型")


class ScreenAnalyzer:
    """Coordinates deduplicated screenshot compression, Vision LLM call, and persistence."""

    def __init__(self, storage: Storage, config: AppConfig) -> None:
        self.storage = storage
        self.config = config
        self._last_fp: Optional[bytes] = None

    def analyze_png_bytes(
        self,
        raw_png_bytes: bytes,
        snapshot: Optional[WindowSnapshot],
        force: bool = False,
    ) -> Optional[str]:
        """
        Analyze screenshot bytes. Returns the extracted Chinese summary string, or None if skipped.
        """
        if snapshot and (snapshot.is_idle or snapshot.is_ignored) and not force:
            return None

        base_url, api_key, model = self.config.effective_vision_endpoint()
        if not base_url.strip() or not model.strip():
            raise ValueError("请先在设置中配置支持视觉理解的大模型（如 Gemini / GPT-4o / Qwen-VL / Ollama VL）")

        jpeg_bytes, fp = compress_and_fingerprint(raw_png_bytes)
        if not force and fingerprint_diff_ratio(self._last_fp, fp) < 0.025:
            return None
        self._last_fp = fp

        app_name = snapshot.app_name if snapshot else "桌面"
        window_title = snapshot.window_title if snapshot else ""
        project_name = snapshot.project_name if snapshot else ""
        file_name = snapshot.file_name if snapshot else ""

        image_path_str = ""
        saved_path: Optional[Path] = None
        if not self.config.vision_delete_after_analysis:
            ensure_secure_dir(SCREENSHOT_DIR)
            saved_path = SCREENSHOT_DIR / f"shot_{int(time.time())}.jpg"
            saved_path.write_bytes(jpeg_bytes)
            image_path_str = str(saved_path)

        summary = call_vision_llm(
            base_url=base_url,
            api_key=api_key,
            model=model,
            jpeg_bytes=jpeg_bytes,
            app_name=app_name,
            window_title=window_title,
            project_name=project_name,
            file_name=file_name,
            proxy=self.config.llm_proxy,
        )

        self.storage.insert_screen_insight(
            app_name=app_name,
            window_title=window_title,
            project_name=project_name,
            summary=summary,
            image_path=image_path_str,
        )
        return summary
