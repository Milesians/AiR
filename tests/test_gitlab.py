import hashlib
import unittest
from unittest.mock import Mock, patch

import requests

from air.channels.gitlab_mr import (
    GitLabChannel,
    _build_line_range,
    _parse_diff_lines,
)
from air.config import AppConfig
from air.models import ReviewComment, ReviewLine, ReviewResult
from air.mr_review import HistoricalMrComment, MrReviewContext, parse_mr_meta
from air.target import ReviewTarget

API_URL = "https://gitlab.example.com/api/v4"
MR_URL = f"{API_URL}/projects/12/merge_requests/34"
HEADERS = {"PRIVATE-TOKEN": "secret-token"}


def _config(gitlab_token: str = "secret-token") -> AppConfig:
    return AppConfig(
        gitlab_api_url=API_URL,
        gitlab_token=gitlab_token,
        gitlab_project_id="12",
        gitlab_merge_request_iid="34",
    )


def _response(status_code: int, payload=None, text: str = "") -> Mock:
    response = Mock(status_code=status_code, text=text)
    if payload is not None:
        response.json.return_value = payload
    return response


def _versions_response() -> Mock:
    return _response(200, [{
        "id": 7,
        "base_commit_sha": "base-sha",
        "start_commit_sha": "start-sha",
        "head_commit_sha": "head-sha",
    }])


class DiffParserTest(unittest.TestCase):
    def test_parses_added_removed_context_and_multiple_hunks(self) -> None:
        file_hash = hashlib.sha1(b"app.py").hexdigest()
        lines = _parse_diff_lines(
            """@@ -10,3 +10,4 @@
 unchanged
-removed
+added one
+added two
 unchanged again
@@ -30 +31 @@
-old tail
+new tail""",
            "app.py",
        )

        self.assertEqual(
            [
                (line.old_line, line.new_line, line.hunk, line.line_code)
                for line in lines
            ],
            [
                (10, 10, 1, f"{file_hash}_10_10"),
                (11, None, 1, f"{file_hash}_11_11"),
                (None, 11, 1, f"{file_hash}_12_11"),
                (None, 12, 1, f"{file_hash}_12_12"),
                (12, 13, 1, f"{file_hash}_12_13"),
                (30, None, 2, f"{file_hash}_30_31"),
                (None, 31, 2, f"{file_hash}_31_31"),
            ],
        )

    def test_rejects_reversed_cross_file_and_unavailable_ranges(self) -> None:
        raw_diff = """@@ -1,2 +1,2 @@
 first
 second"""
        reversed_comment = ReviewComment(
            body="逆序范围",
            old_path="app.py",
            new_path="app.py",
            start_line=ReviewLine(old_line=2, new_line=2),
            end_line=ReviewLine(old_line=1, new_line=1),
        )
        missing_file_comment = reversed_comment.model_copy(update={
            "old_path": "missing.py",
            "new_path": "missing.py",
        })

        self.assertIsNone(_build_line_range(reversed_comment, [{
            "old_path": "app.py",
            "new_path": "app.py",
            "diff": raw_diff,
        }]))
        self.assertIsNone(_build_line_range(missing_file_comment, [{
            "old_path": "app.py",
            "new_path": "app.py",
            "diff": raw_diff,
        }]))
        self.assertIsNone(_build_line_range(reversed_comment, [{
            "old_path": "app.py",
            "new_path": "app.py",
            "diff": raw_diff,
            "too_large": True,
        }]))


class GitLabChannelTest(unittest.TestCase):
    def test_skips_non_merge_request_pipeline(self) -> None:
        channel = GitLabChannel(AppConfig(gitlab_merge_request_iid=""))

        with patch("air.channels.gitlab_mr.requests.post") as post:
            ok = channel.send(ReviewResult(body="LGTM", should_notify=False))

        self.assertFalse(ok)
        post.assert_not_called()

    def test_skips_when_token_is_missing(self) -> None:
        channel = GitLabChannel(_config(gitlab_token=""))

        with patch("air.channels.gitlab_mr.requests.post") as post:
            ok = channel.send(ReviewResult(body="发现 1 个问题"))

        self.assertFalse(ok)
        post.assert_not_called()

    def test_skips_mr_comment_when_no_findings(self) -> None:
        channel = GitLabChannel(_config())

        with patch("air.channels.gitlab_mr.requests.post") as post:
            ok = channel.send(ReviewResult(body="LGTM", comments=[], should_notify=False))

        self.assertFalse(ok)
        post.assert_not_called()

    def test_aggregates_general_comments_into_one_note(self) -> None:
        result = ReviewResult(body="完整钉钉正文", comments=[
            ReviewComment(body="整体命名不统一"),
            ReviewComment(body="模块边界不清晰"),
        ])

        with (
            patch("air.channels.gitlab_mr.requests.get") as get,
            patch(
                "air.channels.gitlab_mr.requests.post",
                return_value=_response(201),
            ) as post,
        ):
            ok = GitLabChannel(_config()).send(result)

        self.assertTrue(ok)
        get.assert_not_called()
        posted_body = post.call_args.kwargs["json"]["body"]
        self.assertEqual(post.call_args.args[0], f"{MR_URL}/notes")
        self.assertIn("小问题（建议项，不阻塞合入）", posted_body)
        self.assertIn("整体命名不统一", posted_body)
        self.assertIn("模块边界不清晰", posted_body)
        self.assertNotIn(result.body, posted_body)
        meta = parse_mr_meta(posted_body)
        self.assertEqual(meta["kind"], "mr_note")
        self.assertEqual(len(meta["findings"]), 2)

    def test_posts_added_line_as_diff_discussion(self) -> None:
        result = ReviewResult(body="发现问题", comments=[ReviewComment(
            body="这里缺少输入校验",
            severity="major",
            category="bug",
            old_path="app.py",
            new_path="app.py",
            start_line=ReviewLine(new_line=18),
        )])

        with (
            patch(
                "air.channels.gitlab_mr.requests.get",
                return_value=_versions_response(),
            ) as get,
            patch(
                "air.channels.gitlab_mr.requests.post",
                return_value=_response(201),
            ) as post,
        ):
            ok = GitLabChannel(_config()).send(result)

        self.assertTrue(ok)
        get.assert_called_once_with(f"{MR_URL}/versions", headers=HEADERS, timeout=30)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], f"{MR_URL}/discussions")
        payload = post.call_args.kwargs["json"]
        self.assertIn("本评论由 **AiR** 自动生成并发布", payload["body"])
        self.assertIn("[重要问题 · 🟠 MAJOR]", payload["body"])
        self.assertIn("这里缺少输入校验", payload["body"])
        meta = parse_mr_meta(payload["body"])
        self.assertEqual(meta["kind"], "mr_finding")
        self.assertEqual(meta["severity"], "major")
        self.assertEqual(meta["path"], "app.py")
        self.assertEqual(meta["line"], 18)
        self.assertEqual(
            payload["position"],
            {
                "position_type": "text",
                "base_sha": "base-sha",
                "start_sha": "start-sha",
                "head_sha": "head-sha",
                "old_path": "app.py",
                "new_path": "app.py",
                "new_line": 18,
            },
        )

    def test_maps_removed_and_context_lines_to_gitlab_position(self) -> None:
        result = ReviewResult(body="发现问题", comments=[
            ReviewComment(
                body="删除这一行会破坏兼容性",
                severity="blocker",
                old_path="app.py",
                new_path="app.py",
                start_line=ReviewLine(old_line=7),
            ),
            ReviewComment(
                body="上下文位置的问题",
                severity="major",
                old_path="app.py",
                new_path="app.py",
                start_line=ReviewLine(old_line=9, new_line=10),
            ),
        ])

        with (
            patch(
                "air.channels.gitlab_mr.requests.get",
                return_value=_versions_response(),
            ),
            patch(
                "air.channels.gitlab_mr.requests.post",
                return_value=_response(201),
            ) as post,
        ):
            ok = GitLabChannel(_config()).send(result)

        self.assertTrue(ok)
        positions = [item.kwargs["json"]["position"] for item in post.call_args_list]
        self.assertEqual(positions[0]["old_line"], 7)
        self.assertNotIn("new_line", positions[0])
        self.assertEqual(positions[1]["old_line"], 9)
        self.assertEqual(positions[1]["new_line"], 10)

    def test_posts_multiline_range_with_gitlab_line_codes(self) -> None:
        result = ReviewResult(body="发现问题", comments=[ReviewComment(
            body="这一段状态转换不完整",
            severity="major",
            old_path="old.py",
            new_path="new.py",
            start_line=ReviewLine(old_line=11),
            end_line=ReviewLine(new_line=12),
        )])
        raw_diff = """@@ -10,3 +10,4 @@
 unchanged
-removed
+added one
+added two
 unchanged again"""
        file_hash = hashlib.sha1(b"new.py").hexdigest()

        with (
            patch(
                "air.channels.gitlab_mr.requests.get",
                side_effect=[
                    _versions_response(),
                    _response(200, {"diffs": [{
                        "old_path": "old.py",
                        "new_path": "new.py",
                        "diff": raw_diff,
                        "collapsed": False,
                        "too_large": False,
                    }]}),
                ],
            ) as get,
            patch(
                "air.channels.gitlab_mr.requests.post",
                return_value=_response(201),
            ) as post,
        ):
            ok = GitLabChannel(_config()).send(result)

        self.assertTrue(ok)
        self.assertEqual(get.call_count, 2)
        position = post.call_args.kwargs["json"]["position"]
        self.assertEqual(position["old_path"], "old.py")
        self.assertEqual(position["new_path"], "new.py")
        self.assertEqual(position["new_line"], 12)
        self.assertNotIn("old_line", position)
        self.assertEqual(position["line_range"], {
            "start": {
                "line_code": f"{file_hash}_11_11",
                "type": "old",
                "old_line": 11,
            },
            "end": {
                "line_code": f"{file_hash}_12_12",
                "type": "new",
                "new_line": 12,
            },
        })

    def test_downgrades_cross_hunk_range_to_general_discussion(self) -> None:
        result = ReviewResult(body="发现问题", comments=[ReviewComment(
            body="跨 hunk 问题",
            severity="major",
            old_path="app.py",
            new_path="app.py",
            start_line=ReviewLine(old_line=1, new_line=1),
            end_line=ReviewLine(old_line=20, new_line=20),
        )])
        raw_diff = """@@ -1 +1 @@
 first
@@ -20 +20 @@
 second"""

        with (
            patch(
                "air.channels.gitlab_mr.requests.get",
                side_effect=[
                    _versions_response(),
                    _response(200, {"diffs": [{
                        "old_path": "app.py",
                        "new_path": "app.py",
                        "diff": raw_diff,
                    }]}),
                ],
            ),
            patch(
                "air.channels.gitlab_mr.requests.post",
                return_value=_response(201),
            ) as post,
        ):
            ok = GitLabChannel(_config()).send(result)

        self.assertTrue(ok)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], f"{MR_URL}/discussions")
        payload = post.call_args.kwargs["json"]
        self.assertNotIn("position", payload)
        self.assertIn("GitLab 行内定位失败，已降级为普通评论", payload["body"])
        self.assertIn("旧文件第 1 行 / 新文件第 1 行 至 旧文件第 20 行 / 新文件第 20 行", payload["body"])

    def test_downgrades_rejected_discussion_without_reposting_successes(self) -> None:
        result = ReviewResult(body="发现问题", comments=[
            ReviewComment(body="整体小问题", severity="minor"),
            ReviewComment(
                body="成功的问题",
                severity="major",
                old_path="a.py",
                new_path="a.py",
                start_line=ReviewLine(new_line=2),
            ),
            ReviewComment(
                body="过期的问题",
                severity="blocker",
                old_path="b.py",
                new_path="b.py",
                start_line=ReviewLine(new_line=3),
            ),
        ])

        with (
            patch(
                "air.channels.gitlab_mr.requests.get",
                return_value=_versions_response(),
            ),
            patch(
                "air.channels.gitlab_mr.requests.post",
                side_effect=[
                    _response(201),
                    _response(400, text="line not found"),
                    _response(201),
                    _response(201),
                ],
            ) as post,
        ):
            ok = GitLabChannel(_config()).send(result)

        self.assertTrue(ok)
        self.assertEqual(
            [posted.args[0] for posted in post.call_args_list],
            [
                f"{MR_URL}/discussions",
                f"{MR_URL}/discussions",
                f"{MR_URL}/discussions",
                f"{MR_URL}/notes",
            ],
        )
        fallback_payload = post.call_args_list[2].kwargs["json"]
        self.assertNotIn("position", fallback_payload)
        self.assertIn("过期的问题", fallback_payload["body"])
        self.assertNotIn("成功的问题", fallback_payload["body"])
        note_body = post.call_args_list[3].kwargs["json"]["body"]
        self.assertIn("整体小问题", note_body)
        self.assertNotIn("成功的问题", note_body)

    def test_downgrades_when_diff_version_request_fails(self) -> None:
        result = ReviewResult(body="发现问题", comments=[ReviewComment(
            body="需要保留的问题",
            severity="major",
            old_path="app.py",
            new_path="app.py",
            start_line=ReviewLine(new_line=2),
        )])

        with (
            patch(
                "air.channels.gitlab_mr.requests.get",
                return_value=_response(500, text="server error"),
            ),
            patch(
                "air.channels.gitlab_mr.requests.post",
                return_value=_response(201),
            ) as post,
        ):
            ok = GitLabChannel(_config()).send(result)

        self.assertTrue(ok)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], f"{MR_URL}/discussions")
        payload = post.call_args.kwargs["json"]
        self.assertNotIn("position", payload)
        self.assertIn("需要保留的问题", payload["body"])

    def test_minor_inline_comments_go_to_non_resolvable_note_with_metadata(self) -> None:
        result = ReviewResult(body="发现问题", comments=[ReviewComment(
            title="建议补充日志",
            body="建议在异常分支补充 debug 日志",
            severity="minor",
            category="maintainability",
            old_path="app.py",
            new_path="app.py",
            start_line=ReviewLine(new_line=22),
        )])

        with (
            patch("air.channels.gitlab_mr.requests.get") as get,
            patch(
                "air.channels.gitlab_mr.requests.post",
                return_value=_response(201),
            ) as post,
        ):
            ok = GitLabChannel(_config()).send(result)

        self.assertTrue(ok)
        get.assert_not_called()
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], f"{MR_URL}/notes")
        body = post.call_args.kwargs["json"]["body"]
        self.assertIn("app.py:22", body)
        self.assertIn("建议在异常分支补充 debug 日志", body)
        meta = parse_mr_meta(body)
        self.assertEqual(meta["kind"], "mr_note")
        self.assertEqual(meta["findings"][0]["path"], "app.py")
        self.assertEqual(meta["findings"][0]["line"], 22)

    def test_over_round_limit_posts_reflection_banner_and_unresolved_summary(self) -> None:
        unresolved = HistoricalMrComment(
            discussion_id="d1",
            note_id=10,
            fingerprint="fp1",
            file_path="src/auth.py",
            line=15,
            severity="major",
            category="security",
            title="未校验 token 签名",
            body_excerpt="未校验 token 签名",
            resolvable=True,
            resolved=False,
            round_number=1,
            head_sha="sha111",
            base_sha="base000",
            pipeline_id="1",
            created_at="",
        )
        mr_context = MrReviewContext(
            round_number=4,
            incremental_after_rounds=3,
            review_mode="incremental",
            last_reviewed_sha="aaa111112222",
            current_base_sha="base000",
            unresolved_comments=[unresolved],
            effective_target=ReviewTarget(after_sha="bbb333334444"),
        )
        result = ReviewResult(comments=[
            ReviewComment(body="新增逻辑缺少权限判断", severity="blocker"),
        ])

        with patch(
            "air.channels.gitlab_mr.requests.post",
            return_value=_response(201),
        ) as post:
            ok = GitLabChannel(_config()).send(result, mr_context=mr_context)

        self.assertTrue(ok)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].args[0], f"{MR_URL}/discussions")
        self.assertEqual(post.call_args_list[1].args[0], f"{MR_URL}/notes")
        note_body = post.call_args_list[1].kwargs["json"]["body"]
        self.assertIn("第 4 轮审查提醒（已超过 3 轮）", note_body)
        self.assertIn("aaa11111..bbb33333", note_body)
        self.assertIn("重要问题 **1** 条", note_body)
        self.assertIn("小问题 **0** 条", note_body)
        self.assertIn("已有待处理问题 **1** 条", note_body)
        self.assertIn("`src/auth.py:15` 未校验 token 签名（第 1 轮提出）", note_body)

    def test_skips_mr_comment_when_no_findings_even_over_round_limit(self) -> None:
        mr_context = MrReviewContext(round_number=4, incremental_after_rounds=3)
        with patch("air.channels.gitlab_mr.requests.post") as post:
            ok = GitLabChannel(_config()).send(
                ReviewResult(body="LGTM", comments=[]),
                mr_context=mr_context,
            )

        self.assertFalse(ok)
        post.assert_not_called()

    def test_fetches_paginated_mr_discussions_pipelines_and_jobs(self) -> None:
        page1 = Mock(status_code=200, text="", headers={"X-Next-Page": "2"})
        page1.json.return_value = [{"id": "d1"}]
        page2 = Mock(status_code=200, text="", headers={"X-Next-Page": ""})
        page2.json.return_value = [{"id": "d2"}]
        pipelines_resp = Mock(status_code=200, text="", headers={})
        pipelines_resp.json.return_value = [{"id": 10, "status": "success"}]
        mr_info_resp = _response(200, {"title": "Fix bug", "description": "details"})
        jobs_resp = _response(200, [{"name": "build"}, {"name": "ai-code-review"}])

        channel = GitLabChannel(_config())
        with patch(
            "air.channels.gitlab_mr.requests.get",
            side_effect=[mr_info_resp, page1, page2, pipelines_resp, jobs_resp],
        ) as get:
            mr_info = channel.fetch_mr_info()
            discussions = channel.fetch_mr_discussions()
            pipelines = channel.fetch_mr_pipelines()
            jobs = channel.fetch_pipeline_succeeded_job_names(10)

        self.assertEqual(mr_info, {"title": "Fix bug", "description": "details"})
        self.assertEqual(discussions, [{"id": "d1"}, {"id": "d2"}])
        self.assertEqual(pipelines, [{"id": 10, "status": "success"}])
        self.assertEqual(jobs, {"build", "ai-code-review"})
        self.assertEqual(get.call_count, 5)

    def test_returns_false_when_note_request_fails(self) -> None:
        with patch(
            "air.channels.gitlab_mr.requests.post",
            side_effect=requests.RequestException("network error"),
        ):
            ok = GitLabChannel(_config()).send(
                ReviewResult(body="发现 1 个问题", comments=[ReviewComment(body="发现 1 个问题")])
            )

        self.assertFalse(ok)

    def test_posts_raw_ocr_report_to_commit_comments_in_push_mode(self) -> None:
        from air.target import ReviewTarget

        config = AppConfig(
            gitlab_api_url="https://gitlab.example.com/api/v4",
            gitlab_token="secret-token",
            gitlab_project_id="12",
            gitlab_merge_request_iid="",
        )
        target = ReviewTarget(commits=["abc12345def"], after_sha="abc12345def")
        result = ReviewResult(
            body="摘要",
            raw_report="**Review complete: 1 finding(s).**\n\n### 1. `[low][documentation]` `a.java:10`\n\n原文详情",
            comments=[ReviewComment(body="原文详情")],
            should_notify=False,
        )

        with patch(
            "air.channels.gitlab_mr.requests.post",
            return_value=_response(201),
        ) as post:
            ok = GitLabChannel(config).send_commit_comment(result, target)

        self.assertTrue(ok)
        post.assert_called_once()
        self.assertEqual(
            post.call_args.args[0],
            "https://gitlab.example.com/api/v4/projects/12/repository/commits/abc12345def/comments",
        )
        note = post.call_args.kwargs["json"]["note"]
        self.assertIn("AiR Code Review（OCR 原文）", note)
        self.assertIn("原文详情", note)

    def test_skips_commit_comment_when_no_findings(self) -> None:
        from air.target import ReviewTarget

        config = AppConfig(
            gitlab_api_url="https://gitlab.example.com/api/v4",
            gitlab_token="secret-token",
            gitlab_project_id="12",
            gitlab_merge_request_iid="",
        )
        target = ReviewTarget(commits=["abc12345def"], after_sha="abc12345def")
        result = ReviewResult(
            body="审查通过",
            raw_report="**Review complete: 0 finding(s).**",
            comments=[],
            should_notify=True,
        )

        with patch("air.channels.gitlab_mr.requests.post") as post:
            ok = GitLabChannel(config).send_commit_comment(result, target)

        self.assertFalse(ok)
        post.assert_not_called()

    def test_skips_commit_comment_in_mr_mode(self) -> None:
        from air.target import ReviewTarget

        config = AppConfig(
            gitlab_api_url="https://gitlab.example.com/api/v4",
            gitlab_token="secret-token",
            gitlab_project_id="12",
            gitlab_merge_request_iid="34",
        )
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")
        with patch("air.channels.gitlab_mr.requests.post") as post:
            ok = GitLabChannel(config).send_commit_comment(ReviewResult(raw_report="原文"), target)

        self.assertFalse(ok)
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
