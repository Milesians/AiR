import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from air.channels.gitlab_issues import IssueRef, IssueSyncReport, OpenReviewIssue
from air.cli import parse_args, run
from air.config import AppConfig
from air.models import ReviewResult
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

        gitlab_class.return_value.send.assert_called_once_with(notify_result)
        issue_class.assert_not_called()
        dingtalk_class.return_value.send.assert_called_once_with(notify_result, target)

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


if __name__ == "__main__":
    unittest.main()
