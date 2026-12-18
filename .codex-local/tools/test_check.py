"""Behavioral tests for the Harness, isolated from business data and real services."""

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("check.py")
spec = importlib.util.spec_from_file_location("harness_check", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="harness-tool-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        for name in check.REQUIRED:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
        (self.root / ".codex-local/tools/check.py").write_bytes(SCRIPT.read_bytes())
        self.output = io.StringIO()

    def test_valid_portable_unicode_and_encoded_paths(self):
        (self.root / "文件 空格.md").write_text("example", encoding="utf-8")
        (self.root / "AGENTS.override.md").write_text(
            "[规则](.codex-local/AGENTS.md)\n[空格](<文件 空格.md>)\n[编码](文件%20空格.md)\n"
            "[外部](https://example.invalid/never-fetched)\n[锚点](#example)\n", encoding="utf-8")
        with redirect_stdout(self.output):
            check.check_docs(self.root)
        self.assertIn("3 local paths", self.output.getvalue())

    def test_missing_required_file_fails(self):
        (self.root / ".codex-local/AI编码规范.md").unlink()
        with self.assertRaisesRegex(ValueError, "Missing Harness file"):
            check.check_docs(self.root)

    def test_broken_document_link_fails(self):
        (self.root / ".codex-local/代码索引.md").write_text("[实现](../absent.py)", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid local link"):
            check.check_docs(self.root)

    def test_link_outside_project_fails(self):
        outside = Path(self.directory.name).parent
        (self.root / "AGENTS.override.md").write_text(f"[本机路径]({outside})", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid local link"):
            check.check_docs(self.root)

    def test_docs_cli_has_real_success_and_failure_exits(self):
        command = [sys.executable, "-B", str(self.root / ".codex-local/tools/check.py"), "--docs-only"]
        env = os.environ | {"PYTHONDONTWRITEBYTECODE": "1"}
        success = subprocess.run(command, capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(success.returncode, 0, success.stderr)
        (self.root / "AGENTS.override.md").write_text("[missing](absent.py)", encoding="utf-8")
        failure = subprocess.run(command, capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(failure.returncode, 1)
        self.assertIn("Invalid local link", failure.stderr)

    def test_real_command_failure_is_preserved(self):
        with redirect_stdout(self.output), redirect_stderr(self.output):
            code = check.run_command([sys.executable, "-c", "raise SystemExit(7)"], self.root)
        self.assertEqual(code, 7)

    def test_timeout_is_failure(self):
        with patch.object(check.subprocess, "run", side_effect=subprocess.TimeoutExpired("fixture", 300)):
            with redirect_stdout(self.output), redirect_stderr(self.output):
                self.assertEqual(check.run_command([sys.executable], self.root), 124)

    def test_timeout_message_uses_given_seconds(self):
        with patch.object(check.subprocess, "run", side_effect=subprocess.TimeoutExpired("fixture", 7)):
            with redirect_stdout(self.output), redirect_stderr(self.output):
                self.assertEqual(check.run_command([sys.executable], self.root, 7), 124)
        self.assertIn("after 7 seconds", self.output.getvalue())

    def test_full_test_suite_gets_long_timeout(self):
        for env, expected in (({}, 1800), ({"VSA_CHECK_TEST_TIMEOUT": "900"}, 900), ({"VSA_CHECK_TEST_TIMEOUT": "x"}, 1800)):
            with patch.dict(check.os.environ, env), patch.object(check, "ROOT", self.root), patch.object(check, "preflight"):
                with patch.object(check, "run_command", side_effect=[0, 0, 0]) as run, redirect_stdout(self.output):
                    self.assertEqual(check.main([]), 0)
                timeouts = [call.args[2] for call in run.call_args_list]
                self.assertEqual(timeouts, [300, 300, expected])
                self.assertIn("pytest", run.call_args_list[-1].args[0])

    def test_docs_only_does_not_launch_runtime_or_tests(self):
        with patch.object(check, "ROOT", self.root), patch.object(check, "preflight") as preflight:
            with patch.object(check, "run_command") as run, redirect_stdout(self.output):
                self.assertEqual(check.main(["--docs-only"]), 0)
                preflight.assert_not_called()
                run.assert_not_called()

    def test_missing_environment_stops_without_running_tests(self):
        with patch.object(check, "ROOT", self.root), patch.object(check, "preflight", side_effect=ValueError("Node missing")):
            with patch.object(check, "run_command") as run, redirect_stdout(self.output), redirect_stderr(self.output):
                self.assertEqual(check.main([]), 1)
                run.assert_not_called()

    def test_default_check_stops_on_failed_command(self):
        with patch.object(check, "ROOT", self.root), patch.object(check, "preflight"):
            with patch.object(check, "run_command", side_effect=[7, 0, 0]) as run, redirect_stdout(self.output):
                self.assertEqual(check.main([]), 7)
                self.assertEqual(run.call_count, 1)

    def test_default_check_reports_success_only_after_all_commands(self):
        with patch.object(check, "ROOT", self.root), patch.object(check, "preflight"):
            with patch.object(check, "run_command", side_effect=[0, 0, 0]) as run, redirect_stdout(self.output):
                self.assertEqual(check.main([]), 0)
                self.assertEqual(run.call_count, 3)


if __name__ == "__main__":
    unittest.main()
