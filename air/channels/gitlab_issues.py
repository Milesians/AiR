import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import requests

from air.contacts import Contact, parse_contacts, resolve_contacts
from air.models import (
    ReviewComment,
    ReviewLine,
    ReviewResult,
    meets_severity,
)
from air.target import ReviewTarget
from air.config import AppConfig

logger = logging.getLogger(__name__)

AIR_LABEL = "AiR"
OPEN_LABEL = "air::open"
DISMISSED_LABEL = "air::dismissed"

_META_RE = re.compile(r"<!--\s*air:meta\s+(\{.*?\})\s*-->", re.DOTALL)
_AI_NOTICE = (
    "> 本内容由 **AiR** 自动生成并发布。GitLab 显示的操作用户仅为 "
    "Access Token 所属账号，不代表该用户本人操作。"
)


@dataclass(frozen=True)
class OpenReviewIssue:
    """GitLab 上尚未关闭的 AiR Issue 上下文"""

    iid: int
    title: str
    web_url: str
    labels: tuple[str, ...] = ()
    severity: str = ""
    file_path: str = ""
    line: int | None = None
    branch: str = ""
    commit_sha: str = ""
    fingerprint: str = ""
    summary: str = ""
    dismissed: bool = False
    card_track_id: str = ""


@dataclass(frozen=True)
class IssueRef:
    """本次同步新建或关闭的 Issue 摘要"""

    iid: int
    title: str
    web_url: str
    severity: str = ""
    reason: str = ""


@dataclass
class IssueSyncReport:
    """单次 GitLab Issue 同步结果"""

    created: list[IssueRef] = field(default_factory=list)
    closed: list[IssueRef] = field(default_factory=list)
    skipped_duplicate: int = 0

    @property
    def has_changes(self) -> bool:
        return bool(self.created or self.closed)


def extract_comment_title(comment: ReviewComment, max_len: int = 80) -> str:
    """从评论中提取简洁标题，优先使用结构化 title"""
    raw = (comment.title or "").strip()
    if not raw:
        for line in comment.body.splitlines():
            candidate = line.strip().lstrip("#*- >`").strip()
            if candidate:
                raw = candidate
                break

    normalized = re.sub(r"\s+", " ", raw).strip()
    if not normalized:
        return "代码审查问题"
    if len(normalized) <= max_len:
        return normalized
    return f"{normalized[: max_len - 1].rstrip()}…"


def compute_fingerprint(path: str | None, title_or_body: str) -> str:
    """基于文件路径与问题标题计算稳定指纹（12 位 hex）"""
    norm_path = (path or "").strip().lstrip("./").lower()
    norm_text = re.sub(r"\s+", " ", title_or_body).strip().lower()
    digest = hashlib.sha1(f"{norm_path}\n{norm_text}".encode("utf-8")).hexdigest()
    return digest[:12]


def select_issues_for_review(
    issues: list[OpenReviewIssue],
    changed_files: list[str] | None = None,
    branch: str = "",
    limit: int = 20,
) -> list[OpenReviewIssue]:
    """筛选并排序要注入给审查器的历史未关闭 Issue。

    排除已标记误报（air::dismissed）的 Issue，并按
    「命中本次变更文件 > 同分支 > 最新更新顺序」排序截断。
    """
    if limit <= 0:
        return []

    changed_set = set(changed_files or [])
    active = [issue for issue in issues if not issue.dismissed]
    active.sort(
        key=lambda item: (
            0 if item.file_path and item.file_path in changed_set else 1,
            0 if branch and item.branch == branch else 1,
        )
    )
    return active[:limit]


def _parse_meta(description: str) -> dict[str, Any]:
    match = _META_RE.search(description)
    if not match:
        return {}
    try:
        parsed = json.loads(match.group(1))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_summary(description: str, max_len: int = 240) -> str:
    cleaned = _META_RE.sub("", description)
    lines: list[str] = []
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("> 本内容由 **AiR**"):
            continue
        lines.append(stripped)
    text = re.sub(r"\s+", " ", " ".join(lines)).strip()
    if len(text) <= max_len:
        return text
    return f"{text[: max_len - 1].rstrip()}…"


def _line_number(line: ReviewLine | None) -> int | None:
    if line is None:
        return None
    return line.new_line if line.new_line is not None else line.old_line


def _parse_severity_from_labels(labels: list[str]) -> str:
    for label in labels:
        if label.startswith("severity::"):
            return label.split("::", 1)[1]
    return ""


_REGEX_META_RE = re.compile(r"[.^$*+?{}\[\]\\()]")


def _extract_plain_regex_terms(pattern: str) -> list[str]:
    """从简单字面量正则（如 '鲍寅磊|baoyinlei'）提取可用于成员查询的纯文本关键词"""
    if not pattern.strip():
        return []
    terms: list[str] = []
    for part in pattern.split("|"):
        cleaned = part.strip()
        if len(cleaned) >= 2 and not _REGEX_META_RE.search(cleaned):
            terms.append(cleaned)
    return terms


def _disambiguate_by_email(
    candidates: list[dict[str, Any]],
    email_hints: list[str],
) -> int | None:
    """同项目重名成员时，按邮箱前缀与 GitLab username 精确/前缀匹配消歧"""
    locals_ = [
        email.split("@", 1)[0].strip().lower()
        for email in email_hints
        if "@" in email and email.split("@", 1)[0].strip()
    ]
    if not locals_:
        return None

    exact: list[int] = []
    prefix: list[int] = []
    for member in candidates:
        raw_id = member.get("id")
        if not isinstance(raw_id, int):
            continue
        username = str(member.get("username") or "").strip().lower()
        if not username:
            continue
        tail = username.rsplit(".", 1)[-1]
        if any(username == local or tail == local for local in locals_):
            exact.append(raw_id)
        elif any(
            len(tail) >= 3 and len(local) >= 3 and (local.startswith(tail) or tail.startswith(local))
            for local in locals_
        ):
            prefix.append(raw_id)

    if len(exact) == 1:
        return exact[0]
    if not exact and len(prefix) == 1:
        return prefix[0]
    return None


class GitLabIssueChannel:
    """GitLab Issue 看板闭环渠道（支持默认对应项目与可选集中看板仓）"""

    def __init__(self, config: AppConfig):
        self.config = config
        self._user_cache: dict[str, int | None] = {}
        self._member_query_cache: dict[str, list[dict[str, Any]]] = {}

    @property
    def _is_central_mode(self) -> bool:
        return bool(
            self.config.gitlab_project_id
            and self.config.gitlab_issue_project_id
            and self.config.gitlab_issue_project_id != self.config.gitlab_project_id
        )

    @property
    def _repo_label(self) -> str | None:
        name = self.config.project_name.strip()
        if self._is_central_mode and name:
            return f"repo::{name}"
        return None

    @property
    def _issues_url(self) -> str:
        return (
            f"{self.config.gitlab_api_url}/projects/"
            f"{self.config.gitlab_issue_project_id}/issues"
        )

    @property
    def _members_url(self) -> str:
        return (
            f"{self.config.gitlab_api_url}/projects/"
            f"{self.config.gitlab_issue_project_id}/members/all"
        )

    @property
    def _headers(self) -> dict[str, str]:
        return {"PRIVATE-TOKEN": self.config.gitlab_issue_token}

    def fetch_open_issues(self) -> list[OpenReviewIssue]:
        """拉取当前项目尚未关闭的 AiR Issue（含已标误报项，供去重使用）"""
        if not self.config.gitlab_issue_configured:
            logger.debug("GitLab Issue 闭环未启用或配置不完整，跳过拉取历史 Issue")
            return []

        query_labels = [AIR_LABEL]
        if repo_label := self._repo_label:
            query_labels.append(repo_label)

        payload = self._request_json(
            "GET",
            self._issues_url,
            "历史 AiR Issue",
            params={
                "labels": ",".join(query_labels),
                "state": "opened",
                "per_page": 100,
                "order_by": "updated_at",
                "sort": "desc",
            },
        )
        if not isinstance(payload, list):
            return []

        issues: list[OpenReviewIssue] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            iid = item.get("iid")
            title = item.get("title")
            web_url = item.get("web_url")
            if not isinstance(iid, int) or not isinstance(title, str) or not isinstance(web_url, str):
                continue

            raw_labels = item.get("labels")
            labels = tuple(str(lbl) for lbl in raw_labels) if isinstance(raw_labels, list) else ()
            raw_description = item.get("description")
            description = raw_description if isinstance(raw_description, str) else ""
            meta = _parse_meta(description)

            file_path = str(meta.get("file") or "")
            raw_line = meta.get("line")
            line = raw_line if isinstance(raw_line, int) and raw_line > 0 else None
            severity = str(meta.get("severity") or _parse_severity_from_labels(list(labels)))
            branch = str(meta.get("branch") or "")
            commit_sha = str(meta.get("commit") or "")
            fingerprint = str(meta.get("fingerprint") or compute_fingerprint(file_path, title))
            card_track_id = str(meta.get("card_track_id") or "")

            issues.append(
                OpenReviewIssue(
                    iid=iid,
                    title=title,
                    web_url=web_url,
                    labels=labels,
                    severity=severity,
                    file_path=file_path,
                    line=line,
                    branch=branch,
                    commit_sha=commit_sha,
                    fingerprint=fingerprint,
                    summary=_extract_summary(description),
                    dismissed=DISMISSED_LABEL in labels,
                    card_track_id=card_track_id,
                )
            )

        logger.info("拉取到 %d 条未关闭 AiR Issue", len(issues))
        return issues

    def sync(
        self,
        result: ReviewResult,
        target: ReviewTarget,
        open_issues: list[OpenReviewIssue],
    ) -> IssueSyncReport:
        """同步本次审查结果：先自动关闭已修复 Issue，再为新高危问题建单"""
        report = IssueSyncReport()
        if not self.config.gitlab_issue_configured:
            return report

        active_by_iid = {item.iid: item for item in open_issues if not item.dismissed}
        seen_resolved: set[int] = set()
        for resolved in result.resolved_issues:
            if resolved.iid in seen_resolved:
                continue
            seen_resolved.add(resolved.iid)

            issue = active_by_iid.get(resolved.iid)
            if issue is None:
                logger.warning("跳过关闭不在活跃 AiR Issue 列表中的 #%d", resolved.iid)
                continue

            if self._close_issue(issue, resolved.reason, target):
                report.closed.append(
                    IssueRef(
                        iid=issue.iid,
                        title=issue.title,
                        web_url=issue.web_url,
                        severity=issue.severity,
                        reason=resolved.reason,
                    )
                )

        existing_iids = {item.iid for item in open_issues}
        existing_fingerprints = {item.fingerprint for item in open_issues if item.fingerprint}
        assignee_ids: list[int] | None = None

        for comment in result.comments:
            if not meets_severity(comment.severity, self.config.gitlab_issue_min_severity):
                continue

            if comment.existing_issue_iid is not None and comment.existing_issue_iid in existing_iids:
                report.skipped_duplicate += 1
                continue

            short_title = extract_comment_title(comment)
            file_path = comment.new_path or comment.old_path or ""
            fingerprint = compute_fingerprint(file_path, short_title)
            if fingerprint in existing_fingerprints:
                report.skipped_duplicate += 1
                continue

            if assignee_ids is None:
                assignee_ids = self._resolve_assignee_ids(target)

            created = self._create_issue(
                comment=comment,
                short_title=short_title,
                file_path=file_path,
                fingerprint=fingerprint,
                target=target,
                assignee_ids=assignee_ids,
            )
            if created is not None:
                report.created.append(created)
                existing_fingerprints.add(fingerprint)

        return report

    def attach_card_track_id(self, issue_iid: int, card_track_id: str) -> bool:
        """将已发送的钉钉互动卡片 outTrackId 写回 Issue 元数据"""
        track_id = card_track_id.strip()
        if not self.config.gitlab_issue_configured or not track_id:
            return False

        issue = self._request_json(
            "GET",
            f"{self._issues_url}/{issue_iid}",
            f"读取 Issue #{issue_iid} 元数据",
        )
        if not isinstance(issue, dict):
            return False

        raw_desc = issue.get("description")
        description = raw_desc if isinstance(raw_desc, str) else ""
        meta = _parse_meta(description) or {"v": 1}
        meta["card_track_id"] = track_id
        meta_line = f"<!-- air:meta {json.dumps(meta, ensure_ascii=False, separators=(',', ':'))} -->"

        if _META_RE.search(description):
            new_description = _META_RE.sub(lambda _: meta_line, description, count=1)
        elif description.strip():
            new_description = f"{description.rstrip()}\n\n{meta_line}"
        else:
            new_description = meta_line

        updated = self._request_json(
            "PUT",
            f"{self._issues_url}/{issue_iid}",
            f"写入 Issue #{issue_iid} 卡片追踪 ID",
            json_body={"description": new_description},
        )
        return isinstance(updated, dict)

    def _close_issue(self, issue: OpenReviewIssue, reason: str, target: ReviewTarget) -> bool:
        sha = target.after_sha
        short_sha = sha[:8] if sha else ""
        if short_sha and self.config.gitlab_project_url:
            commit_ref = f"[`{short_sha}`]({self.config.gitlab_project_url}/-/commit/{sha})"
        elif short_sha:
            commit_ref = f"`{short_sha}`"
        else:
            commit_ref = "最新提交"

        note_body = (
            f"{_AI_NOTICE}\n\n"
            f"AiR 已在提交 {commit_ref} 中复核确认该问题已修复，自动关闭 Issue。\n\n"
            f"- **复核说明**：{reason}"
        )
        self._request_json(
            "POST",
            f"{self._issues_url}/{issue.iid}/notes",
            f"Issue #{issue.iid} 复核评论",
            json_body={"body": note_body},
        )

        closed = self._request_json(
            "PUT",
            f"{self._issues_url}/{issue.iid}",
            f"关闭 Issue #{issue.iid}",
            json_body={"state_event": "close", "remove_labels": OPEN_LABEL},
        )
        return isinstance(closed, dict)

    def _create_issue(
        self,
        comment: ReviewComment,
        short_title: str,
        file_path: str,
        fingerprint: str,
        target: ReviewTarget,
        assignee_ids: list[int],
    ) -> IssueRef | None:
        labels = [AIR_LABEL, OPEN_LABEL, f"severity::{comment.severity}"]
        if repo_label := self._repo_label:
            labels.append(repo_label)

        issue_title = f"[AiR][{comment.severity}] {short_title}"
        description = self._build_issue_description(
            comment=comment,
            file_path=file_path,
            fingerprint=fingerprint,
            target=target,
        )
        payload: dict[str, Any] = {
            "title": issue_title,
            "description": description,
            "labels": ",".join(labels),
        }
        if assignee_ids:
            payload["assignee_ids"] = assignee_ids

        created, status_code = self._request_json_with_status(
            "POST",
            self._issues_url,
            "创建审查 Issue",
            json_body=payload,
        )
        if created is None and assignee_ids and status_code is not None and 400 <= status_code < 500:
            logger.warning(
                "带 assignee_ids=%s 创建 Issue 失败（HTTP %d），去掉指派人重试",
                assignee_ids,
                status_code,
            )
            retry_payload = {k: v for k, v in payload.items() if k != "assignee_ids"}
            created, _ = self._request_json_with_status(
                "POST",
                self._issues_url,
                "创建审查 Issue（无指派重试）",
                json_body=retry_payload,
            )

        if not isinstance(created, dict):
            return None
        iid = created.get("iid")
        web_url = created.get("web_url")
        if not isinstance(iid, int) or not isinstance(web_url, str):
            logger.error("GitLab 创建 Issue 响应缺少 iid 或 web_url")
            return None

        return IssueRef(
            iid=iid,
            title=issue_title,
            web_url=web_url,
            severity=comment.severity,
        )

    def _build_issue_description(
        self,
        comment: ReviewComment,
        file_path: str,
        fingerprint: str,
        target: ReviewTarget,
    ) -> str:
        start_num = _line_number(comment.start_line)
        end_num = _line_number(comment.end_line)
        sha = target.after_sha
        short_sha = sha[:8] if sha else ""
        branch = self.config.gitlab_commit_branch
        project_url = self.config.gitlab_project_url

        if short_sha and project_url:
            commit_text = f"[`{short_sha}`]({project_url}/-/commit/{sha})"
        elif short_sha:
            commit_text = f"`{short_sha}`"
        else:
            commit_text = "(未知)"

        location_text = "(全局 / 未定位到具体行)"
        if file_path:
            if start_num is not None and end_num is not None and end_num != start_num:
                anchor = f"#L{start_num}-{end_num}"
                display = f"`{file_path}:{start_num}-{end_num}`"
            elif start_num is not None:
                anchor = f"#L{start_num}"
                display = f"`{file_path}:{start_num}`"
            else:
                anchor = ""
                display = f"`{file_path}`"

            if project_url and sha:
                location_text = f"[{display.strip('`')}]({project_url}/-/blob/{sha}/{file_path}{anchor})"
            else:
                location_text = display

        authors: list[str] = []
        for ci in target.commit_infos:
            label = f"{ci.author} ({ci.email})" if ci.email else ci.author
            if label and label not in authors:
                authors.append(label)

        lines = [
            _AI_NOTICE,
            "",
            f"- **项目**：`{self.config.project_name}`",
            f"- **严重级别**：`{comment.severity}`",
        ]
        if branch:
            lines.append(f"- **分支**：`{branch}`")
        lines.append(f"- **提交**：{commit_text}")
        lines.append(f"- **代码位置**：{location_text}")
        if authors:
            lines.append(f"- **提交人**：{', '.join(authors)}")
        if self.config.gitlab_merge_request_iid and project_url:
            lines.append(
                f"- **关联 MR**：[!{self.config.gitlab_merge_request_iid}]"
                f"({project_url}/-/merge_requests/{self.config.gitlab_merge_request_iid})"
            )

        lines.extend([
            "",
            "### 问题描述",
            "",
            comment.body.strip(),
            "",
            f"> 如确认属于误报，请添加标签 `{DISMISSED_LABEL}` 并说明原因；修复后再次提交代码，AiR 将自动复核并关闭本 Issue。",
        ])

        meta = {
            "v": 1,
            "fingerprint": fingerprint,
            "repo": self.config.project_name,
            "branch": branch,
            "file": file_path,
            "line": start_num,
            "severity": comment.severity,
            "commit": sha,
        }
        lines.extend(["", f"<!-- air:meta {json.dumps(meta, ensure_ascii=False, separators=(',', ':'))} -->"])
        return "\n".join(lines)

    def _resolve_assignee_ids(self, target: ReviewTarget) -> list[int]:
        contacts: list[Contact] = []
        matched_contacts: list[Contact] = []
        if self.config.contacts_json:
            try:
                contacts = parse_contacts(self.config.contacts_json)
            except json.JSONDecodeError:
                logger.warning("AIR_CONTACTS JSON 格式无效，跳过自动指派匹配")
                contacts = []
            else:
                matched_contacts = resolve_contacts(contacts, target.commit_infos)

        # 1. 优先使用 AIR_CONTACTS 显式配置的 gitlab_username
        for contact in matched_contacts:
            if contact.gitlab_username:
                user_id = self._lookup_user_by_username(contact.gitlab_username)
                if user_id is not None:
                    return [user_id]

        # 2. 优先在项目成员（/members/all）中按姓名与邮箱前缀匹配，兼容非管理员 Token 与未公开邮箱
        email_hints: list[str] = []
        for ci in reversed(target.commit_infos):
            if ci.email and ci.email not in email_hints:
                email_hints.append(ci.email)
        for contact in matched_contacts:
            if contact.email and contact.email not in email_hints:
                email_hints.append(contact.email)

        member_queries: list[str] = []
        for ci in reversed(target.commit_infos):
            self._append_unique(member_queries, ci.author)
        for contact in matched_contacts:
            self._append_unique(member_queries, contact.name)
            for literal in _extract_plain_regex_terms(contact.regex):
                self._append_unique(member_queries, literal)
        for email in email_hints:
            local = email.split("@", 1)[0].strip()
            self._append_unique(member_queries, local)

        for query in member_queries:
            user_id = self._lookup_project_member(query, email_hints=email_hints)
            if user_id is not None:
                logger.info("通过项目成员匹配到 Issue 指派人：query=%s -> user_id=%d", query, user_id)
                return [user_id]

        # 3. 兜底使用全局邮箱查询（适用于公开邮箱或管理员 Token）
        for email in email_hints:
            user_id = self._lookup_user_by_email(email)
            if user_id is not None:
                return [user_id]

        return []

    @staticmethod
    def _append_unique(items: list[str], value: str) -> None:
        cleaned = value.strip()
        if cleaned and cleaned not in items:
            items.append(cleaned)

    def _query_project_members(self, query: str) -> list[dict[str, Any]]:
        norm = query.strip().lower()
        if not norm:
            return []
        if norm in self._member_query_cache:
            return self._member_query_cache[norm]

        payload = self._request_json(
            "GET",
            self._members_url,
            f"查询项目成员 {query}",
            params={"query": query.strip(), "per_page": 20},
        )
        members: list[dict[str, Any]] = []
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                state = str(item.get("state") or "active").strip().lower()
                if state and state != "active":
                    continue
                members.append(item)

        self._member_query_cache[norm] = members
        return members

    def _lookup_project_member(
        self,
        query: str,
        *,
        email_hints: list[str] | None = None,
    ) -> int | None:
        norm = query.strip().lower()
        if not norm:
            return None
        members = self._query_project_members(query)
        if not members:
            return None

        # 1) username 完全匹配
        exact_username = [
            m for m in members
            if isinstance(m.get("id"), int)
            and str(m.get("username") or "").strip().lower() == norm
        ]
        if len(exact_username) == 1:
            return int(exact_username[0]["id"])

        # 2) username 末段匹配（如 lihw -> nhsoft.lihw）
        suffix_matches = [
            m for m in members
            if isinstance(m.get("id"), int)
            and str(m.get("username") or "").strip().lower().endswith(f".{norm}")
        ]
        if len(suffix_matches) == 1:
            return int(suffix_matches[0]["id"])

        # 3) 显示姓名（name）完全匹配；同项目重名时按邮箱前缀消歧
        exact_name = [
            m for m in members
            if isinstance(m.get("id"), int)
            and str(m.get("name") or "").strip().lower() == norm
        ]
        if len(exact_name) == 1:
            return int(exact_name[0]["id"])
        if len(exact_name) > 1 and email_hints:
            disambiguated = _disambiguate_by_email(exact_name, email_hints)
            if disambiguated is not None:
                return disambiguated
            logger.warning("项目内存在多个同名成员 '%s' 且无法通过邮箱消歧，跳过自动指派", query)

        return None

    def _lookup_user_by_username(self, username: str) -> int | None:
        norm = username.strip().lower()
        if not norm:
            return None
        cache_key = f"username:{norm}"
        if cache_key in self._user_cache:
            return self._user_cache[cache_key]

        payload = self._request_json(
            "GET",
            f"{self.config.gitlab_api_url}/users",
            f"查询 GitLab 用户 {username}",
            params={"username": username.strip()},
        )
        user_id: int | None = None
        if isinstance(payload, list):
            for user in payload:
                if isinstance(user, dict) and str(user.get("username", "")).lower() == norm:
                    raw_id = user.get("id")
                    if isinstance(raw_id, int):
                        user_id = raw_id
                        break

        self._user_cache[cache_key] = user_id
        return user_id

    def _lookup_user_by_email(self, email: str) -> int | None:
        norm = email.strip().lower()
        if not norm:
            return None
        cache_key = f"email:{norm}"
        if cache_key in self._user_cache:
            return self._user_cache[cache_key]

        payload = self._request_json(
            "GET",
            f"{self.config.gitlab_api_url}/users",
            f"按邮箱查询 GitLab 用户 {email}",
            params={"search": email.strip()},
        )
        user_id: int | None = None
        if isinstance(payload, list):
            for user in payload:
                if not isinstance(user, dict):
                    continue
                candidates = (
                    user.get("email"),
                    user.get("commit_email"),
                    user.get("public_email"),
                    user.get("username"),
                )
                if any(isinstance(val, str) and val.strip().lower() == norm for val in candidates):
                    raw_id = user.get("id")
                    if isinstance(raw_id, int):
                        user_id = raw_id
                        break

        self._user_cache[cache_key] = user_id
        return user_id

    def _request_json(
        self,
        method: str,
        url: str,
        description: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> object | None:
        data, _ = self._request_json_with_status(
            method,
            url,
            description,
            params=params,
            json_body=json_body,
        )
        return data

    def _request_json_with_status(
        self,
        method: str,
        url: str,
        description: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[object | None, int | None]:
        try:
            response = requests.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=self._headers,
                timeout=30,
            )
        except requests.RequestException as exc:
            logger.error("GitLab %s失败：%s", description, exc)
            return None, None

        if not 200 <= response.status_code < 300:
            logger.error(
                "GitLab %s失败：HTTP %d，响应=%s",
                description,
                response.status_code,
                str(response.text)[:200],
            )
            return None, response.status_code

        try:
            return response.json(), response.status_code
        except ValueError:
            logger.error("GitLab %s响应不是有效 JSON", description)
            return None, response.status_code
