import unittest
from unittest.mock import Mock, patch

from air.channels.dingtalk import DingtalkChannel, _extract_title, _format_message
from air.contacts import AtResult
from air.channels.dingtalk_app import DingtalkUser, MentionMap
from air.channels.gitlab_issues import IssueRef, IssueSyncReport
from air.models import ReviewComment, ReviewResult
from air.target import CommitInfo, ReviewTarget
from air.config import AppConfig


class DingtalkMessageFormatTest(unittest.TestCase):
    def test_extracts_title_from_agent_body(self) -> None:
        title = _extract_title("## 结论\n\nLGTM")

        self.assertEqual(title, "结论")

    def test_keeps_commit_prefix_and_agent_body(self) -> None:
        target = ReviewTarget(
            commits=["abc123456789"],
            after_sha="abc123456789",
            commit_infos=[
                CommitInfo(
                    sha="abc123456789",
                    short_sha="abc12345",
                    author="张三",
                    email="zhangsan@example.com",
                    date="2026-04-10 10:00:00 +0800",
                    subject="放宽 review 正文格式",
                )
            ],
        )
        result = ReviewResult(
            body="## 结论\n\n需要关注 1 个问题。\n\n### 建议\n\n- 将正文改为直接透传。"
        )
        at = AtResult(commit_phones={"abc123456789": ["13800138000"]})

        message = _format_message(result, target, "group/AiR", at)

        self.assertIn("### 项目", message)
        self.assertIn("`group/AiR`", message)
        self.assertIn("### 涉及提交", message)
        self.assertIn(
            "- `abc12345` 放宽 review 正文格式 — 张三（2026-04-10 10:00:00 +0800） @13800138000",
            message,
        )
        self.assertIn(result.body, message)
        self.assertNotIn("### 问题列表", message)

    def test_appends_fallback_maintainer_mention(self) -> None:
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(body="LGTM")
        at = AtResult(fallback_phones=["13900139000"])

        message = _format_message(result, target, "group/AiR", at)

        self.assertEqual(message, "### 项目\n\n`group/AiR`\n\nLGTM\n\n> 请相关维护者关注 @13900139000")

    def test_skips_dingtalk_send_when_llm_says_not_worth_notifying(self) -> None:
        channel = DingtalkChannel(
            AppConfig(dingtalk_webhook_url="https://example.com/webhook")
        )
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(body="LGTM", should_notify=False)

        with patch("air.channels.dingtalk.requests.post") as post:
            ok = channel.send(result, target)

        self.assertFalse(ok)
        post.assert_not_called()

    def test_sends_dingtalk_when_llm_says_notification_is_needed(self) -> None:
        channel = DingtalkChannel(
            AppConfig(dingtalk_webhook_url="https://example.com/webhook")
        )
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(body="发现 1 个问题", should_notify=True)
        response = Mock(status_code=200)

        with patch("air.channels.dingtalk.requests.post", return_value=response) as post:
            ok = channel.send(result, target)

        self.assertTrue(ok)
        post.assert_called_once()

    def test_appends_issue_sync_report_to_dingtalk_message(self) -> None:
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(body="发现 1 个问题")
        report = IssueSyncReport(
            created=[
                IssueRef(
                    iid=12,
                    title="[AiR][blocker] SQL 注入",
                    web_url="https://gitlab.example.com/group/demo/-/issues/12",
                    severity="blocker",
                )
            ],
            closed=[
                IssueRef(
                    iid=9,
                    title="[AiR][major] 空指针风险",
                    web_url="https://gitlab.example.com/group/demo/-/issues/9",
                    reason="已补充判空",
                )
            ],
        )

        message = _format_message(result, target, "group/AiR", issue_report=report)

        self.assertIn("### GitLab Issue 追踪", message)
        self.assertIn("新建：[`#12` [AiR][blocker] SQL 注入](https://gitlab.example.com/group/demo/-/issues/12)", message)
        self.assertIn("已自动关闭：[`#9` [AiR][major] 空指针风险](https://gitlab.example.com/group/demo/-/issues/9)（已补充判空）", message)

    def test_sends_group_interactive_card_with_app_client_and_falls_back_to_webhook(self) -> None:
        config = AppConfig(
            dingtalk_client_id="ding-id",
            dingtalk_client_secret="ding-secret",
            dingtalk_open_conversation_id="cidGroup==",
            dingtalk_card_template_id="tpl.schema",
            dingtalk_webhook_url="https://example.com/webhook",
            project_name="group/AiR",
        )
        target = ReviewTarget(
            commits=["abc123456789"],
            after_sha="abc123456789",
            commit_infos=[
                CommitInfo(
                    sha="abc123456789",
                    short_sha="abc12345",
                    author="黄涛",
                    email="huangt@nhsoft.cn",
                    date="2026-12-03 14:00:00 +0800",
                    subject="fix: 修复校验",
                )
            ],
        )
        result = ReviewResult(
            body="## 存在风险",
            comments=[ReviewComment(title="高危缺陷", body="缺少校验", severity="blocker")],
        )
        channel = DingtalkChannel(config)
        mentions = MentionMap(commit_users={"abc123456789": [DingtalkUser(userid="u1", name="黄涛")]})

        with patch("air.channels.dingtalk.DingtalkAppClient") as app_cls:
            app_cls.return_value.resolve_mentions.return_value = mentions
            app_cls.return_value.send_group_card.return_value = "air_track_1"
            ok = channel.send(result, target)

        self.assertTrue(ok)
        self.assertEqual(channel.last_card_track_id, "air_track_1")
        card_call = app_cls.return_value.send_group_card.call_args
        self.assertEqual(card_call.args[0], "[BLOCKER] 存在风险")
        self.assertIn("🔴 `[BLOCKER]`", card_call.args[1])
        self.assertIn("@黄涛", card_call.args[1])
        self.assertEqual(card_call.kwargs["at_user_ids"], {"u1": "黄涛"})

        # 卡片失败时降级到 Webhook，并自动透传通讯录查出的 atUserIds
        with (
            patch("air.channels.dingtalk.DingtalkAppClient") as app_cls,
            patch(
                "air.channels.dingtalk.requests.post",
                return_value=Mock(status_code=200),
            ) as post,
        ):
            app_cls.return_value.resolve_mentions.return_value = mentions
            app_cls.return_value.send_group_card.return_value = None
            ok = channel.send(result, target)

        self.assertTrue(ok)
        self.assertIsNone(channel.last_card_track_id)
        webhook_payload = post.call_args.kwargs["json"]
        self.assertEqual(webhook_payload["at"]["atUserIds"], ["u1"])
        self.assertIn("@u1", webhook_payload["markdown"]["text"])


if __name__ == "__main__":
    unittest.main()
