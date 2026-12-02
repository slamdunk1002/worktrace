"""Automated tests for WorkTrace v1.1 core modules, deep work perception, and PyQt5 UI."""

from __future__ import annotations

import datetime as dt
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from worktrace.collector import ActivityRecorder, classify_app, extract_window_context, parse_xprop_output
from worktrace.config import AppConfig
from worktrace.git_scanner import discover_git_repos, sync_git_commits
from worktrace.scheduler import auto_generate_missing_reports
from worktrace.screen_analyzer import ScreenAnalyzer, compress_and_fingerprint, fingerprint_diff_ratio
from worktrace.shell_tracker import (
    categorize_command,
    import_recent_history,
    install_shell_hook,
    is_noise_command,
    is_sensitive_command,
    is_shell_hook_installed,
    sync_shell_history,
    uninstall_shell_hook,
)
from worktrace.storage import Storage
from worktrace.summarizer import (
    _build_llm_prompt,
    collect_period_data,
    generate_summary,
    make_daily_period,
    make_monthly_period,
    make_weekly_period,
    normalize_chat_url,
)


class TestWorkTraceCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test.db"
        self.storage = Storage(self.db_path)
        self.config = AppConfig(
            poll_interval_sec=5,
            idle_threshold_sec=300,
            git_scan_roots=[str(self.tmp)],
            auto_generate_reports=True,
        )

    def tearDown(self) -> None:
        self.storage.close()
        self.tmpdir.cleanup()

    def test_xprop_parsing_classification_and_context_extraction(self) -> None:
        sample = (
            'WM_CLASS(STRING) = "code", "Code"\n'
            '_NET_WM_NAME(UTF8_STRING) = "● collector.py - ros2_lcm_bridge - Visual Studio Code"\n'
            '_NET_WM_PID(CARDINAL) = 12345\n'
        )
        cls, title, pid = parse_xprop_output(sample)
        self.assertEqual(cls, "Code")
        self.assertEqual(pid, 12345)

        app_name, cat = classify_app(cls, title)
        self.assertEqual(app_name, "VS Code")
        self.assertEqual(cat, "编程开发")

        proj, fname = extract_window_context(app_name, cls, title)
        self.assertEqual(proj, "ros2_lcm_bridge")
        self.assertEqual(fname, "collector.py")

        t_proj, _ = extract_window_context("终端", "gnome-terminal-server", "ted@ted: ~/ros2_ws/ros2_lcm_bridge")
        self.assertEqual(t_proj, "ros2_lcm_bridge")

        g_proj, _ = extract_window_context("Google Chrome", "google-chrome", "Fix crash · openai/demo-repo - Google Chrome")
        self.assertEqual(g_proj, "openai/demo-repo")

    def test_recorder_merges_sessions_and_respects_privacy_and_idle(self) -> None:
        rec = ActivityRecorder(self.storage, self.config)
        base_ts = 1700000000.0

        with mock.patch.object(rec.idle_detector, "get_idle_seconds", return_value=0.0), mock.patch(
            "worktrace.collector.get_active_window_x11",
            return_value=("Code", "motion_ctrl.py - BeyondMimic - Visual Studio Code", 100),
        ):
            rec.poll_once(now=base_ts)
            rec.poll_once(now=base_ts + 5)
            rec.poll_once(now=base_ts + 10)

        rows = self.storage.get_activities(base_ts - 20, base_ts + 20)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].project_name, "BeyondMimic")
        self.assertEqual(rows[0].file_name, "motion_ctrl.py")
        self.assertGreaterEqual(rows[0].duration_sec, 10.0)

        with mock.patch.object(rec.idle_detector, "get_idle_seconds", return_value=0.0), mock.patch(
            "worktrace.collector.get_active_window_x11",
            return_value=("google-chrome", "Secret - Incognito", 101),
        ):
            snap = rec.poll_once(now=base_ts + 15)
            self.assertTrue(snap.is_ignored)

        with mock.patch.object(rec.idle_detector, "get_idle_seconds", return_value=400.0):
            snap = rec.poll_once(now=base_ts + 20)
            self.assertTrue(snap.is_idle)

    def test_git_commit_diff_and_uncommitted_snapshot(self) -> None:
        repo = self.tmp / "demo_repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)

        src = repo / "controller.py"
        src.write_text("def compute_torque(q):\n    return q * 2.0\n", encoding="utf-8")
        subprocess.run(["git", "add", "controller.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "feat: implement torque controller"], cwd=repo, check=True, stdout=subprocess.DEVNULL)

        # Now make an UNCOMMITTED edit (simulating ongoing VS Code work without commit)
        src.write_text("def compute_torque(q, kp=1.5):\n    return max(-10.0, min(10.0, q * kp))\n", encoding="utf-8")
        (repo / "new_helper.py").write_text("# helper\n", encoding="utf-8")

        repos = discover_git_repos([str(self.tmp)], max_depth=2)
        self.assertEqual(len(repos), 1)

        res = sync_git_commits(self.storage, self.config, lookback_days=7)
        self.assertEqual(res["repos"], 1)
        self.assertEqual(res["new_commits"], 1)
        self.assertEqual(res["new_snapshots"], 1)

        # Second sync with no new edits should deduplicate snapshot
        res2 = sync_git_commits(self.storage, self.config, lookback_days=7)
        self.assertEqual(res2["new_snapshots"], 0)

        now = time.time()
        commits = self.storage.get_git_commits(now - 3600, now + 3600)
        self.assertEqual(len(commits), 1)
        self.assertIn("controller.py", commits[0].changed_files)
        self.assertIn("compute_torque", commits[0].diff_summary)

        snaps = self.storage.get_code_snapshots(now - 3600, now + 3600)
        self.assertEqual(len(snaps), 1)
        self.assertIn("controller.py", snaps[0].changed_files)
        self.assertIn("new_helper.py", snaps[0].changed_files)
        self.assertIn("kp=1.5", snaps[0].diff_summary)

    def test_shell_history_incremental_filtering_and_redaction(self) -> None:
        self.assertTrue(is_noise_command("ls -la"))
        self.assertFalse(is_noise_command("colcon build --symlink-install"))
        self.assertTrue(is_sensitive_command("export OPENAI_API_KEY=sk-1234567890abcdef123456"))
        self.assertEqual(categorize_command("colcon build --packages-select bridge"), "编译构建")
        self.assertEqual(categorize_command("pytest tests/test_core.py"), "运行调试")

        hist = self.tmp / ".bash_history"
        hist.write_text("old_ancient_command --foo\n", encoding="utf-8")

        # First call initializes anchor without importing ancient commands
        added0 = sync_shell_history(
            self.storage, self.config, history_files=[("bash", hist)], events_file=self.tmp / "none.tsv", scan_procs=False
        )
        self.assertEqual(added0, 0)

        # Append new commands (mix of noise, secret, and real work)
        with hist.open("a", encoding="utf-8") as f:
            f.write("ls\n")
            f.write("export API_KEY=sk-secret1234567890abcd\n")
            f.write("colcon build --symlink-install\n")
            f.write("python3 train.py --task dance\n")

        added1 = sync_shell_history(
            self.storage, self.config, history_files=[("bash", hist)], events_file=self.tmp / "none.tsv", scan_procs=False
        )
        self.assertEqual(added1, 2)

        # Test real-time hook TSV ingestion with CWD
        events = self.tmp / "shell_events.tsv"
        now = time.time()
        events.write_text(
            f"{int(now)}\t/home/ted/ros2_ws\tros2 launch bridge start.launch.py\n"
            f"{int(now)}\t/home/ted\tls -la\n",
            encoding="utf-8",
        )
        added_rt = sync_shell_history(
            self.storage, self.config, history_files=[("bash", hist)], events_file=events, scan_procs=False
        )
        self.assertEqual(added_rt, 1)

        cmds = self.storage.get_shell_commands(now - 300, now + 300)
        cmd_texts = [c.command for c in cmds]
        self.assertIn("colcon build --symlink-install", cmd_texts)
        self.assertIn("python3 train.py --task dance", cmd_texts)
        self.assertIn("ros2 launch bridge start.launch.py", cmd_texts)
        self.assertNotIn("ls", cmd_texts)
        self.assertTrue(all("secret" not in t for t in cmd_texts))
        rt_rec = [c for c in cmds if "ros2 launch" in c.command][0]
        self.assertEqual(rt_rec.cwd, "/home/ted/ros2_ws")

        # Test explicit import_recent_history + dedup
        hist2 = self.tmp / ".bash_history2"
        hist2.write_text("cmake --build build\ncmake --build build\npytest -q\n", encoding="utf-8")
        imp = import_recent_history(self.storage, limit=10, history_files=[("bash", hist2)])
        self.assertEqual(imp, 2)
        imp_again = import_recent_history(self.storage, limit=10, history_files=[("bash", hist2)])
        self.assertEqual(imp_again, 0)

        # Test hook install & uninstall idempotency on temp bashrc
        fake_bashrc = self.tmp / ".bashrc"
        fake_bashrc.write_text("# user bashrc\nexport FOO=1\n", encoding="utf-8")
        self.assertFalse(is_shell_hook_installed(bashrc=fake_bashrc, zshrc=self.tmp / ".zshrc"))
        install_shell_hook(bashrc=fake_bashrc, zshrc=self.tmp / ".zshrc")
        self.assertTrue(is_shell_hook_installed(bashrc=fake_bashrc, zshrc=self.tmp / ".zshrc"))
        uninstall_shell_hook(bashrc=fake_bashrc, zshrc=self.tmp / ".zshrc")
        self.assertFalse(is_shell_hook_installed(bashrc=fake_bashrc, zshrc=self.tmp / ".zshrc"))
        self.assertIn("export FOO=1", fake_bashrc.read_text(encoding="utf-8"))

    def test_screen_analyzer_and_deep_summary_pipeline(self) -> None:
        # Build a synthetic PNG screenshot in memory
        img = Image.new("RGB", (640, 360), color=(40, 80, 140))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()

        jpeg, fp1 = compress_and_fingerprint(png_bytes)
        self.assertTrue(len(jpeg) > 100)
        self.assertEqual(fingerprint_diff_ratio(fp1, fp1), 0.0)

        # Mock multimodal + text OpenAI-compatible HTTP server
        received_prompts = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                msgs = body.get("messages", [])
                received_prompts.append(msgs)
                is_vision = isinstance(msgs[0].get("content"), list)
                content = (
                    "正在 VS Code 中修改 ros2_lcm_bridge 的消息回调逻辑并修复延迟抖动问题。"
                    if is_vision
                    else "# AI 深度日报\n- 完成 torque 控制器限幅修复与 ROS2-LCM 桥接调优"
                )
                raw = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format, *args) -> None:
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.config.llm_enabled = True
            self.config.llm_base_url = f"http://127.0.0.1:{port}/v1"
            self.config.llm_model = "mock-multimodal"
            self.config.vision_enabled = True
            self.config.vision_use_same_llm = True
            self.config.vision_delete_after_analysis = True

            analyzer = ScreenAnalyzer(self.storage, self.config)
            summary = analyzer.analyze_png_bytes(png_bytes, snapshot=None, force=False)
            self.assertIn("ros2_lcm_bridge", summary or "")
            # Identical second screenshot without force should be skipped
            skipped = analyzer.analyze_png_bytes(png_bytes, snapshot=None, force=False)
            self.assertIsNone(skipped)

            # Seed activity + uncommitted snapshot + shell cmd for today
            today = dt.date.today()
            now_ts = time.time()
            self.storage.insert_activity(
                now_ts - 1800, now_ts, 1800, "VS Code", "Code", "编程开发",
                "bridge_node.cpp - ros2_lcm_bridge - Visual Studio Code", 1,
                project_name="ros2_lcm_bridge", file_name="bridge_node.cpp",
            )
            self.storage.save_code_snapshot_if_changed(
                "ros2_lcm_bridge", "/tmp/ros2_lcm_bridge", "main", "h123",
                "src/bridge_node.cpp", 24, 5, "文件: src/bridge_node.cpp\n  + fix_latency_clamp();",
                captured_ts=now_ts,
            )
            self.storage.insert_shell_commands([
                {"executed_ts": now_ts, "shell": "bash", "command": "colcon build --symlink-install", "category": "编译构建"}
            ])

            period = make_daily_period(today)
            data = collect_period_data(self.storage, period)
            _, user_prompt = _build_llm_prompt(data)
            self.assertIn("fix_latency_clamp", user_prompt)
            self.assertIn("colcon build", user_prompt)
            self.assertIn("bridge_node.cpp", user_prompt)
            self.assertIn("消息回调逻辑", user_prompt)

            # Local offline report includes deep work evidence too
            md_local, gen_local = generate_summary(self.storage, self.config, period, use_llm=False)
            self.assertEqual(gen_local, "local")
            self.assertIn("bridge_node.cpp", md_local)
            self.assertIn("colcon build", md_local)
            self.assertIn("消息回调逻辑", md_local)

            # LLM report
            md_llm, gen_llm = generate_summary(self.storage, self.config, period, use_llm=True)
            self.assertEqual(gen_llm, "llm")
            self.assertIn("AI 深度日报", md_llm)

            # Scheduler check on yesterday
            yesterday = today - dt.timedelta(days=1)
            y_ts = dt.datetime.combine(yesterday, dt.time(11, 0)).timestamp()
            self.storage.insert_activity(y_ts, y_ts + 600, 600, "VS Code", "Code", "编程开发", "a.py - p - Visual Studio Code", 1, "p", "a.py")
            gen_list = auto_generate_missing_reports(self.storage, self.config, today=today)
            self.assertIn(("daily", yesterday.strftime("%Y-%m-%d")), gen_list)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_config_atomic_persistence_and_url_normalization(self) -> None:
        cfg_path = self.tmp / "config.json"
        cfg = AppConfig(
            llm_enabled=True,
            llm_provider="DeepSeek",
            llm_base_url="https://api.deepseek.com",
            llm_api_key="sk-test-key-123456",
            llm_model="deepseek-chat",
            llm_proxy="http://127.0.0.1:7890",
        )
        cfg.save(cfg_path)
        reloaded = AppConfig.load(cfg_path)
        self.assertTrue(reloaded.llm_enabled)
        self.assertEqual(reloaded.llm_api_key, "sk-test-key-123456")
        self.assertEqual(reloaded.llm_proxy, "http://127.0.0.1:7890")
        self.assertEqual(reloaded.llm_model, "deepseek-chat")

        self.assertEqual(normalize_chat_url("https://api.deepseek.com"), "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(normalize_chat_url("https://api.deepseek.com/v1/"), "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(
            normalize_chat_url("https://dashscope.aliyuncs.com/compatible-mode/v1"),
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        )
        self.assertEqual(
            normalize_chat_url("http://127.0.0.1:11434/v1/chat/completions"),
            "http://127.0.0.1:11434/v1/chat/completions",
        )

    def test_headless_pyqt5_ui_smoke(self) -> None:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtWidgets import QApplication
        from worktrace.ui.dashboard_tab import DashboardTab
        from worktrace.ui.git_notes_tab import GitNotesTab
        from worktrace.ui.reports_tab import ReportsTab
        from worktrace.ui.settings_tab import SettingsTab

        app = QApplication.instance() or QApplication([])
        d_tab = DashboardTab(self.storage)
        r_tab = ReportsTab(self.storage, self.config)
        g_tab = GitNotesTab(self.storage, self.config)
        s_tab = SettingsTab(self.config, "/tmp/run.sh", "/tmp/icon.png")

        d_tab.refresh_data()
        r_tab.refresh_history()
        g_tab.refresh_all()
        app.processEvents()

        d_tab.close()
        r_tab.close()
        g_tab.close()
        s_tab.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
