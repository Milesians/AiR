import unittest
from unittest.mock import Mock, patch

from air.channels.gitlab_issues import (
    AIR_LABEL,
    DISMISSED_LABEL,
    OPEN_LABEL,
    GitLabIssueChannel,
    OpenReviewIssue,
    compute_fingerprint,
    extract_comment_title,
    select_issues_for_review,
)
from air.models import (
    ResolvedIssue,
    ReviewComment,
    ReviewLine,
    ReviewResult,
)
from air.target import CommitInfo, ReviewTarget
from air.config import AppConfig

API_URL = "https://gitlab.example.com/api/v4"
PROJECT_URL = "https://gitlab.example.com/group/demo"
HEADERS = {"PRIVATE-TOKEN": "secret-token"}


def _response(status_code: int, payload=None, text: str = "") -> Mock:
    response = Mock(status_code=status_code, text=text)
    if payload is not None:
        response.json.return_value = payload
    return response


def _config(**overrides) -> AppConfig:
    defaults = {
        "gitlab_api_url": API_URL,
        "gitlab_token": "secret-token",
        "gitlab_project_id": "12",
        "gitlab_project_url": PROJECT_URL,
        "gitlab_commit_branch": "develop",
        "gitlab_issue_enabled": True,
        "project_name": "group/demo",
    }
    defaults.update(overrides)
    return AppConfig(**defaults)


def _target() -> ReviewTarget:
    return ReviewTarget(
        commits=["1234567890abcdef"],
        after_sha="1234567890abcdef",
        commit_infos=[
            CommitInfo(
                sha="1234567890abcdef",
                short_sha="12345678",
                author="张三",
                email="zhangsan@example.com",
                date="2026-12-03 10:00:00 +0800",
                subject="feat: 订单扣款逻辑",
            )
        ],
        changed_files=["src/pay.py"],
    )


class GitLabIssueHelpersTest(unittest.TestCase):
    def test_extracts_title_and_computes_stable_fingerprint(self) -> None:
        comment = ReviewComment(
            body="### 缺少幂等键校验\n\n重复回调会造成重复入账。",
            severity="major",
            old_path="./src/pay.py",
            new_path="./src/pay.py",
            start_line=ReviewLine(new_line=42),
        )
        title = extract_comment_title(comment)
        self.assertEqual(title, "缺少幂等键校验")

        fp1 = compute_fingerprint("./src/pay.py", title)
        fp2 = compute_fingerprint("src/pay.py", "  缺少幂等键校验 ")
        self.assertEqual(fp1, fp2)
        self.assertEqual(len(fp1), 12)

    def test_selects_active_issues_prioritizing_changed_files_and_branch(self) -> None:
        issues = [
            OpenReviewIssue(iid=1, title="ignored", web_url="u1", dismissed=True, file_path="src/pay.py"),
            OpenReviewIssue(iid=2, title="other", web_url="u2", file_path="src/other.py", branch="main"),
            OpenReviewIssue(iid=3, title="same branch", web_url="u3", file_path="src/other.py", branch="develop"),
            OpenReviewIssue(iid=4, title="same file", web_url="u4", file_path="src/pay.py", branch="main"),
            OpenReviewIssue(iid=5, title="both match", web_url="u5", file_path="src/pay.py", branch="develop"),
        ]

        selected = select_issues_for_review(
            issues,
            changed_files=["src/pay.py"],
            branch="develop",
            limit=3,
        )

        self.assertEqual([item.iid for item in selected], [5, 4, 3])


class GitLabIssueChannelTest(unittest.TestCase):
    def test_fetch_open_issues_parses_metadata_and_dismissed_flag(self) -> None:
        channel = GitLabIssueChannel(_config())
        fp = compute_fingerprint("src/pay.py", "缺少幂等键")
        raw_issues = [
            {
                "iid": 11,
                "title": "[AiR][blocker] 缺少幂等键",
                "web_url": f"{PROJECT_URL}/-/issues/11",
                "labels": [AIR_LABEL, OPEN_LABEL, "severity::blocker"],
                "description": (
                    "> 本内容由 **AiR** 自动生成\n\n详情\n"
                    f'<!-- air:meta {{"v":1,"fingerprint":"{fp}","repo":"group/demo","branch":"develop","file":"src/pay.py","line":18,"severity":"blocker","commit":"abc"}} -->'
                ),
            },
            {
                "iid": 12,
                "title": "[AiR][major] 误报项",
                "web_url": f"{PROJECT_URL}/-/issues/12",
                "labels": [AIR_LABEL, DISMISSED_LABEL, "severity::major"],
                "description": "无元数据描述",
            },
        ]

        with patch(
            "air.channels.gitlab_issues.requests.request",
            return_value=_response(200, raw_issues),
        ) as req:
            issues = channel.fetch_open_issues()

        self.assertEqual(len(issues), 2)
        self.assertEqual(issues[0].file_path, "src/pay.py")
        self.assertEqual(issues[0].line, 18)
        self.assertEqual(issues[0].fingerprint, fp)
        self.assertFalse(issues[0].dismissed)
        self.assertTrue(issues[1].dismissed)
        self.assertEqual(req.call_args.kwargs["params"]["labels"], AIR_LABEL)

    def test_central_mode_adds_repo_label_filter_and_issue_label(self) -> None:
        channel = GitLabIssueChannel(_config(gitlab_issue_project_id="999"))
        result = ReviewResult(
            body="发现问题",
            comments=[
                ReviewComment(
                    title="SQL 注入风险",
                    body="拼接了用户输入",
                    severity="blocker",
                    old_path="src/dao.py",
                    new_path="src/dao.py",
                    start_line=ReviewLine(new_line=10),
                )
            ],
        )

        with patch(
            "air.channels.gitlab_issues.requests.request",
            side_effect=[
                _response(200, []),  # fetch_open_issues
                _response(200, []),  # members/all?query=张三
                _response(200, []),  # members/all?query=zhangsan
                _response(200, []),  # lookup user by email
                _response(201, {"iid": 88, "web_url": "https://gitlab.example.com/board/-/issues/88"}),
            ],
        ) as req:
            existing = channel.fetch_open_issues()
            report = channel.sync(result, _target(), existing)

        self.assertEqual(req.call_args_list[0].kwargs["params"]["labels"], "AiR,repo::group/demo")
        create_call = req.call_args_list[4]
        self.assertIn("/projects/999/issues", create_call.args[1])
        self.assertIn("repo::group/demo", create_call.kwargs["json"]["labels"])
        self.assertEqual(len(report.created), 1)

    def test_sync_creates_high_severity_only_dedups_and_retries_without_assignee(self) -> None:
        contacts_json = (
            '{"users":[{"name":"张三","email":"zhangsan@example.com",'
            '"phone":"13800138000","regex":"张三","role":"developer","gitlab_username":"zs"}]}'
        )
        channel = GitLabIssueChannel(_config(contacts_json=contacts_json))
        existing_fp = compute_fingerprint("src/dup.py", "已知空指针")
        dismissed_fp = compute_fingerprint("src/ok.py", "误报并发警告")

        open_issues = [
            OpenReviewIssue(
                iid=20,
                title="[AiR][major] 已知空指针",
                web_url=f"{PROJECT_URL}/-/issues/20",
                fingerprint=existing_fp,
            ),
            OpenReviewIssue(
                iid=21,
                title="[AiR][major] 误报并发警告",
                web_url=f"{PROJECT_URL}/-/issues/21",
                fingerprint=dismissed_fp,
                dismissed=True,
            ),
        ]

        result = ReviewResult(
            body="发现问题",
            comments=[
                ReviewComment(title="建议提取常量", body="可提取常量", severity="minor"),
                ReviewComment(
                    title="被模型标记的重复问题",
                    body="同 20",
                    severity="major",
                    existing_issue_iid=20,
                ),
                ReviewComment(
                    title="误报并发警告",
                    body="已在看板标记 dismissed",
                    severity="blocker",
                    old_path="src/ok.py",
                    new_path="src/ok.py",
                    start_line=ReviewLine(new_line=5),
                ),
                ReviewComment(
                    title="未检查余额扣减返回值",
                    body="余额不足时未回滚事务",
                    severity="blocker",
                    old_path="src/pay.py",
                    new_path="src/pay.py",
                    start_line=ReviewLine(new_line=30),
                ),
            ],
        )

        with patch(
            "air.channels.gitlab_issues.requests.request",
            side_effect=[
                _response(200, [{"id": 77, "username": "zs"}]),  # lookup gitlab_username
                _response(400, text="assignee not a member"),  # POST with assignee fails
                _response(201, {"iid": 31, "web_url": f"{PROJECT_URL}/-/issues/31"}),  # retry without assignee
            ],
        ) as req:
            report = channel.sync(result, _target(), open_issues)

        self.assertEqual(report.skipped_duplicate, 2)
        self.assertEqual(len(report.created), 1)
        self.assertEqual(report.created[0].iid, 31)
        self.assertEqual(req.call_count, 3)
        self.assertEqual(req.call_args_list[1].kwargs["json"]["assignee_ids"], [77])
        self.assertNotIn("assignee_ids", req.call_args_list[2].kwargs["json"])
        desc = req.call_args_list[2].kwargs["json"]["description"]
        self.assertIn("src/pay.py:30", desc)
        self.assertIn("<!-- air:meta ", desc)

    def test_sync_closes_verified_open_issues_and_ignores_unknown_iids(self) -> None:
        channel = GitLabIssueChannel(_config())
        open_issues = [
            OpenReviewIssue(
                iid=10,
                title="[AiR][major] 缺少空值判断",
                web_url=f"{PROJECT_URL}/-/issues/10",
                severity="major",
            ),
            OpenReviewIssue(
                iid=11,
                title="[AiR][major] 误报项",
                web_url=f"{PROJECT_URL}/-/issues/11",
                dismissed=True,
            ),
        ]
        result = ReviewResult(
            body="LGTM",
            should_notify=False,
            resolved_issues=[
                ResolvedIssue(iid=10, reason="已增加参数非空校验"),
                ResolvedIssue(iid=11, reason="不应关闭 dismissed"),
                ResolvedIssue(iid=999, reason="不应关闭非 AiR Issue"),
            ],
        )

        with patch(
            "air.channels.gitlab_issues.requests.request",
            side_effect=[
                _response(201, {"id": 1}),
                _response(200, {"iid": 10, "state": "closed"}),
            ],
        ) as req:
            report = channel.sync(result, _target(), open_issues)

        self.assertEqual(len(report.closed), 1)
        self.assertEqual(report.closed[0].iid, 10)
        self.assertEqual(req.call_count, 2)
        self.assertEqual(req.call_args_list[0].args[0], "POST")
        self.assertIn("/issues/10/notes", req.call_args_list[0].args[1])
        self.assertEqual(req.call_args_list[1].args[0], "PUT")
        self.assertEqual(
            req.call_args_list[1].kwargs["json"],
            {"state_event": "close", "remove_labels": OPEN_LABEL},
        )

    def test_attaches_and_parses_card_track_id_in_issue_metadata(self) -> None:
        channel = GitLabIssueChannel(_config())
        existing_desc = (
            "问题描述\n\n"
            '<!-- air:meta {"v":1,"fingerprint":"abc123def456","repo":"group/demo"} -->'
        )
        with patch(
            "air.channels.gitlab_issues.requests.request",
            side_effect=[
                _response(200, {"iid": 42, "description": existing_desc}),
                _response(200, {"iid": 42}),
                _response(200, [{
                    "iid": 42,
                    "title": "[AiR][major] 测试",
                    "web_url": f"{PROJECT_URL}/-/issues/42",
                    "labels": [AIR_LABEL, OPEN_LABEL, "severity::major"],
                    "description": (
                        "问题描述\n\n"
                        '<!-- air:meta {"v":1,"fingerprint":"abc123def456","repo":"group/demo","card_track_id":"air_card_42"} -->'
                    ),
                }]),
            ],
        ) as req:
            ok = channel.attach_card_track_id(42, "air_card_42")
            issues = channel.fetch_open_issues()

        self.assertTrue(ok)
        put_desc = req.call_args_list[1].kwargs["json"]["description"]
        self.assertIn('"card_track_id":"air_card_42"', put_desc)
        self.assertEqual(issues[0].card_track_id, "air_card_42")

    def test_resolves_assignee_from_project_members_by_chinese_name(self) -> None:
        channel = GitLabIssueChannel(_config())
        target = ReviewTarget(
            commits=["abc123"],
            after_sha="abc123",
            commit_infos=[
                CommitInfo(
                    sha="abc123",
                    short_sha="abc12345",
                    author="王凯",
                    email="wangkai2@cnlemon.net",
                    date="2026-12-04 10:00:00 +0800",
                    subject="fix: 修复统计口径",
                )
            ],
        )
        result = ReviewResult(
            comments=[ReviewComment(title="高危缺陷", body="缺少判空", severity="major")]
        )

        with patch(
            "air.channels.gitlab_issues.requests.request",
            side_effect=[
                _response(200, [{"id": 140, "username": "nhsoft.wangk", "name": "王凯", "state": "active"}]),
                _response(201, {"iid": 50, "web_url": f"{PROJECT_URL}/-/issues/50"}),
            ],
        ) as req:
            report = channel.sync(result, target, [])

        self.assertEqual(len(report.created), 1)
        self.assertIn("/projects/12/members/all", req.call_args_list[0].args[1])
        self.assertEqual(req.call_args_list[0].kwargs["params"]["query"], "王凯")
        self.assertEqual(req.call_args_list[1].kwargs["json"]["assignee_ids"], [140])

    def test_resolves_assignee_by_email_local_suffix_and_contact_regex_terms(self) -> None:
        contacts_json = (
            '{"users":[{"email":"baoyinlei@cnlemon.net","phone":"18668068420",'
            '"regex":"鲍寅磊|baoyinlei","role":"developer"}]}'
        )
        channel = GitLabIssueChannel(_config(contacts_json=contacts_json))
        target = ReviewTarget(
            commits=["abc123"],
            after_sha="abc123",
            commit_infos=[
                CommitInfo(
                    sha="abc123",
                    short_sha="abc12345",
                    author="baoyinlei",
                    email="baoyinlei@cnlemon.net",
                    date="2026-12-04 10:00:00 +0800",
                    subject="feat: 促销校验",
                )
            ],
        )
        result = ReviewResult(
            comments=[ReviewComment(title="高危缺陷", body="缺少校验", severity="blocker")]
        )

        with patch(
            "air.channels.gitlab_issues.requests.request",
            side_effect=[
                _response(200, []),  # members/all?query=baoyinlei -> 未命中
                _response(200, [{"id": 216, "username": "nhsoft.baoyl", "name": "鲍寅磊", "state": "active"}]),  # query=鲍寅磊
                _response(201, {"iid": 51, "web_url": f"{PROJECT_URL}/-/issues/51"}),
            ],
        ) as req:
            report = channel.sync(result, target, [])

        self.assertEqual(len(report.created), 1)
        self.assertEqual(req.call_args_list[1].kwargs["params"]["query"], "鲍寅磊")
        self.assertEqual(req.call_args_list[2].kwargs["json"]["assignee_ids"], [216])

    def test_disambiguates_homonym_project_members_by_email_and_skips_when_ambiguous(self) -> None:
        channel = GitLabIssueChannel(_config())
        homonyms = [
            {"id": 139, "username": "nhsoft.huangt", "name": "黄涛", "state": "active"},
            {"id": 288, "username": "nhsoft.huangtao", "name": "黄涛", "state": "active"},
        ]

        # 邮箱前缀 huangt 精确命中 nhsoft.huangt
        target_clear = ReviewTarget(
            commits=["c1"],
            after_sha="c1",
            commit_infos=[
                CommitInfo(
                    sha="c1",
                    short_sha="c1",
                    author="黄涛",
                    email="huangt@cnlemon.net",
                    date="2026-12-04 10:00:00 +0800",
                    subject="fix: A",
                )
            ],
        )
        with patch(
            "air.channels.gitlab_issues.requests.request",
            return_value=_response(200, homonyms),
        ):
            self.assertEqual(channel._resolve_assignee_ids(target_clear), [139])

        # 无关邮箱无法消歧时宁可不指派，避免指错人
        channel2 = GitLabIssueChannel(_config())
        target_ambiguous = ReviewTarget(
            commits=["c2"],
            after_sha="c2",
            commit_infos=[
                CommitInfo(
                    sha="c2",
                    short_sha="c2",
                    author="黄涛",
                    email="dev@example.com",
                    date="2026-12-04 10:00:00 +0800",
                    subject="fix: B",
                )
            ],
        )
        with patch(
            "air.channels.gitlab_issues.requests.request",
            side_effect=[
                _response(200, homonyms),  # query=黄涛 (重名无法消歧)
                _response(200, []),  # query=dev
                _response(200, []),  # /users?search=dev@example.com
            ],
        ):
            self.assertEqual(channel2._resolve_assignee_ids(target_ambiguous), [])


if __name__ == "__main__":
    unittest.main()
