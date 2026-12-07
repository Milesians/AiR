import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import ANY, patch

from air.channels.gitlab_issues import IssueRef, IssueSyncReport, OpenReviewIssue
from air.cli import parse_args, run
from air.config import AppConfig
from air.models import ReviewComment, ReviewLine, ReviewResult
from air.mr_review import MrReviewContext, compute_finding_fingerprint, format_mr_meta
from air.target import ReviewTarget


class CliArgsTest(unittest.TestCase):
    def test_parses_commit_rule_and_dry_run(self) -> None:
        args = parse_args(["--work-dir", "/repo", "--commit", "abc123", "--rule", "r.json", "--dry-run"])
        self.assertEqual(args.work_dir, "/repo")
        self.assertEqual(args.commit, "abc123")
        self.assertEqual(args.rule, "r.json")
        self.assertTrue(args.dry_run)

    def test_parses_from_and_to_range(self) -> None:
        args = parse_args(["--from", "main", "--to", "feat/x"])
        self.assertEqual(args.from_ref, "main")
        self.assertEqual(args.to_ref, "feat/x")

    def test_rejects_commit_and_from_together(self) -> None:
        with self.assertRaises(SystemExit):
            parse_args(["--commit", "abc123", "--from", "main"])


class RunTest(unittest.TestCase):
    def test_dry_run_skips_gitlab_and_dingtalk(self) -> None:
        config = AppConfig(gitlab_merge_request_iid="34")
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")

        with (
            patch("air.cli.OcrReviewer") as reviewer_class,
            patch("air.cli.GitLabChannel") as gitlab_class,
            patch("air.cli.GitLabIssueChannel") as issue_class,
            patch("air.cli.DingtalkChannel") as dingtalk_class,
        ):
            reviewer_class.return_value.review.return_value = ReviewResult(
                body="## Code Review 摘要\n\n未发现明显问题。",
                should_notify=False,
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                run(target, config, dry_run=True)

        self.assertIn("Code Review 摘要", buf.getvalue())
        gitlab_class.assert_not_called()
        issue_class.assert_not_called()
        dingtalk_class.assert_not_called()

    def test_mr_mode_posts_mr_comment_and_skips_issue_board(self) -> None:
        config = AppConfig(
            gitlab_api_url="https://gitlab.example.com/api/v4",
            gitlab_token="secret-token",
            gitlab_project_id="12",
            gitlab_merge_request_iid="34",
            gitlab_issue_enabled=True,
        )
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")

        with (
            patch("air.cli.OcrReviewer") as reviewer_class,
            patch("air.cli.GitLabChannel") as gitlab_class,
            patch("air.cli.GitLabIssueChannel") as issue_class,
            patch("air.cli.DingtalkChannel") as dingtalk_class,
        ):
            notify_result = ReviewResult(body="发现高危问题", should_notify=True)
            reviewer_class.return_value.review.return_value = notify_result
            gitlab_class.return_value.send.return_value = True
            dingtalk_class.return_value.send.return_value = True

            run(target, config)

        gitlab_class.return_value.send.assert_called_once_with(notify_result, mr_context=ANY)
        passed_ctx = gitlab_class.return_value.send.call_args.kwargs["mr_context"]
        self.assertIsInstance(passed_ctx, MrReviewContext)
        self.assertEqual(passed_ctx.round_number, 1)
        issue_class.assert_not_called()
        dingtalk_class.return_value.send.assert_called_once_with(
            notify_result,
            target,
            mr_context=passed_ctx,
        )

    def test_posts_lgtm_to_gitlab_without_sending_dingtalk(self) -> None:
        config = AppConfig(gitlab_merge_request_iid="34")
        target = ReviewTarget(commits=["abc123"], after_sha="abc123")

        with (
            patch("air.cli.OcrReviewer") as reviewer_class,
            patch("air.cli.GitLabChannel") as gitlab_class,
            patch("air.cli.GitLabIssueChannel") as issue_class,
            patch("air.cli.DingtalkChannel") as dingtalk_class,
        ):
            reviewer_class.return_value.review.return_value = ReviewResult(
                body="未发现明显问题",
                should_notify=False,
            )
            gitlab_class.return_value.send.return_value = True

            run(target, config)

        gitlab_class.return_value.send.assert_called_once()
        issue_class.assert_not_called()
        dingtalk_class.return_value.send.assert_not_called()

    def test_push_mode_syncs_issues_and_attaches_card_track_id(self) -> None:
        config = AppConfig(
            gitlab_api_url="https://gitlab.example.com/api/v4",
            gitlab_token="secret-token",
            gitlab_project_id="12",
            gitlab_merge_request_iid="",
            gitlab_issue_enabled=True,
        )
        target = ReviewTarget(commits=["abc123"], after_sha="abc123", changed_files=["app.py"])
        open_issue = OpenReviewIssue(
            iid=10,
            title="[AiR][major] 旧问题",
            web_url="https://gitlab.example.com/issues/10",
            file_path="app.py",
        )
        report = IssueSyncReport(
            created=[
                IssueRef(
                    iid=15,
                    title="[AiR][blocker] 新问题",
                    web_url="https://gitlab.example.com/issues/15",
                )
            ]
        )

        with (
            patch("air.cli.OcrReviewer") as reviewer_class,
            patch("air.cli.GitLabChannel") as gitlab_class,
            patch("air.cli.GitLabIssueChannel") as issue_class,
            patch("air.cli.DingtalkChannel") as dingtalk_class,
        ):
            notify_result = ReviewResult(body="发现高危问题", should_notify=True)
            reviewer_class.return_value.review.return_value = notify_result
            issue_class.return_value.fetch_open_issues.return_value = [open_issue]
            issue_class.return_value.sync.return_value = report
            dingtalk_class.return_value.send.return_value = True
            dingtalk_class.return_value.last_card_track_id = "air_card_15"

            run(target, config)

        gitlab_class.return_value.send_commit_comment.assert_called_once_with(notify_result, target)
        gitlab_class.return_value.send.assert_not_called()
        issue_class.return_value.sync.assert_called_once_with(notify_result, target, [open_issue])
        dingtalk_class.return_value.send.assert_called_once_with(
            notify_result,
            target,
            issue_report=report,
        )
        issue_class.return_value.attach_card_track_id.assert_called_once_with(15, "air_card_15")

    def test_mr_round_4_uses_incremental_range_dedup_and_background(self) -> None:
        config = AppConfig(
            gitlab_api_url="https://gitlab.example.com/api/v4",
            gitlab_token="secret-token",
            gitlab_project_id="12",
            gitlab_merge_request_iid="34",
            gitlab_pipeline_id="40",
            mr_incremental_after_rounds=3,
        )
        full_target = ReviewTarget(commits=["c1", "c2", "c3", "c4"], before_sha="base0", after_sha="c4")
        inc_target = ReviewTarget(commits=["c4"], before_sha="c3", after_sha="c4")
        fp_old = compute_finding_fingerprint("a.py", "已知空指针")
        old_meta = format_mr_meta({
            "v": 1,
            "kind": "mr_finding",
            "round": 2,
            "head_sha": "c2",
            "base_sha": "base0",
            "pipeline_id": "20",
            "fingerprint": fp_old,
            "severity": "major",
            "category": "bug",
            "path": "a.py",
            "line": 10,
            "title": "已知空指针",
        })
        discussions = [{
            "id": "d1",
            "notes": [{"id": 1, "system": False, "resolvable": True, "resolved": False, "body": f"已知空指针\n\n{old_meta}"}],
        }]
        pipelines = [
            {"id": 30, "status": "success", "sha": "c3"},
            {"id": 20, "status": "success", "sha": "c2"},
            {"id": 10, "status": "success", "sha": "c1"},
        ]

        with (
            patch("air.cli.OcrReviewer") as reviewer_class,
            patch("air.cli.GitLabChannel") as gitlab_class,
            patch("air.cli.DingtalkChannel") as dingtalk_class,
            patch("air.mr_review._git_commit_exists", return_value=True),
            patch("air.mr_review._git_is_ancestor", return_value=True),
            patch("air.mr_review._git_diff_has_changes", return_value=True),
            patch("air.mr_review.ReviewTarget.from_range", return_value=inc_target) as from_range,
        ):
            gitlab_class.return_value.fetch_mr_info.return_value = {"title": "MR 标题", "description": "目标说明"}
            gitlab_class.return_value.fetch_mr_discussions.return_value = discussions
            gitlab_class.return_value.fetch_mr_pipelines.return_value = pipelines
            gitlab_class.return_value.send.return_value = True
            dingtalk_class.return_value.send.return_value = True

            reviewer_class.return_value.review.return_value = ReviewResult(
                comments=[
                    ReviewComment(
                        title="已知空指针",
                        body="已知空指针",
                        severity="major",
                        old_path="a.py",
                        new_path="a.py",
                        start_line=ReviewLine(new_line=10),
                    ),
                    ReviewComment(title="缩进格式", body="缩进不规范", severity="minor", category="style"),
                    ReviewComment(title="新并发缺陷", body="缺少锁保护", severity="blocker", category="concurrency"),
                ],
                files_reviewed=1,
            )

            filtered = run(full_target, config)

        from_range.assert_called_once_with("c3", "c4", work_dir=config.work_dir)
        review_call = reviewer_class.return_value.review.call_args
        self.assertEqual(review_call.args[0], inc_target)
        self.assertIn("第 4 轮审查", review_call.kwargs["background_text"])
        self.assertEqual(len(filtered.comments), 1)
        self.assertEqual(filtered.comments[0].title, "新并发缺陷")
        sent_ctx = gitlab_class.return_value.send.call_args.kwargs["mr_context"]
        self.assertEqual(sent_ctx.round_number, 4)
        self.assertEqual(sent_ctx.review_mode, "incremental")
        self.assertEqual(sent_ctx.filtered_duplicate_count, 1)
        self.assertEqual(sent_ctx.filtered_noise_count, 1)
        dingtalk_class.return_value.send.assert_called_once_with(filtered, inc_target, mr_context=sent_ctx)

    def test_mr_skip_no_changes_skips_ocr_and_gitlab_but_notifies_dingtalk(self) -> None:
        config = AppConfig(
            gitlab_api_url="https://gitlab.example.com/api/v4",
            gitlab_token="secret-token",
            gitlab_project_id="12",
            gitlab_merge_request_iid="34",
            gitlab_pipeline_id="40",
            mr_incremental_after_rounds=3,
            notify_min_severity="all",
        )
        target = ReviewTarget(commits=["c3"], before_sha="base0", after_sha="c3")
        pipelines = [
            {"id": 30, "status": "success", "sha": "c3"},
            {"id": 20, "status": "success", "sha": "c2"},
            {"id": 10, "status": "success", "sha": "c1"},
        ]

        with (
            patch("air.cli.OcrReviewer") as reviewer_class,
            patch("air.cli.GitLabChannel") as gitlab_class,
            patch("air.cli.DingtalkChannel") as dingtalk_class,
        ):
            gitlab_class.return_value.fetch_mr_info.return_value = {}
            gitlab_class.return_value.fetch_mr_discussions.return_value = []
            gitlab_class.return_value.fetch_mr_pipelines.return_value = pipelines
            dingtalk_class.return_value.send.return_value = True

            result = run(target, config)

        reviewer_class.return_value.review.assert_not_called()
        gitlab_class.return_value.send.assert_not_called()
        self.assertTrue(result.should_notify)
        dingtalk_class.return_value.send.assert_called_once()
        sent_ctx = dingtalk_class.return_value.send.call_args.kwargs["mr_context"]
        self.assertEqual(sent_ctx.review_mode, "skip_no_changes")

    def test_manual_from_range_disables_automatic_incremental_narrowing(self) -> None:
        config = AppConfig(
            gitlab_api_url="https://gitlab.example.com/api/v4",
            gitlab_token="secret-token",
            gitlab_project_id="12",
            gitlab_merge_request_iid="34",
            gitlab_pipeline_id="40",
            mr_incremental_after_rounds=3,
        )
        target = ReviewTarget(commits=["c1", "c2", "c3", "c4"], before_sha="base0", after_sha="c4", use_range=True)
        pipelines = [
            {"id": 30, "status": "success", "sha": "c3"},
            {"id": 20, "status": "success", "sha": "c2"},
            {"id": 10, "status": "success", "sha": "c1"},
        ]

        with (
            patch("air.cli.OcrReviewer") as reviewer_class,
            patch("air.cli.GitLabChannel") as gitlab_class,
            patch("air.cli.DingtalkChannel") as dingtalk_class,
        ):
            gitlab_class.return_value.fetch_mr_info.return_value = {}
            gitlab_class.return_value.fetch_mr_discussions.return_value = []
            gitlab_class.return_value.fetch_mr_pipelines.return_value = pipelines
            gitlab_class.return_value.send.return_value = True
            dingtalk_class.return_value.send.return_value = True
            reviewer_class.return_value.review.return_value = ReviewResult(comments=[])

            run(target, config, auto_mr_range=False)

        review_call = reviewer_class.return_value.review.call_args
        self.assertEqual(review_call.args[0], target)
        sent_ctx = gitlab_class.return_value.send.call_args.kwargs["mr_context"]
        self.assertEqual(sent_ctx.review_mode, "full")


if __name__ == "__main__":
    unittest.main()
