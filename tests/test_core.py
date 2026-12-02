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
from worktrace.privacy import is_sensitive_text, redact_secrets
from worktrace.scheduler import auto_generate_missing_reports
from worktrace.screen_analyzer import ScreenAnalyzer, compress_and_fingerprint, fingerprint_diff_ratio
from worktrace.shell_tracker import (
    _sync_realtime_events,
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
    extract_chat_content,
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

        with mock.patch("worktrace.collector.is_wayland_session", return_value=False), mock.patch.object(
            rec.idle_detector, "get_idle_seconds", return_value=0.0
        ), mock.patch(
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

        with mock.patch("worktrace.collector.is_wayland_session", return_value=False), mock.patch.object(
            rec.idle_detector, "get_idle_seconds", return_value=0.0
        ), mock.patch(
            "worktrace.collector.get_active_window_x11",
            return_value=("google-chrome", "Secret - Incognito", 101),
        ):
            snap = rec.poll_once(now=base_ts + 15)
            self.assertTrue(snap.is_ignored)

        with mock.patch("worktrace.collector.is_wayland_session", return_value=False), mock.patch.object(
            rec.idle_detector, "get_idle_seconds", return_value=400.0
        ):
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
        from worktrace.ui.memory_tab import MemoryTab
        from worktrace.ui.reports_tab import ReportsTab
        from worktrace.ui.settings_tab import SettingsTab

        app = QApplication.instance() or QApplication([])
        d_tab = DashboardTab(self.storage)
        r_tab = ReportsTab(self.storage, self.config)
        g_tab = GitNotesTab(self.storage, self.config)
        m_tab = MemoryTab(self.storage, self.config)
        s_tab = SettingsTab(self.config, "/tmp/run.sh", "/tmp/icon.png")

        d_tab.refresh_data()
        r_tab.refresh_history()
        g_tab.refresh_all()
        app.processEvents()

        d_tab.close()
        r_tab.close()
        g_tab.close()
        m_tab.close()
        s_tab.close()

    def test_single_instance_handshake_ack_and_unresponsive_peer(self) -> None:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtNetwork import QLocalServer
        from PyQt5.QtWidgets import QApplication
        from worktrace.__main__ import _notify_existing_instance

        app = QApplication.instance() or QApplication([])
        srv_name = f"worktrace-test-{os.getpid()}-{int(time.time() * 1000)}"
        QLocalServer.removeServer(srv_name)
        srv = QLocalServer()
        self.assertTrue(srv.listen(srv_name))
        try:
            # 1. Active peer responds with OK
            def _reply_ok() -> None:
                c = srv.nextPendingConnection()
                if c:
                    c.waitForReadyRead(200)
                    c.readAll()
                    c.write(b"OK")
                    c.flush()
                    c.waitForBytesWritten(200)
                    c.close()

            srv.newConnection.connect(_reply_ok)
            result = {}
            # Run client call in background thread so main Qt event loop processes _reply_ok
            t = threading.Thread(target=lambda: result.setdefault("ok", _notify_existing_instance(srv_name, ack_timeout_ms=400)))
            t.start()
            deadline = time.monotonic() + 2.0
            while t.is_alive() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)
            t.join(timeout=1.0)
            self.assertTrue(result.get("ok"))

            # 2. Unresponsive peer (e.g. suspended with Ctrl+Z) returns True without hanging
            srv.newConnection.disconnect(_reply_ok)
            with mock.patch("sys.stderr", new_callable=io.StringIO) as fake_err:
                self.assertTrue(_notify_existing_instance(srv_name, ack_timeout_ms=100))
                self.assertIn("Ctrl+Z", fake_err.getvalue())
        finally:
            srv.close()
            QLocalServer.removeServer(srv_name)

    def test_recorder_idle_rollback_and_min_session_cleanup(self) -> None:
        cfg = AppConfig(poll_interval_sec=5, idle_threshold_sec=300, min_session_sec=10)
        rec = ActivityRecorder(self.storage, cfg)
        base_ts = 1700000000.0

        # Active work for 60s, then user leaves desk; idle reaches 300s at base_ts + 360s
        with mock.patch("worktrace.collector.is_wayland_session", return_value=False), mock.patch.object(
            rec.idle_detector, "get_idle_seconds", side_effect=[0.0, 0.0, 300.0]
        ), mock.patch(
            "worktrace.collector.get_active_window_x11",
            return_value=("Code", "main.py - proj - Visual Studio Code", 10),
        ):
            rec.poll_once(now=base_ts)
            rec.poll_once(now=base_ts + 60)
            rec.poll_once(now=base_ts + 360)

        rows = self.storage.get_activities(base_ts - 20, base_ts + 500)
        self.assertEqual(len(rows), 1)
        # Rolled back by 300s idle -> end_ts should be base_ts + 60
        self.assertAlmostEqual(rows[0].end_ts, base_ts + 60.0, places=2)

        # Transient 2-second switch should be removed when switching to another window
        with mock.patch("worktrace.collector.is_wayland_session", return_value=False), mock.patch.object(
            rec.idle_detector, "get_idle_seconds", return_value=0.0
        ), mock.patch(
            "worktrace.collector.get_active_window_x11",
            side_effect=[
                ("firefox", "Temp Tab - Firefox", 20),
                ("Code", "other.py - proj - Visual Studio Code", 10),
            ],
        ):
            rec.poll_once(now=base_ts + 400)
            rec.poll_once(now=base_ts + 402)

        all_rows = self.storage.get_activities(base_ts - 20, base_ts + 500)
        titles = [r.window_title for r in all_rows]
        self.assertNotIn("Temp Tab - Firefox", titles)
        self.assertIn("other.py - proj - Visual Studio Code", titles)
        rec.close()

    def test_privacy_detection_and_redaction(self) -> None:
        samples = [
            "curl -u admin:supersecret https://api.example.com/v1",
            "psql postgresql://alice:p4ssw0rd@db.internal:5432/prod",
            "export ANTHROPIC_API_KEY=sk-ant-api03-1234567890abcdef",
            "token=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        ]
        for s in samples:
            self.assertTrue(is_sensitive_text(s), msg=f"Expected sensitive: {s}")
            redacted = redact_secrets(s)
            self.assertNotIn("supersecret", redacted)
            self.assertNotIn("p4ssw0rd", redacted)
            self.assertNotIn("1234567890abcdef", redacted)
            self.assertNotIn("dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U", redacted)
            self.assertIn("[REDACTED", redacted)

    def test_shell_partial_line_rotation_and_cross_source_dedup(self) -> None:
        events = self.tmp / "shell_events.tsv"
        now = time.time()
        # Write a complete line + an incomplete line (no trailing newline)
        events.write_bytes(
            f"{int(now)}\t/tmp/ws\tpytest tests/test_core.py\n{int(now)}\t/tmp/ws\tpartial_cmd".encode("utf-8")
        )
        added1 = _sync_realtime_events(self.storage, events_file=events, rotate_bytes=1024 * 1024)
        self.assertEqual(added1, 1)

        # Finish the partial line
        with events.open("ab") as f:
            f.write(b"_finished\n")
        added2 = _sync_realtime_events(self.storage, events_file=events, rotate_bytes=1024 * 1024)
        self.assertEqual(added2, 1)

        # Same command coming from bash history within +-90s should be deduplicated
        hist = self.tmp / ".bash_history"
        hist.write_text(f"#{int(now) + 5}\npytest tests/test_core.py\n", encoding="utf-8")
        # Initialize anchor first, then append duplicate
        hist.write_text("echo init\n", encoding="utf-8")
        sync_shell_history(self.storage, self.config, history_files=[("bash", hist)], events_file=events, scan_procs=False)
        with hist.open("a", encoding="utf-8") as f:
            f.write(f"#{int(now) + 5}\npytest tests/test_core.py\n")
        added_dup = sync_shell_history(
            self.storage, self.config, history_files=[("bash", hist)], events_file=events, scan_procs=False
        )
        self.assertEqual(added_dup, 0)

        # Verify file rotation when size exceeds small threshold
        with events.open("ab") as f:
            f.write(f"{int(now) + 120}\t/tmp/ws\tcolcon build --packages-select demo\n".encode("utf-8"))
        added3 = _sync_realtime_events(self.storage, events_file=events, rotate_bytes=10)
        self.assertEqual(added3, 1)
        self.assertEqual(events.stat().st_size, 0)

    def test_git_chinese_filename_unborn_staged_and_exact_new_count(self) -> None:
        repo = self.tmp / "utf8_repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)

        # Unborn repo (no commits yet) with staged file
        staged_file = repo / "中文脚本.py"
        staged_file.write_text("def hello():\n    return '你好'\n", encoding="utf-8")
        subprocess.run(["git", "add", "中文脚本.py"], cwd=repo, check=True)

        res0 = sync_git_commits(self.storage, self.config, lookback_days=7, force_rediscover=True)
        self.assertEqual(res0["new_snapshots"], 1)
        snaps = self.storage.get_code_snapshots(time.time() - 3600, time.time() + 3600)
        self.assertTrue(any("中文脚本.py" in s.changed_files for s in snaps))

        # Commit and check exact new_commits count on initial vs re-sync (when diff is missing)
        subprocess.run(["git", "commit", "-m", "feat: add chinese script"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
        res1 = sync_git_commits(self.storage, self.config, lookback_days=7, force_rediscover=True)
        self.assertEqual(res1["new_commits"], 1)

        # Re-syncing existing commit should report 0 new_commits even if diff was updated
        res2 = sync_git_commits(self.storage, self.config, lookback_days=7, force_rediscover=True)
        self.assertEqual(res2["new_commits"], 0)

    def test_summarizer_budget_redaction_and_content_extraction(self) -> None:
        today = dt.date.today()
        now_ts = time.time()
        # Seed huge commit diffs to ensure later sections (IDE, shell) are NOT starved
        commits = []
        for i in range(15):
            commits.append(
                {
                    "repo_name": "big_repo",
                    "repo_path": "/tmp/big_repo",
                    "commit_hash": f"{i:040x}",
                    "author": "Tester <t@example.com>",
                    "committed_ts": now_ts - 60 * i,
                    "message": f"commit {i}",
                    "files_changed": 1,
                    "insertions": 10,
                    "deletions": 2,
                    "changed_files": f"mod_{i}.py",
                    "diff_summary": "+ line\n" * 120,
                }
            )
        self.storage.upsert_git_commits(commits)
        self.storage.insert_activity(
            now_ts - 600,
            now_ts,
            600,
            "VS Code",
            "Code",
            "编程开发",
            "secret_check.py - my_proj - Visual Studio Code",
            1,
            project_name="my_proj",
            file_name="secret_check.py",
        )
        self.storage.insert_shell_commands(
            [
                {
                    "executed_ts": now_ts,
                    "shell": "bash",
                    "command": "curl -u bob:topsecret999 https://internal.local/api",
                    "category": "容器与运维",
                }
            ]
        )

        period = make_daily_period(today)
        data = collect_period_data(self.storage, period)
        _, prompt = _build_llm_prompt(data)
        self.assertIn("secret_check.py", prompt)
        self.assertIn("https://internal.local/api", prompt)
        self.assertNotIn("topsecret999", prompt)
        self.assertIn("[REDACTED]", prompt)

        # extract_chat_content handles None and list-format content
        with self.assertRaises(RuntimeError):
            extract_chat_content({"choices": [{"message": {"content": None}}]}, "{}")
        self.assertEqual(
            extract_chat_content(
                {"choices": [{"message": {"content": [{"type": "text", "text": "汇总完成"}]}}]},
                "{}",
            ),
            "汇总完成",
        )

    def test_storage_daily_stats_retention_and_config_corrupt_backup(self) -> None:
        # Cross-day activity splitting
        d1 = dt.date.today() - dt.timedelta(days=1)
        d2 = dt.date.today()
        midnight = dt.datetime.combine(d2, dt.time.min).timestamp()
        self.storage.insert_activity(midnight - 120, midnight + 180, 300, "VS Code", "Code", "编程开发", "a.py", 1)
        daily = self.storage.get_daily_active_seconds(midnight - 3600, midnight + 3600)
        self.assertAlmostEqual(daily[d1.strftime("%Y-%m-%d")], 120.0, places=1)
        self.assertAlmostEqual(daily[d2.strftime("%Y-%m-%d")], 180.0, places=1)

        # Data retention pruning keeps reports/notes while removing old raw telemetry
        old_ts = time.time() - 40 * 86400
        self.storage.insert_activity(old_ts - 60, old_ts, 60, "VS Code", "Code", "编程开发", "old.py", 1)
        self.storage.add_note("keep old note", created_ts=old_ts)
        pruned = self.storage.prune_old_data(30)
        self.assertGreaterEqual(pruned["activities"], 1)
        self.assertEqual(len(self.storage.get_notes(old_ts - 60, old_ts + 60)), 1)

        # Idempotent close
        self.storage.close()
        self.storage.close()

        # Corrupt config backup & clone()
        cfg_path = self.tmp / "corrupt_config.json"
        cfg_path.write_text("{not valid json", encoding="utf-8")
        loaded = AppConfig.load(cfg_path)
        self.assertIsInstance(loaded, AppConfig)
        backups = list(self.tmp.glob("corrupt_config.json.corrupt.*"))
        self.assertEqual(len(backups), 1)
        cloned = loaded.clone()
        cloned.git_scan_roots.append("/tmp/extra")
        self.assertNotIn("/tmp/extra", loaded.git_scan_roots)

    def test_wayland_dbus_parsers_and_extension_installer(self) -> None:
        from worktrace.wayland import (
            get_active_window_wayland,
            get_idle_seconds_gnome_dbus,
            install_gnome_extension,
            is_gnome_extension_installed,
            parse_gdbus_string,
            parse_gdbus_uint64,
            uninstall_gnome_extension,
        )

        self.assertEqual(parse_gdbus_uint64("(uint64 12345,)"), 12345)
        self.assertEqual(parse_gdbus_string("('{\"title\": \"hi\"}',)"), '{"title": "hi"}')
        self.assertEqual(parse_gdbus_string("('it\\'s ok',)"), "it's ok")

        with mock.patch("worktrace.wayland._call_gdbus", return_value="(uint64 4500,)"):
            self.assertAlmostEqual(get_idle_seconds_gnome_dbus() or 0.0, 4.5, places=2)

        payload = json.dumps({"wm_class": "Code", "title": "main.py - demo - Visual Studio Code", "pid": 4321})
        with mock.patch("worktrace.wayland._call_gdbus", return_value=f"('{payload}',)"):
            win = get_active_window_wayland()
            self.assertEqual(win, ("Code", "main.py - demo - Visual Studio Code", 4321))

        ext_dir = self.tmp / "gnome-ext"
        self.assertFalse(is_gnome_extension_installed(ext_dir))
        ok, _ = install_gnome_extension(ext_dir=ext_dir, enable=False)
        self.assertTrue(ok)
        self.assertTrue(is_gnome_extension_installed(ext_dir))
        ok2, _ = uninstall_gnome_extension(ext_dir=ext_dir)
        self.assertTrue(ok2)
        self.assertFalse(is_gnome_extension_installed(ext_dir))

    def test_analytics_work_blocks_and_focus_metrics(self) -> None:
        from worktrace.analytics import build_work_blocks, compute_focus_metrics
        from worktrace.storage import ActivityRecord

        t0 = 1700000000.0
        # 25 min in VS Code on projA, with a 20s brief Feishu glance in the middle
        acts = [
            ActivityRecord(1, t0, t0 + 900, 900, "VS Code", "Code", "编程开发", "a.py - projA", 1, "projA", "a.py"),
            ActivityRecord(2, t0 + 900, t0 + 920, 20, "飞书", "feishu", "沟通协作", "消息通知", 2, "", ""),
            ActivityRecord(3, t0 + 920, t0 + 1520, 600, "终端", "gnome-terminal", "编程开发", "u@h: ~/projA", 3, "projA", ""),
            ActivityRecord(4, t0 + 2000, t0 + 2300, 300, "Google Chrome", "chrome", "浏览器调研", "Docs", 4, "", ""),
        ]
        blocks = build_work_blocks(acts)
        # First 3 activities merge into one projA block (1520s >= 1200s -> deep focus)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0].project_name, "projA")
        self.assertTrue(blocks[0].is_deep_focus)
        self.assertEqual(blocks[0].switches, 3)

        metrics = compute_focus_metrics(acts, blocks=blocks)
        self.assertEqual(metrics.deep_focus_blocks, 1)
        self.assertAlmostEqual(metrics.deep_focus_sec, 1520.0, places=1)
        self.assertEqual(metrics.context_switches, 3)
        self.assertGreater(metrics.focus_score, 60)

    def test_fts5_search_and_memory_qa(self) -> None:
        from worktrace.memory_qa import ask_work_memory

        now = time.time()
        self.storage.add_note("修复了 ROS2 延迟抖动 bug，调整了队列大小", tag="解决问题", created_ts=now - 120)
        self.storage.insert_shell_commands(
            [{"executed_ts": now - 60, "shell": "bash", "command": "colcon build --packages-select ros2_lcm_bridge", "category": "编译构建"}]
        )
        self.storage.upsert_git_commits(
            [
                {
                    "repo_name": "ros2_lcm_bridge",
                    "repo_path": "/tmp/ros2_lcm_bridge",
                    "commit_hash": "abc1234567890",
                    "author": "Tester",
                    "committed_ts": now - 30,
                    "message": "fix: clamp latency spike in bridge callback",
                    "files_changed": 1,
                    "insertions": 12,
                    "deletions": 3,
                    "changed_files": "src/bridge_node.cpp",
                    "diff_summary": "+ clamp_latency();",
                }
            ]
        )

        # Chinese + English FTS/substring search
        hits_cn = self.storage.search_work_memory("延迟抖动", days=7)
        self.assertTrue(any("延迟抖动" in h["body"] for h in hits_cn))
        hits_en = self.storage.search_work_memory("bridge_node.cpp", days=7)
        self.assertTrue(any("bridge_node.cpp" in h["body"] for h in hits_en))

        # Offline Q&A fallback
        ans_off, ev_off = ask_work_memory(self.storage, self.config, "我最近对 ros2_lcm_bridge 做了什么改动？")
        self.assertIn("本地工作记忆检索结果", ans_off)
        self.assertTrue(len(ev_off) >= 1)

        # LLM Q&A path with mock
        llm_cfg = AppConfig(llm_enabled=True, llm_base_url="https://api.example.com/v1", llm_model="test-model")
        with mock.patch("worktrace.memory_qa.call_llm_chat", return_value="你修复了 bridge callback 的延迟抖动问题。"):
            ans_llm, _ = ask_work_memory(self.storage, llm_cfg, "上周 ros2_lcm_bridge 改了什么？")
            self.assertIn("延迟抖动", ans_llm)

    def test_mcp_server_protocol_and_secret_redaction(self) -> None:
        from worktrace.mcp_server import WorkTraceMCPServer

        now = time.time()
        self.storage.add_note("完成接口重构，注意勿泄露 secret=supersecret123", tag="已完成", created_ts=now)
        self.storage.save_report("daily", dt.date.today().strftime("%Y-%m-%d"), "测试日报", now - 3600, now, "local", "# 日报\n- 测试内容")

        srv = WorkTraceMCPServer(self.storage, self.config)
        init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "worktrace-mcp")

        list_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertIn("get_work_summary", tool_names)
        self.assertIn("search_work_history", tool_names)

        search_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search_work_history", "arguments": {"query": "接口重构", "days": 7}},
            }
        )
        txt = search_resp["result"]["content"][0]["text"]
        self.assertIn("接口重构", txt)
        self.assertNotIn("supersecret123", txt)
        self.assertIn("[REDACTED]", txt)

        rep_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_saved_report", "arguments": {"period_type": "daily"}},
            }
        )
        self.assertIn("测试内容", rep_resp["result"]["content"][0]["text"])

    def test_obsidian_sync_and_webhook_push(self) -> None:
        from worktrace.integrations import push_report_to_webhook, sync_report_to_obsidian

        vault = self.tmp / "obsidian_vault"
        vault.mkdir()
        note_path = vault / "Daily" / "2026-12-02.md"
        note_path.parent.mkdir(parents=True)
        note_path.write_text("# My Manual Header\n\nManual notes here.\n", encoding="utf-8")

        out1 = sync_report_to_obsidian(
            str(vault), "Daily/{date}.md", "daily", "2026-12-02", "工作日报", "## 总结 v1\n- 任务 A"
        )
        self.assertEqual(out1, note_path.resolve())
        content1 = note_path.read_text(encoding="utf-8")
        self.assertIn("Manual notes here.", content1)
        self.assertIn("总结 v1", content1)

        # Second sync updates marker block idempotently without duplicating or losing manual text
        sync_report_to_obsidian(
            str(vault), "Daily/{date}.md", "daily", "2026-12-02", "工作日报", "## 总结 v2\n- 任务 B"
        )
        content2 = note_path.read_text(encoding="utf-8")
        self.assertIn("Manual notes here.", content2)
        self.assertNotIn("总结 v1", content2)
        self.assertIn("总结 v2", content2)
        self.assertEqual(content2.count("WORKTRACE:START daily:2026-12-02"), 1)

        # Path traversal guard
        with self.assertRaises(ValueError):
            sync_report_to_obsidian(str(vault), "../escape.md", "daily", "2026-12-02", "t", "x")

        # Mock HTTP server for Feishu / DingTalk / WeCom webhook push
        received = []

        class _HookHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                received.append(json.loads(self.rfile.read(length).decode("utf-8")))
                raw = json.dumps({"code": 0, "msg": "success"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format, *args) -> None:
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), _HookHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{port}/hook"
            push_report_to_webhook("飞书", url, "日报", "- 完成 A")
            push_report_to_webhook("钉钉", url, "日报", "- 完成 B")
            push_report_to_webhook("企业微信", url, "日报", "- 完成 C")
            self.assertEqual(len(received), 3)
            self.assertEqual(received[0]["msg_type"], "interactive")
            self.assertEqual(received[1]["msgtype"], "markdown")
            self.assertEqual(received[2]["msgtype"], "markdown")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
