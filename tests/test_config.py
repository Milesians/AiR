import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from air.config import AppConfig, _resolve_project_name


class AppConfigTest(unittest.TestCase):
    def test_prefers_ci_project_path(self) -> None:
        with patch.dict(
            os.environ,
            {"CI_PROJECT_PATH": "group/demo-service", "CI_PROJECT_NAME": "demo-service"},
            clear=False,
        ):
            self.assertEqual(_resolve_project_name("/tmp/ignored"), "group/demo-service")

    def test_falls_back_to_work_dir_name(self) -> None:
        with tempfile.TemporaryDirectory(prefix="air-review-") as temp_dir:
            expected = Path(temp_dir).resolve().name
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(_resolve_project_name(temp_dir), expected)

    def test_maps_existing_anthropic_ci_vars_for_ocr(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ANTHROPIC_BASE_URL": "https://api-inference.modelscope.cn/",
                "ANTHROPIC_AUTH_TOKEN": "tok-ant",
                "ANTHROPIC_MODEL": "moonshotai/Kimi-K2.5",
            },
            clear=True,
        ):
            config = AppConfig()

        self.assertTrue(config.ocr_env_llm_configured)
        self.assertEqual(config.ocr_llm_url, "https://api-inference.modelscope.cn")
        self.assertEqual(config.ocr_llm_api_key, "tok-ant")
        self.assertEqual(config.ocr_llm_model, "moonshotai/Kimi-K2.5")
        self.assertEqual(config.ocr_llm_protocol, "anthropic")
        self.assertEqual(config.ocr_language, "Chinese")

    def test_maps_existing_openai_ci_vars_for_ocr(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OPENAI_BASE_URL": "https://new-api.nhsoftcloud.com/v1/",
                "OPENAI_API_KEY": "tok-oai",
                "OPENAI_MODEL": "deepseek-v3",
            },
            clear=True,
        ):
            config = AppConfig()

        self.assertTrue(config.ocr_env_llm_configured)
        self.assertEqual(config.ocr_llm_url, "https://new-api.nhsoftcloud.com/v1")
        self.assertEqual(config.ocr_llm_api_key, "tok-oai")
        self.assertEqual(config.ocr_llm_model, "deepseek-v3")
        self.assertEqual(config.ocr_llm_protocol, "openai")

    def test_prefers_explicit_ocr_env_vars_over_anthropic(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OCR_LLM_URL": "http://127.0.0.1:3425",
                "OCR_LLM_TOKEN": "tok-ocr",
                "OCR_LLM_MODEL": "my-model",
                "OCR_USE_ANTHROPIC": "true",
                "ANTHROPIC_BASE_URL": "https://ignored.example.com",
                "ANTHROPIC_AUTH_TOKEN": "ignored",
                "AIR_OCR_EFFORT": "high",
                "AIR_OCR_TIMEOUT": "10",
                "AIR_OCR_MAX_TOKENS_BUDGET": "400000",
                "AIR_NOTIFY_MIN_SEVERITY": "blocker",
            },
            clear=True,
        ):
            config = AppConfig()

        self.assertEqual(config.ocr_llm_url, "http://127.0.0.1:3425")
        self.assertEqual(config.ocr_llm_api_key, "tok-ocr")
        self.assertEqual(config.ocr_llm_model, "my-model")
        self.assertEqual(config.ocr_llm_protocol, "anthropic")
        self.assertEqual(config.ocr_effort, "high")
        self.assertEqual(config.ocr_timeout_minutes, 10)
        self.assertEqual(config.ocr_max_tokens_budget, 400000)
        self.assertEqual(config.notify_min_severity, "blocker")

    def test_reuses_host_ocr_config_when_no_llm_env_set(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = AppConfig()

        self.assertFalse(config.ocr_env_llm_configured)
        self.assertEqual(config.ocr_language, "Chinese")
        self.assertEqual(config.notify_min_severity, "all")

    def test_loads_gitlab_merge_request_and_issue_config(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CI_API_V4_URL": "https://gitlab.example.com/api/v4/",
                "GITLAB_TOKEN": "secret-token",
                "CI_PROJECT_ID": "10",
                "CI_MERGE_REQUEST_PROJECT_ID": "12",
                "CI_MERGE_REQUEST_IID": "34",
            },
            clear=True,
        ):
            config = AppConfig()

        self.assertEqual(config.gitlab_api_url, "https://gitlab.example.com/api/v4")
        self.assertEqual(config.gitlab_token, "secret-token")
        self.assertEqual(config.gitlab_project_id, "12")
        self.assertEqual(config.gitlab_merge_request_iid, "34")
        self.assertTrue(config.gitlab_issue_enabled)
        self.assertEqual(config.gitlab_issue_project_id, "12")
        self.assertEqual(config.gitlab_issue_token, "secret-token")
        self.assertTrue(config.gitlab_issue_configured)

    def test_loads_gitlab_issue_central_board(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CI_API_V4_URL": "https://gitlab.example.com/api/v4",
                "GITLAB_TOKEN": "mr-token",
                "CI_PROJECT_ID": "10",
                "CI_PROJECT_URL": "https://gitlab.example.com/group/demo/",
                "CI_COMMIT_BRANCH": "develop",
                "AIR_ISSUE_PROJECT_ID": "99",
                "AIR_ISSUE_TOKEN": "board-token",
                "AIR_ISSUE_MIN_SEVERITY": "blocker",
            },
            clear=True,
        ):
            config = AppConfig()

        self.assertTrue(config.gitlab_issue_configured)
        self.assertEqual(config.gitlab_issue_project_id, "99")
        self.assertEqual(config.gitlab_issue_token, "board-token")
        self.assertEqual(config.gitlab_project_url, "https://gitlab.example.com/group/demo")
        self.assertEqual(config.gitlab_commit_branch, "develop")
        self.assertEqual(config.gitlab_issue_min_severity, "blocker")

    def test_can_disable_gitlab_issue_explicitly(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CI_API_V4_URL": "https://gitlab.example.com/api/v4",
                "GITLAB_TOKEN": "secret-token",
                "CI_PROJECT_ID": "10",
                "AIR_GITLAB_ISSUE_ENABLED": "false",
            },
            clear=True,
        ):
            config = AppConfig()

        self.assertFalse(config.gitlab_issue_enabled)
        self.assertFalse(config.gitlab_issue_configured)

    def test_loads_dingtalk_enterprise_app_group_config(self) -> None:
        with patch.dict(
            os.environ,
            {
                "DINGTALK_CLIENT_ID": "ding-id",
                "DINGTALK_CLIENT_SECRET": "ding-secret",
                "DINGTALK_OPEN_CONVERSATION_ID": "cidGroup==",
                "DINGTALK_CARD_TEMPLATE_ID": "tpl.schema",
                "DINGTALK_CARD_STREAMING": "false",
                "DINGTALK_DEPT_IDS": "666006008, 100751040",
                "DINGTALK_FALLBACK_USER_IDS": "u1, u2",
            },
            clear=True,
        ):
            config = AppConfig()

        self.assertTrue(config.dingtalk_app_configured)
        self.assertTrue(config.dingtalk_app_group_configured)
        self.assertEqual(config.dingtalk_robot_code, "ding-id")
        self.assertFalse(config.dingtalk_card_streaming)
        self.assertEqual(config.dingtalk_dept_ids, ["666006008", "100751040"])
        self.assertEqual(config.dingtalk_fallback_user_ids, ["u1", "u2"])

    def test_loads_mr_round_control_defaults_and_overrides(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            default_cfg = AppConfig()

        self.assertEqual(default_cfg.mr_incremental_after_rounds, 3)
        self.assertTrue(default_cfg.mr_default_rule_enabled)
        self.assertEqual(default_cfg.mr_ignore_minor_categories, ["style"])
        self.assertFalse(default_cfg.gitlab_mr_configured)

        with patch.dict(
            os.environ,
            {
                "CI_API_V4_URL": "https://gitlab.example.com/api/v4",
                "GITLAB_TOKEN": "tok",
                "CI_PROJECT_ID": "12",
                "CI_MERGE_REQUEST_IID": "34",
                "CI_PIPELINE_ID": "999",
                "CI_JOB_NAME": "ai-code-review",
                "AIR_MR_INCREMENTAL_AFTER_ROUNDS": "5",
                "AIR_MR_DEFAULT_RULE": "false",
                "AIR_MR_IGNORE_MINOR_CATEGORIES": "style, documentation",
            },
            clear=True,
        ):
            cfg = AppConfig()

        self.assertTrue(cfg.gitlab_mr_configured)
        self.assertEqual(cfg.gitlab_pipeline_id, "999")
        self.assertEqual(cfg.gitlab_job_name, "ai-code-review")
        self.assertEqual(cfg.mr_incremental_after_rounds, 5)
        self.assertFalse(cfg.mr_default_rule_enabled)
        self.assertEqual(cfg.mr_ignore_minor_categories, ["style", "documentation"])

        for disabled_val in ("", "none", "false"):
            with patch.dict(
                os.environ,
                {"AIR_MR_IGNORE_MINOR_CATEGORIES": disabled_val},
                clear=True,
            ):
                disabled_cfg = AppConfig()
            self.assertEqual(disabled_cfg.mr_ignore_minor_categories, [])


if __name__ == "__main__":
    unittest.main()
