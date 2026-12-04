import json
import unittest
from unittest.mock import Mock, patch

from air.channels.dingtalk import DingtalkChannel, _build_title, _format_message
from air.channels.dingtalk_app import DingtalkUser, MentionMap
from air.channels.gitlab_issues import IssueRef, IssueSyncReport
from air.config import AppConfig
from air.contacts import AtResult
from air.models import ReviewComment, ReviewLine, ReviewResult
from air.target import CommitInfo, ReviewTarget


class DingtalkMessageFormatTest(unittest.TestCase):
    def test_builds_compact_titles_by_severity(self) -> None:
        self.assertEqual(
            _build_title(ReviewResult(), "amazon-server/amazon-retail"),
            "✅ Code Review · amazon-retail",
        )
        self.assertEqual(
            _build_title(
                ReviewResult(comments=[ReviewComment(body="minor", severity="minor")]),
                "amazon-server/amazon-retail",
            ),
            "[建议] Code Review · amazon-retail",
        )
        self.assertEqual(
            _build_title(
                ReviewResult(comments=[ReviewComment(body="major", severity="major")]),
                "crm/argus",
            ),
            "[严重] Code Review · argus",
        )
        self.assertEqual(
            _build_title(
                ReviewResult(
                    comments=[
                        ReviewComment(body="minor", severity="minor"),
                        ReviewComment(body="blocker", severity="blocker"),
                    ]
                ),
                "crm/argus",
            ),
            "[阻塞] Code Review · argus",
        )

    def test_zero_findings_layout_never_mentions_anyone(self) -> None:
        target = ReviewTarget(
            commits=["278eff3ee1234567"],
            after_sha="278eff3ee1234567",
            commit_infos=[
                CommitInfo(
                    sha="278eff3ee1234567",
                    short_sha="278eff3ee",
                    author="鲍寅磊",
                    email="baoyl@nhsoft.cn",
                    date="2026-12-03 19:32:37 +0800",
                    subject="促销中心不允许修改原促销单据",
                )
            ],
        )
        result = ReviewResult(
            body="## Code Review 摘要\n\n审核文件 1 个，发现问题 0 条，耗时 3m49s。未发现明显问题。",
            comments=[],
            files_reviewed=1,
            elapsed="3m49s",
        )
        at = AtResult(
            commit_phones={"278eff3ee1234567": ["13800138000"]},
            fallback_phones=["13900139000"],
        )
        mentions = MentionMap(
            commit_users={"278eff3ee1234567": [DingtalkUser(userid="u1", name="鲍寅磊")]},
            fallback_users=[DingtalkUser(userid="u2", name="黄涛")],
        )

        message = _format_message(
            result,
            target,
            "amazon-server/amazon-retail",
            at=at,
            mentions=mentions,
            gitlab_project_url="https://gitlab.example.com/amazon-server/amazon-retail",
        )

        self.assertIn("#### ✅ Code Review · amazon-retail", message)
        self.assertIn(
            "> **[278eff3ee](https://gitlab.example.com/amazon-server/amazon-retail/-/commit/278eff3ee1234567)** 促销中心不允许修改原促销单据 · 鲍寅磊  \n"
            "> 审查通过，未发现问题 · 1 个文件 · 3m49s",
            message,
        )
        self.assertNotIn("@", message)
        self.assertNotIn("+0800", message)
        self.assertNotIn("### 项目", message)
        self.assertNotIn("查看完整审查报告", message)

    def test_structured_findings_use_clean_dingtalk_layout_and_clickable_links(self) -> None:
        target = ReviewTarget(
            commits=["278eff3ee1234567", "999aaa1112223333"],
            after_sha="999aaa1112223333",
            commit_infos=[
                CommitInfo(
                    sha="278eff3ee1234567",
                    short_sha="278eff3ee",
                    author="鲍寅磊",
                    email="baoyl@nhsoft.cn",
                    date="2026-12-03 19:32:37 +0800",
                    subject="促销中心不允许修改原促销单据",
                ),
                CommitInfo(
                    sha="999aaa1112223333",
                    short_sha="999aaa111",
                    author="鲍寅磊",
                    email="baoyl@nhsoft.cn",
                    date="2026-12-03 19:40:00 +0800",
                    subject="补充单测",
                ),
            ],
        )
        result = ReviewResult(
            comments=[
                ReviewComment(
                    body="建议 cancel 复用该方法，避免判定不一致。",
                    severity="minor",
                    category="maintainability",
                    old_path="module-promotion/src/main/java/com/nhsoft/module/promotion/service/PromotionOrderService.java",
                    new_path="module-promotion/src/main/java/com/nhsoft/module/promotion/service/PromotionOrderService.java",
                    start_line=ReviewLine(new_line=647),
                    end_line=ReviewLine(new_line=648),
                ),
                ReviewComment(
                    body="空指针风险，缺少判空。",
                    severity="blocker",
                    category="bug",
                    old_path="src/OrderService.java",
                    new_path="src/OrderService.java",
                    start_line=ReviewLine(new_line=42),
                ),
            ],
            files_reviewed=2,
            elapsed="1m20s",
        )
        at = AtResult(
            commit_phones={
                "278eff3ee1234567": ["13800138000"],
                "999aaa1112223333": ["13800138000"],
            }
        )

        message = _format_message(
            result,
            target,
            "amazon-server/amazon-retail",
            at=at,
            gitlab_project_url="https://gitlab.example.com/amazon-server/amazon-retail",
        )

        self.assertIn("#### 🔴 Code Review · amazon-retail", message)
        self.assertIn("发现 **2** 条问题（阻塞 1 · 建议 1）· 2 个文件 · 1m20s", message)
        # 零计数严重级别不展示
        self.assertNotIn("严重 0", message)
        # 同一作者多条提交只 @ 一次
        self.assertEqual(message.count("@13800138000"), 1)
        self.assertIn("> 请关注 @13800138000", message)
        # 按严重级别排序：阻塞排在建议之前
        self.assertLess(message.index("**1. 🔴 阻塞 · 缺陷**"), message.index("**2. 🟡 建议 · 可维护性**"))
        # 文件名精简并附带 GitLab 行链接，且与标题通过钉钉强制换行分隔
        self.assertIn(
            "**2. 🟡 建议 · 可维护性**  \n"
            "📄 [PromotionOrderService.java:647-648](https://gitlab.example.com/amazon-server/amazon-retail/-/blob/999aaa1112223333/module-promotion/src/main/java/com/nhsoft/module/promotion/service/PromotionOrderService.java#L647-648)\n\n"
            "建议 cancel 复用该方法，避免判定不一致。",
            message,
        )
        self.assertIn(
            "[查看完整审查报告 →](https://gitlab.example.com/amazon-server/amazon-retail/-/commit/999aaa1112223333)",
            message,
        )

    def test_appends_fallback_maintainer_mention_only_when_findings_exist(self) -> None:
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(
            comments=[ReviewComment(body="缺少参数校验", severity="major", category="security")],
        )
        at = AtResult(fallback_phones=["13900139000"])

        message = _format_message(result, target, "group/AiR", at=at)

        self.assertIn("#### 🟠 Code Review · AiR", message)
        self.assertIn("> 请相关维护者关注 @13900139000", message)
        self.assertIn("**1. 🟠 严重 · 安全**", message)

    def test_filters_findings_by_notify_min_severity_and_adds_omitted_note(self) -> None:
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(
            comments=[
                ReviewComment(body="高危缺陷", severity="blocker"),
                ReviewComment(body="轻微建议", severity="minor"),
            ]
        )

        message = _format_message(
            result,
            target,
            "crm/argus",
            notify_min_severity="major",
        )

        self.assertIn("高危缺陷", message)
        self.assertNotIn("轻微建议", message)
        self.assertIn("> 另有 1 条低于 major 级别的提示已省略", message)

    def test_skips_dingtalk_send_when_should_notify_is_false(self) -> None:
        channel = DingtalkChannel(
            AppConfig(dingtalk_webhook_url="https://example.com/webhook")
        )
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(body="LGTM", should_notify=False)

        with patch("air.channels.dingtalk.requests.post") as post:
            ok = channel.send(result, target)

        self.assertFalse(ok)
        post.assert_not_called()

    def test_webhook_zero_findings_sends_without_at_mobiles_or_user_ids(self) -> None:
        contacts = json.dumps(
            [
                {
                    "name": "鲍寅磊",
                    "emails": ["baoyl@nhsoft.cn"],
                    "phone": "13800138000",
                    "role": "maintainer",
                }
            ]
        )
        config = AppConfig(
            dingtalk_webhook_url="https://example.com/webhook",
            dingtalk_client_id="ding-id",
            dingtalk_client_secret="ding-secret",
            contacts_json=contacts,
            project_name="amazon-server/amazon-retail",
        )
        channel = DingtalkChannel(config)
        target = ReviewTarget(
            commits=["abc123456789"],
            after_sha="abc123456789",
            commit_infos=[
                CommitInfo(
                    sha="abc123456789",
                    short_sha="abc12345",
                    author="鲍寅磊",
                    email="baoyl@nhsoft.cn",
                    date="2026-12-03 19:32:37 +0800",
                    subject="feat: 正常提交",
                )
            ],
        )
        result = ReviewResult(comments=[], files_reviewed=3, elapsed="45s", should_notify=True)

        with (
            patch("air.channels.dingtalk.DingtalkAppClient") as app_cls,
            patch("air.channels.dingtalk.requests.post", return_value=Mock(status_code=200)) as post,
        ):
            ok = channel.send(result, target)

        self.assertTrue(ok)
        app_cls.return_value.resolve_mentions.assert_not_called()
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["at"], {"isAtAll": False})
        self.assertEqual(payload["markdown"]["title"], "✅ Code Review · amazon-retail")
        self.assertNotIn("@", payload["markdown"]["text"])
        self.assertIn("审查通过，未发现问题 · 3 个文件 · 45s", payload["markdown"]["text"])

    def test_group_card_zero_findings_skips_mention_resolution(self) -> None:
        config = AppConfig(
            dingtalk_client_id="ding-id",
            dingtalk_client_secret="ding-secret",
            dingtalk_open_conversation_id="cidGroup==",
            dingtalk_card_template_id="tpl.schema",
            project_name="crm/argus",
        )
        channel = DingtalkChannel(config)
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(comments=[], files_reviewed=2, elapsed="30s", should_notify=True)

        with patch("air.channels.dingtalk.DingtalkAppClient") as app_cls:
            app_cls.return_value.send_group_card.return_value = "air_track_zero"
            ok = channel.send(result, target)

        self.assertTrue(ok)
        app_cls.return_value.resolve_mentions.assert_not_called()
        card_call = app_cls.return_value.send_group_card.call_args
        self.assertEqual(card_call.args[0], "✅ Code Review · argus")
        self.assertNotIn("@", card_call.args[1])
        self.assertEqual(card_call.kwargs["at_user_ids"], {})

    def test_appends_issue_sync_report_to_dingtalk_message(self) -> None:
        target = ReviewTarget(after_sha="abc123456789")
        result = ReviewResult(
            comments=[ReviewComment(body="SQL 注入风险", severity="blocker", category="security")],
        )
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

        self.assertIn("**GitLab Issue 追踪**", message)
        self.assertIn(
            "- 新建：[#12 [AiR][blocker] SQL 注入](https://gitlab.example.com/group/demo/-/issues/12)",
            message,
        )
        self.assertIn(
            "- 已关闭：[#9 [AiR][major] 空指针风险](https://gitlab.example.com/group/demo/-/issues/9)（已补充判空）",
            message,
        )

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
        self.assertEqual(card_call.args[0], "[阻塞] Code Review · AiR")
        self.assertIn("#### 🔴 Code Review · AiR", card_call.args[1])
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
        self.assertEqual(webhook_payload["at"], {"isAtAll": False, "atUserIds": ["u1"]})
        self.assertIn("@u1", webhook_payload["markdown"]["text"])


if __name__ == "__main__":
    unittest.main()
