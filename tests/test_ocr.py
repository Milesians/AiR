import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from air.config import AppConfig
from air.models import map_ocr_severity
from air.ocr import OcrReviewer, _build_temp_ocr_config, parse_ocr_payload
from air.target import ReviewTarget


class OcrMappingTest(unittest.TestCase):
    def test_maps_ocr_severities_to_air_levels(self) -> None:
        self.assertEqual(map_ocr_severity("critical"), "blocker")
        self.assertEqual(map_ocr_severity("high"), "blocker")
        self.assertEqual(map_ocr_severity("medium"), "major")
        self.assertEqual(map_ocr_severity("low"), "minor")
        self.assertEqual(map_ocr_severity("info"), "minor")
        self.assertEqual(map_ocr_severity(""), "minor")
        self.assertEqual(map_ocr_severity(None), "minor")

    def test_parses_ocr_json_into_review_result_with_threshold(self) -> None:
        payload = {
            "status": "complete",
            "summary": {"files_reviewed": 7, "comments": 2, "elapsed": "1m20s"},
            "comments": [
                {
                    "path": "src/Service.java",
                    "start_line": 42,
                    "end_line": 48,
                    "severity": "high",
                    "category": "bug",
                    "existing_code": "foo.bar();",
                    "content": "可能发生空指针异常。建议先判空。",
                },
                {
                    "path": "src/Doc.java",
                    "start_line": 10,
                    "end_line": 10,
                    "severity": "low",
                    "category": "documentation",
                    "content": "Javadoc 参数名不一致。",
                },
            ],
        }

        result = parse_ocr_payload(payload, notify_min_severity="major")

        self.assertTrue(result.should_notify)
        self.assertEqual(result.files_reviewed, 7)
        self.assertEqual(result.elapsed, "1m20s")
        self.assertEqual(len(result.comments), 2)
        first = result.comments[0]
        self.assertEqual(first.severity, "blocker")
        self.assertEqual(first.title, "可能发生空指针异常")
        self.assertEqual(first.new_path, "src/Service.java")
        self.assertEqual(first.old_path, "src/Service.java")
        self.assertIsNotNone(first.start_line)
        self.assertIsNotNone(first.end_line)
        assert first.start_line is not None and first.end_line is not None
        self.assertEqual(first.start_line.new_line, 42)
        self.assertEqual(first.end_line.new_line, 48)
        self.assertTrue(first.is_multiline)

        second = result.comments[1]
        self.assertEqual(second.severity, "minor")
        self.assertFalse(second.is_multiline)

        self.assertIn("BLOCKER", result.body)
        self.assertIn("src/Service.java:42-48", result.body)
        self.assertIn("另有 1 条低于 `major` 级别的提示已省略", result.body)
        self.assertIn("foo.bar();", result.raw_report)
        self.assertIn("Javadoc 参数名不一致。", result.raw_report)
        self.assertIn("[low][documentation]", result.raw_report)

    def test_skips_notification_when_only_minor_findings(self) -> None:
        payload = {
            "summary": {"files_reviewed": 5, "comments": 1, "elapsed": "1m6s"},
            "comments": [
                {
                    "path": "src/Doc.java",
                    "start_line": 20,
                    "severity": "low",
                    "category": "documentation",
                    "content": "Javadoc 错字。",
                }
            ],
        }

        result = parse_ocr_payload(payload, notify_min_severity="major")

        self.assertFalse(result.should_notify)
        self.assertEqual(len(result.comments), 1)
        self.assertIn("Javadoc 错字", result.body)

    def test_handles_empty_findings(self) -> None:
        result = parse_ocr_payload({"summary": {"files_reviewed": 3}, "comments": []})

        self.assertTrue(result.should_notify)
        self.assertEqual(result.comments, [])
        self.assertIn("未发现明显问题", result.body)

    def test_default_notify_all_shows_all_severities_without_suppressing(self) -> None:
        payload = {
            "summary": {"files_reviewed": 2, "comments": 2},
            "comments": [
                {"path": "a.java", "start_line": 1, "severity": "high", "content": "高危问题"},
                {"path": "b.java", "start_line": 2, "severity": "low", "content": "低优建议"},
            ],
        }
        result = parse_ocr_payload(payload)
        self.assertTrue(result.should_notify)
        self.assertIn("高危问题", result.body)
        self.assertIn("低优建议", result.body)
        self.assertNotIn("已省略", result.body)


class OcrReviewerTest(unittest.TestCase):
    def test_builds_commit_command_with_optional_flags(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = AppConfig(
                work_dir="/repo/argus",
                ocr_bin="/usr/local/bin/ocr",
                ocr_rule_path="/rules/lemon.json",
                ocr_effort="high",
                ocr_provider="magpie",
                ocr_model="deepseek",
                ocr_timeout_minutes=5,
                ocr_max_tokens_budget=500000,
            )
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")
        cmd = OcrReviewer(config).build_command(target, Path("/tmp/out.json"))

        self.assertEqual(
            cmd,
            [
                "/usr/local/bin/ocr",
                "review",
                "--format",
                "json",
                "--output",
                "/tmp/out.json",
                "--audience",
                "agent",
                "--repo",
                "/repo/argus",
                "--commit",
                "abc123",
                "--rule",
                "/rules/lemon.json",
                "--effort",
                "high",
                "--timeout",
                "5",
                "--max-tokens-budget",
                "500000",
                "--provider",
                "magpie",
                "--model",
                "deepseek",
            ],
        )

    def test_builds_range_command_for_multi_commit_push(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = AppConfig(work_dir="/repo/argus", ocr_bin="ocr")
        target = ReviewTarget(
            commits=["c1", "c2"],
            before_sha="base000",
            after_sha="head999",
        )
        cmd = OcrReviewer(config).build_command(target, Path("/tmp/out.json"))

        self.assertIn("--from", cmd)
        self.assertIn("base000", cmd)
        self.assertIn("--to", cmd)
        self.assertIn("head999", cmd)
        self.assertNotIn("--commit", cmd)

    def test_builds_range_command_for_single_commit_mr_with_diff_base(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "CI_MERGE_REQUEST_DIFF_BASE_SHA": "mrbase111",
                    "CI_COMMIT_SHA": "mrhead222",
                },
                clear=True,
            ),
            patch("air.target._git_log_range", return_value=["mrhead222"]),
            patch("air.target._git_commit_infos", return_value=[]),
            patch("air.target._git_changed_files", return_value=["a.java"]),
        ):
            target = ReviewTarget.from_ci_env()
            config = AppConfig(work_dir="/repo/argus", ocr_bin="ocr")

        self.assertTrue(target.has_range)
        cmd = OcrReviewer(config).build_command(target, Path("/tmp/out.json"))
        self.assertIn("--from", cmd)
        self.assertIn("mrbase111", cmd)
        self.assertIn("--to", cmd)
        self.assertIn("mrhead222", cmd)
        self.assertNotIn("--commit", cmd)

    def test_builds_temp_config_from_anthropic_env(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ANTHROPIC_BASE_URL": "https://api-inference.modelscope.cn",
                "ANTHROPIC_AUTH_TOKEN": "tok-123",
                "ANTHROPIC_MODEL": "moonshotai/Kimi-K2.5",
            },
            clear=True,
        ):
            config = AppConfig()

        cfg = _build_temp_ocr_config(config)
        self.assertEqual(cfg["provider"], "air-env")
        self.assertEqual(cfg["model"], "moonshotai/Kimi-K2.5")
        self.assertEqual(cfg["language"], "Chinese")
        self.assertEqual(
            cfg["custom_providers"]["air-env"],
            {
                "url": "https://api-inference.modelscope.cn",
                "protocol": "anthropic",
                "api_key": "tok-123",
            },
        )

    def test_review_writes_isolated_home_config_and_parses_output(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ANTHROPIC_BASE_URL": "http://127.0.0.1:3425",
                "ANTHROPIC_AUTH_TOKEN": "secret-tok",
                "ANTHROPIC_MODEL": "test-model",
            },
            clear=True,
        ):
            config = AppConfig(work_dir="/repo/argus", ocr_bin="ocr")

        target = ReviewTarget(commits=["abc123"], after_sha="abc123")
        captured_config: dict[str, object] = {}
        captured_env: dict[str, str] = {}

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            env = kwargs["env"]
            assert isinstance(env, dict)
            captured_env.update(env)
            cfg_path = Path(env["HOME"]) / ".opencodereview" / "config.json"
            captured_config.update(json.loads(cfg_path.read_text(encoding="utf-8")))

            out_idx = cmd.index("--output") + 1
            Path(cmd[out_idx]).write_text(
                json.dumps(
                    {
                        "summary": {"files_reviewed": 2, "elapsed": "12s"},
                        "comments": [
                            {
                                "path": "a.py",
                                "start_line": 5,
                                "severity": "medium",
                                "category": "bug",
                                "content": "未处理空列表情况。",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("air.ocr.subprocess.run", side_effect=fake_run):
            result = OcrReviewer(config).review(target)

        self.assertEqual(captured_config["language"], "Chinese")
        self.assertEqual(captured_config["provider"], "air-env")
        self.assertEqual(captured_env["GIT_CONFIG_KEY_0"], "safe.directory")
        self.assertEqual(captured_env["GIT_CONFIG_VALUE_0"], "*")
        self.assertTrue(result.should_notify)
        self.assertEqual(len(result.comments), 1)
        self.assertEqual(result.comments[0].severity, "major")

    def test_review_raises_clear_error_when_ocr_missing(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = AppConfig(ocr_bin="nonexistent-ocr")
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")

        with patch("air.ocr.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(RuntimeError, "未找到 ocr 可执行文件"):
                OcrReviewer(config).review(target)

    def test_review_raises_clear_error_on_nonzero_exit(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = AppConfig(ocr_bin="ocr")
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")

        failed = subprocess.CompletedProcess(["ocr"], 2, stdout="", stderr="provider error")
        with patch("air.ocr.subprocess.run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "provider error"):
                OcrReviewer(config).review(target)

    def test_review_preserves_trailing_error_and_output_diagnostics_on_failure(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = AppConfig(ocr_bin="ocr")
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")

        failure_json = json.dumps(
            {
                "status": "failed",
                "llm": {"provider": "air-env", "model": "deepseek-v4.1-flash-1214"},
                "summary": {
                    "files_reviewed": 3,
                    "comments": 0,
                    "total_tokens": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "elapsed": "17s",
                },
                "tool_calls": {
                    "total": 0,
                    "by_tool": {},
                    "failure": 0,
                    "failure_by_tool": {},
                    "failure_details": [],
                },
                "comments": None,
                "session_id": "2cd13ba7-0000-0000-0000-000000000000",
            },
            indent=2,
        )
        stderr = (
            "[ocr] Results written to /tmp/fake/ocr-result.json\n"
            f"{failure_json}\n"
            "Error: POST \"https://example.invalid/apps/anthropic/v1/messages\": 401 Unauthorized"
        )

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            out_idx = cmd.index("--output") + 1
            Path(cmd[out_idx]).write_text(
                json.dumps(
                    {
                        "status": "failed",
                        "message": "authentication_error: invalid x-api-key",
                        "retry_report": {"attempts": 5},
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 1, stdout="extra stdout hint", stderr=stderr)

        with (
            patch("air.ocr.subprocess.run", side_effect=fake_run),
            self.assertLogs("air.ocr", level="ERROR") as logs,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                OcrReviewer(config).review(target)

        msg = str(ctx.exception)
        self.assertIn("401 Unauthorized", msg)
        self.assertIn("2cd13ba7-0000-0000-0000-000000000000", msg)
        self.assertIn("extra stdout hint", msg)
        self.assertIn("authentication_error: invalid x-api-key", msg)
        self.assertIn('"attempts": 5', msg)
        joined_logs = "\n".join(logs.output)
        self.assertIn("[ocr stderr] Error: POST", joined_logs)
        self.assertIn("[ocr stdout] extra stdout hint", joined_logs)

    def test_review_truncates_middle_when_failure_output_exceeds_limit(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = AppConfig(ocr_bin="ocr")
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")

        long_middle = "x" * 5000
        stderr = f"HEAD_CONTEXT\n{long_middle}\nError: FINAL_ROOT_CAUSE"
        failed = subprocess.CompletedProcess(["ocr"], 1, stdout="", stderr=stderr)

        with (
            patch("air.ocr.subprocess.run", return_value=failed),
            self.assertLogs("air.ocr", level="ERROR") as logs,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                OcrReviewer(config).review(target)

        msg = str(ctx.exception)
        self.assertIn("HEAD_CONTEXT", msg)
        self.assertIn("Error: FINAL_ROOT_CAUSE", msg)
        self.assertIn("已省略", msg)
        self.assertIn(long_middle, "\n".join(logs.output))

    def test_uses_default_mr_rule_only_in_mr_mode_unless_overridden(self) -> None:
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")

        # 非 MR 模式不自动注入 mr-review.json
        with patch.dict(os.environ, {}, clear=True):
            non_mr_cfg = AppConfig(work_dir="/repo/argus", ocr_bin="ocr")
        non_mr_cmd = OcrReviewer(non_mr_cfg).build_command(target, Path("/tmp/out.json"))
        self.assertNotIn("--rule", non_mr_cmd)

        # MR 模式默认注入 rules/mr-review.json
        with patch.dict(os.environ, {"CI_MERGE_REQUEST_IID": "12"}, clear=True):
            mr_cfg = AppConfig(work_dir="/repo/argus", ocr_bin="ocr")
        mr_cmd = OcrReviewer(mr_cfg).build_command(target, Path("/tmp/out.json"))
        self.assertIn("--rule", mr_cmd)
        self.assertTrue(mr_cmd[mr_cmd.index("--rule") + 1].endswith("mr-review.json"))

        # 显式指定规则优先于默认 MR 规则
        with patch.dict(
            os.environ,
            {"CI_MERGE_REQUEST_IID": "12", "AIR_OCR_RULE": "/custom/rule.json"},
            clear=True,
        ):
            custom_cfg = AppConfig(work_dir="/repo/argus", ocr_bin="ocr")
        custom_cmd = OcrReviewer(custom_cfg).build_command(target, Path("/tmp/out.json"))
        self.assertEqual(custom_cmd[custom_cmd.index("--rule") + 1], "/custom/rule.json")

        # AIR_MR_DEFAULT_RULE=false 关闭默认规则
        with patch.dict(
            os.environ,
            {"CI_MERGE_REQUEST_IID": "12", "AIR_MR_DEFAULT_RULE": "false"},
            clear=True,
        ):
            disabled_cfg = AppConfig(work_dir="/repo/argus", ocr_bin="ocr")
        disabled_cmd = OcrReviewer(disabled_cfg).build_command(target, Path("/tmp/out.json"))
        self.assertNotIn("--rule", disabled_cmd)

    def test_passes_background_file_during_review_and_cleans_temp_file(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = AppConfig(work_dir="/repo/argus", ocr_bin="ocr")
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")
        captured_bg_path: Path | None = None
        captured_bg_content = ""

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal captured_bg_path, captured_bg_content
            bg_idx = cmd.index("--background-file") + 1
            captured_bg_path = Path(cmd[bg_idx])
            captured_bg_content = captured_bg_path.read_text(encoding="utf-8")

            out_idx = cmd.index("--output") + 1
            Path(cmd[out_idx]).write_text(
                json.dumps({"summary": {"files_reviewed": 1}, "comments": []}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("air.ocr.subprocess.run", side_effect=fake_run):
            OcrReviewer(config).review(target, background_text="## MR 目标\n测试背景")

        self.assertIsNotNone(captured_bg_path)
        assert captured_bg_path is not None
        self.assertEqual(captured_bg_content, "## MR 目标\n测试背景")
        self.assertFalse(captured_bg_path.exists())


if __name__ == "__main__":
    unittest.main()
