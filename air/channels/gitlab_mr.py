from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import logging
import re
from typing import TYPE_CHECKING, Any

import requests

from air.config import AppConfig
from air.models import ReviewComment, ReviewLine, ReviewResult
from air.mr_review import (
    comment_line,
    compute_finding_fingerprint,
    format_mr_meta,
)
from air.target import ReviewTarget

if TYPE_CHECKING:
    from air.mr_review import MrReviewContext

logger = logging.getLogger(__name__)

_HUNK_RE = re.compile(
    r"^@@ -(?P<old>\d+)(?:,\d+)? \+(?P<new>\d+)(?:,\d+)? @@"
)
_AI_NOTICE = (
    "> 本评论由 **AiR** 自动生成并发布。GitLab 显示的评论用户仅为 "
    "Access Token 所属账号，不代表该用户本人发布。"
)


@dataclass(frozen=True)
class _DiffRefs:
    version_id: str | int
    base_sha: str
    start_sha: str
    head_sha: str


@dataclass(frozen=True)
class _DiffLine:
    old_line: int | None
    new_line: int | None
    line_type: str
    hunk: int
    index: int
    line_code: str


def _parse_diff_lines(diff: str, file_path: str) -> list[_DiffLine]:
    """解析 GitLab unified diff，保留生成 line_code 所需的双侧游标。"""
    file_hash = hashlib.sha1(file_path.encode()).hexdigest()
    lines: list[_DiffLine] = []
    old_position = 0
    new_position = 0
    hunk = 0
    in_hunk = False

    for raw_line in diff.splitlines():
        if match := _HUNK_RE.match(raw_line):
            old_position = int(match.group("old"))
            new_position = int(match.group("new"))
            hunk += 1
            in_hunk = True
            continue

        if not in_hunk or raw_line.startswith("\\"):
            continue

        prefix = raw_line[:1]
        line_old_position = old_position
        line_new_position = new_position
        if prefix == "+":
            old_line = None
            new_line = new_position
            line_type = "new"
            new_position += 1
        elif prefix == "-":
            old_line = old_position
            new_line = None
            line_type = "old"
            old_position += 1
        elif prefix == " ":
            old_line = old_position
            new_line = new_position
            line_type = "old"
            old_position += 1
            new_position += 1
        else:
            continue

        lines.append(_DiffLine(
            old_line=old_line,
            new_line=new_line,
            line_type=line_type,
            hunk=hunk,
            index=len(lines),
            line_code=f"{file_hash}_{line_old_position}_{line_new_position}",
        ))

    return lines


def _find_diff_line(lines: list[_DiffLine], target: ReviewLine) -> _DiffLine | None:
    return next((
        line for line in lines
        if line.old_line == target.old_line and line.new_line == target.new_line
    ), None)


def _line_payload(line: _DiffLine) -> dict[str, object]:
    payload: dict[str, object] = {
        "line_code": line.line_code,
        "type": line.line_type,
    }
    if line.old_line is not None:
        payload["old_line"] = line.old_line
    if line.new_line is not None:
        payload["new_line"] = line.new_line
    return payload


def _build_line_range(
    comment: ReviewComment,
    diffs: list[dict[str, Any]],
) -> dict[str, dict[str, object]] | None:
    """验证多行范围并构造 GitLab line_range。"""
    if not comment.is_multiline or comment.start_line is None or comment.end_line is None:
        return None

    diff_file = next((
        item for item in diffs
        if item.get("old_path") == comment.old_path
        and item.get("new_path") == comment.new_path
    ), None)
    if not diff_file or diff_file.get("collapsed") or diff_file.get("too_large"):
        return None

    raw_diff = diff_file.get("diff")
    if not isinstance(raw_diff, str) or not raw_diff:
        return None

    lines = _parse_diff_lines(raw_diff, comment.new_path or "")
    start = _find_diff_line(lines, comment.start_line)
    end = _find_diff_line(lines, comment.end_line)
    if start is None or end is None:
        return None
    if start.hunk != end.hunk or start.index >= end.index:
        return None

    return {
        "start": _line_payload(start),
        "end": _line_payload(end),
    }


def _review_line_payload(line: ReviewLine) -> dict[str, int]:
    payload: dict[str, int] = {}
    if line.old_line is not None:
        payload["old_line"] = line.old_line
    if line.new_line is not None:
        payload["new_line"] = line.new_line
    return payload


def _format_note(body: str) -> str:
    return f"## AiR Code Review\n\n{_AI_NOTICE}\n\n{body}"


def _format_discussion(body: str) -> str:
    return f"{_AI_NOTICE}\n\n{body}"


def _format_review_line(line: ReviewLine) -> str:
    parts: list[str] = []
    if line.old_line is not None:
        parts.append(f"旧文件第 {line.old_line} 行")
    if line.new_line is not None:
        parts.append(f"新文件第 {line.new_line} 行")
    return " / ".join(parts)


def _format_fallback(comment: ReviewComment) -> str:
    if comment.start_line is None:
        return comment.body

    if comment.old_path == comment.new_path:
        path = f"`{comment.new_path}`"
    else:
        path = f"`{comment.old_path}` -> `{comment.new_path}`"

    location = _format_review_line(comment.start_line)
    if comment.is_multiline and comment.end_line is not None:
        location = f"{location} 至 {_format_review_line(comment.end_line)}"

    return (
        f"{comment.body}\n\n"
        f"> GitLab 行内定位失败，已降级为普通评论。原定位：{path}，{location}。"
    )


def _comment_title(comment: ReviewComment, max_len: int = 60) -> str:
    raw = (comment.title or "").strip()
    if not raw:
        for line in comment.body.splitlines():
            candidate = line.strip().lstrip("#*- >`").strip()
            if candidate:
                raw = candidate
                break
    cleaned = re.sub(r"\s+", " ", raw).strip() or "代码审查问题"
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 1].rstrip()}…"


def _format_comment_loc_label(comment: ReviewComment) -> str:
    path = (comment.new_path or comment.old_path or "").strip()
    if not path:
        return ""
    if comment.start_line is None:
        return path
    start = comment.start_line.new_line or comment.start_line.old_line
    if comment.end_line is not None and comment.end_line != comment.start_line:
        end = comment.end_line.new_line or comment.end_line.old_line
        if start and end:
            return f"{path}:{start}-{end}"
    return f"{path}:{start}" if start else path


def _format_important_body(comment: ReviewComment, body_text: str, meta_comment: str) -> str:
    badge = "🔴 BLOCKER" if comment.severity == "blocker" else "🟠 MAJOR"
    header = f"**[重要问题 · {badge}]** · 请修复并 Resolve 本线程后方可合入"
    return f"{header}\n\n{body_text.strip()}\n\n{meta_comment}"


def _format_minor_section(comments: list[ReviewComment]) -> str:
    items: list[str] = ["### 小问题（建议项，不阻塞合入）"]
    for idx, comment in enumerate(comments, 1):
        loc = _format_comment_loc_label(comment)
        cat = f" `{comment.category}`" if comment.category else ""
        loc_part = f" `{loc}`" if loc else ""
        items.append(f"**{idx}. ⚪ MINOR**{cat}{loc_part}\n\n{comment.body.strip()}")
    return "\n\n---\n\n".join(items)


def _extract_next_page(response: requests.Response) -> int | None:
    headers = getattr(response, "headers", None)
    if not isinstance(headers, Mapping):
        return None
    raw = headers.get("X-Next-Page") or headers.get("x-next-page")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.isdigit():
            value = int(stripped)
            return value if value > 0 else None
    return None


class GitLabChannel:
    """GitLab Merge Request 评论推送渠道"""

    def __init__(self, config: AppConfig):
        self.config = config

    @property
    def _merge_request_url(self) -> str:
        return (
            f"{self.config.gitlab_api_url}/projects/{self.config.gitlab_project_id}"
            f"/merge_requests/{self.config.gitlab_merge_request_iid}"
        )

    @property
    def _headers(self) -> dict[str, str]:
        return {"PRIVATE-TOKEN": self.config.gitlab_token}

    def fetch_mr_info(self) -> dict[str, Any] | None:
        """获取 MR 标题、描述与 diff_refs 上下文"""
        if not self.config.gitlab_mr_configured:
            return None
        payload = self._get_json(self._merge_request_url, "MR 详情")
        if payload is None:
            return None
        if not isinstance(payload, dict):
            logger.error("GitLab MR 详情响应格式无效")
            return None
        return payload

    def fetch_mr_discussions(self) -> list[dict[str, Any]] | None:
        """分页获取 MR 历史讨论线程列表"""
        if not self.config.gitlab_mr_configured:
            return None
        return self._get_paginated_list(
            f"{self._merge_request_url}/discussions",
            "MR 讨论列表",
        )

    def fetch_mr_pipelines(self) -> list[dict[str, Any]] | None:
        """分页获取 MR 历史流水线列表"""
        if not self.config.gitlab_mr_configured:
            return None
        return self._get_paginated_list(
            f"{self._merge_request_url}/pipelines",
            "MR 流水线列表",
        )

    def fetch_pipeline_succeeded_job_names(self, pipeline_id: int | str) -> set[str] | None:
        """获取指定流水线中已成功运行的 Job 名称集合"""
        if not self.config.gitlab_mr_configured:
            return None
        url = (
            f"{self.config.gitlab_api_url}/projects/{self.config.gitlab_project_id}"
            f"/pipelines/{pipeline_id}/jobs"
        )
        payload = self._get_json(
            url,
            f"流水线 {pipeline_id} 成功作业列表",
            params={"scope[]": "success", "per_page": 100},
        )
        if payload is None:
            return None
        if not isinstance(payload, list):
            logger.error("GitLab 流水线作业列表响应格式无效")
            return None
        return {
            str(job["name"]).strip()
            for job in payload
            if isinstance(job, dict) and str(job.get("name") or "").strip()
        }

    def send(
        self,
        result: ReviewResult,
        *,
        mr_context: "MrReviewContext | None" = None,
    ) -> bool:
        if not self.config.gitlab_merge_request_iid:
            logger.info("当前不是 Merge Request Pipeline，跳过 GitLab 评论")
            return False

        if not all((
            self.config.gitlab_api_url,
            self.config.gitlab_token,
            self.config.gitlab_project_id,
        )):
            logger.warning("GitLab MR 评论配置不完整，跳过发送")
            return False

        if not result.comments:
            logger.info("本次审查未发现问题，跳过 GitLab MR 评论")
            return False

        important_comments = [
            comment for comment in result.comments if comment.severity in ("blocker", "major")
        ]
        minor_comments = [
            comment for comment in result.comments if comment.severity == "minor"
        ]

        round_number = mr_context.round_number if mr_context is not None else 1
        review_mode = mr_context.review_mode if mr_context is not None else "full"
        context_head_sha = mr_context.effective_target.after_sha if mr_context is not None else ""
        base_sha = mr_context.current_base_sha if mr_context is not None else ""
        pipeline_id = self.config.gitlab_pipeline_id

        refs: _DiffRefs | None = None
        diffs: list[dict[str, Any]] | None = None
        if any(comment.is_inline for comment in important_comments):
            refs = self._get_latest_diff_refs()
            if refs is not None and any(comment.is_multiline for comment in important_comments):
                diffs = self._get_version_diffs(refs.version_id)

        head_sha = context_head_sha or (refs.head_sha if refs is not None else "")
        effective_base_sha = base_sha or (refs.base_sha if refs is not None else "")

        important_ok_count = 0
        for comment in important_comments:
            path = (comment.new_path or comment.old_path or "").strip()
            line = comment_line(comment)
            title = _comment_title(comment)
            fingerprint = compute_finding_fingerprint(path, title or comment.body)
            meta_comment = format_mr_meta({
                "v": 1,
                "kind": "mr_finding",
                "round": round_number,
                "mode": review_mode,
                "head_sha": head_sha,
                "base_sha": effective_base_sha,
                "pipeline_id": pipeline_id,
                "fingerprint": fingerprint,
                "severity": comment.severity,
                "category": comment.category,
                "path": path,
                "line": line,
                "title": title,
            })

            posted_inline = False
            if comment.is_inline and refs is not None:
                position = self._build_position(comment, refs, diffs)
                if position is not None:
                    inline_body = _format_important_body(comment, comment.body, meta_comment)
                    posted_inline = self._post_discussion(inline_body, position)

            if posted_inline:
                important_ok_count += 1
                continue

            fallback_text = _format_fallback(comment) if comment.is_inline else comment.body
            general_body = _format_important_body(comment, fallback_text, meta_comment)
            if self._post_general_discussion(general_body):
                important_ok_count += 1

        is_over_limit = mr_context is not None and mr_context.is_over_round_limit
        note_needed = bool(minor_comments) or is_over_limit
        if not note_needed:
            return important_ok_count > 0

        note_sections: list[str] = []
        if is_over_limit and mr_context is not None:
            if mr_context.review_mode == "incremental" and mr_context.last_reviewed_sha:
                scope_hint = (
                    f"当前已切换为仅针对新增代码（`{mr_context.last_reviewed_sha[:8]}.."
                    f"{mr_context.effective_target.after_sha[:8]}`）进行增量审查。"
                )
            elif mr_context.fallback_reason:
                scope_hint = f"本次增量切换已回退全量审查（{mr_context.fallback_reason}）。"
            else:
                scope_hint = "当前处于多轮复审阶段。"
            note_sections.append(
                f"> ⚠️ **第 {round_number} 轮审查提醒（已超过 {mr_context.incremental_after_rounds} 轮）**："
                f"本 MR 已连续触发 {round_number} 轮审查，{scope_hint}"
                "建议暂停局部修补，整体反思实现思路或转由人工评审。"
            )

        unresolved = mr_context.unresolved_comments if mr_context is not None else []
        if mr_context is not None or (important_comments and minor_comments):
            note_sections.append(
                f"**问题分类概览（第 {round_number} 轮）**："
                f"重要问题 **{len(important_comments)}** 条（已创建可解决线程，需全部处理后方可合入） · "
                f"小问题 **{len(minor_comments)}** 条 · "
                f"已有待处理问题 **{len(unresolved)}** 条"
            )

        if minor_comments:
            note_sections.append(_format_minor_section(minor_comments))

        if unresolved:
            shown_unresolved = unresolved[:10]
            unresolved_lines = ["### 已有待处理问题（历史未解决线程）"]
            for item in shown_unresolved:
                loc = item.file_path or "(全局)"
                if item.line:
                    loc = f"{loc}:{item.line}"
                round_label = f"第 {item.round_number} 轮提出" if item.round_number > 0 else "历史轮次提出"
                title = item.title or item.body_excerpt or "(无标题)"
                unresolved_lines.append(f"- `{loc}` {title}（{round_label}）")
            if len(unresolved) > len(shown_unresolved):
                unresolved_lines.append(
                    f"- 另有 {len(unresolved) - len(shown_unresolved)} 条历史未解决线程请在 MR Discussions 中查看。"
                )
            note_sections.append("\n".join(unresolved_lines))

        minor_findings_meta = [
            {
                "fingerprint": compute_finding_fingerprint(
                    (comment.new_path or comment.old_path or "").strip(),
                    _comment_title(comment) or comment.body,
                ),
                "severity": comment.severity,
                "category": comment.category,
                "path": (comment.new_path or comment.old_path or "").strip(),
                "line": comment_line(comment),
                "title": _comment_title(comment),
            }
            for comment in minor_comments
        ]
        note_meta = format_mr_meta({
            "v": 1,
            "kind": "mr_note",
            "round": round_number,
            "mode": review_mode,
            "head_sha": head_sha,
            "base_sha": effective_base_sha,
            "pipeline_id": pipeline_id,
            "findings": minor_findings_meta,
        })
        note_sections.append(note_meta)

        note_ok = self._post_note("\n\n---\n\n".join(note_sections))
        if important_comments:
            return note_ok or important_ok_count > 0
        return note_ok

    def _build_position(
        self,
        comment: ReviewComment,
        refs: _DiffRefs,
        diffs: list[dict[str, Any]] | None,
    ) -> dict[str, object] | None:
        if comment.start_line is None:
            return None

        anchor = comment.end_line if comment.is_multiline else comment.start_line
        if anchor is None:
            return None

        position: dict[str, object] = {
            "position_type": "text",
            "base_sha": refs.base_sha,
            "start_sha": refs.start_sha,
            "head_sha": refs.head_sha,
            "old_path": comment.old_path,
            "new_path": comment.new_path,
            **_review_line_payload(anchor),
        }

        if comment.is_multiline:
            if diffs is None:
                logger.warning("GitLab MR diff 内容不可用，多行评论降级")
                return None
            line_range = _build_line_range(comment, diffs)
            if line_range is None:
                logger.warning(
                    "GitLab 多行评论定位无效，准备降级：old_path=%s, new_path=%s",
                    comment.old_path,
                    comment.new_path,
                )
                return None
            position["line_range"] = line_range

        return position

    def _get_latest_diff_refs(self) -> _DiffRefs | None:
        payload = self._get_json(f"{self._merge_request_url}/versions", "MR diff version")
        if payload is None:
            return None
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            logger.error("GitLab MR diff version 响应格式无效")
            return None

        latest = payload[0]
        version_id = latest.get("id")
        base_sha = latest.get("base_commit_sha")
        start_sha = latest.get("start_commit_sha")
        head_sha = latest.get("head_commit_sha")
        if (
            not isinstance(version_id, (str, int))
            or not isinstance(base_sha, str)
            or not isinstance(start_sha, str)
            or not isinstance(head_sha, str)
            or not all((base_sha, start_sha, head_sha))
        ):
            logger.error("GitLab MR diff version 缺少必要字段")
            return None

        return _DiffRefs(version_id, base_sha, start_sha, head_sha)

    def _get_version_diffs(self, version_id: str | int) -> list[dict[str, Any]] | None:
        payload = self._get_json(
            f"{self._merge_request_url}/versions/{version_id}",
            "MR diff 内容",
        )
        if payload is None:
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("diffs"), list):
            logger.error("GitLab MR diff 内容响应格式无效")
            return None
        return [item for item in payload["diffs"] if isinstance(item, dict)]

    def _fetch_json_response(
        self,
        url: str,
        description: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> tuple[object | None, requests.Response | None]:
        try:
            if params is None:
                response = requests.get(url, headers=self._headers, timeout=30)
            else:
                response = requests.get(url, headers=self._headers, params=params, timeout=30)
        except requests.RequestException as exc:
            logger.error("GitLab %s获取失败：%s", description, exc)
            return None, None

        if not 200 <= response.status_code < 300:
            logger.error(
                "GitLab %s获取失败：HTTP %d，响应=%s",
                description,
                response.status_code,
                str(response.text)[:200],
            )
            return None, None

        try:
            return response.json(), response
        except ValueError:
            logger.error("GitLab %s响应不是有效 JSON", description)
            return None, None

    def _get_json(
        self,
        url: str,
        description: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> object | None:
        payload, _ = self._fetch_json_response(url, description, params=params)
        return payload

    def _get_paginated_list(
        self,
        url: str,
        description: str,
        *,
        params: dict[str, Any] | None = None,
        max_pages: int = 10,
    ) -> list[dict[str, Any]] | None:
        items: list[dict[str, Any]] = []
        page = 1
        while page <= max_pages:
            req_params = {**(params or {}), "per_page": 100, "page": page}
            payload, response = self._fetch_json_response(
                url,
                f"{description}（第 {page} 页）",
                params=req_params,
            )
            if payload is None or response is None:
                return None

            if not isinstance(payload, list):
                logger.error("GitLab %s响应格式无效（第 %d 页）", description, page)
                return None

            items.extend(item for item in payload if isinstance(item, dict))
            next_page = _extract_next_page(response)
            if next_page is None or next_page <= page:
                break
            page = next_page

        return items

    def send_commit_comment(self, result: ReviewResult, target: ReviewTarget) -> bool:
        """非 MR 模式下将 OCR 完整审查原文发布为目标 commit 评论"""
        if self.config.gitlab_merge_request_iid:
            return False

        if not result.comments:
            logger.info("本次审查未发现问题，跳过 GitLab Commit 评论")
            return False

        if not target.after_sha:
            logger.warning("缺少 commit SHA，跳过 GitLab Commit 评论")
            return False

        if not all((
            self.config.gitlab_api_url,
            self.config.gitlab_token,
            self.config.gitlab_project_id,
        )):
            logger.debug("GitLab Commit 评论配置不完整，跳过发送")
            return False

        report = result.raw_report.strip() or result.body.strip()
        if not report:
            logger.info("OCR 审查正文为空，跳过 GitLab Commit 评论")
            return False

        parts = ["## AiR Code Review（OCR 原文）", _AI_NOTICE]
        if target.has_range and target.before_sha:
            parts.append(
                f"审查区间：`{target.before_sha[:8]}..{target.after_sha[:8]}`（共 {len(target.commits)} 个提交）"
            )
        parts.append(report)
        note = "\n\n".join(parts)

        url = (
            f"{self.config.gitlab_api_url}/projects/{self.config.gitlab_project_id}"
            f"/repository/commits/{target.after_sha}/comments"
        )
        logger.info("准备发布 GitLab Commit 评论：sha=%s, note=%d字符", target.after_sha[:8], len(note))
        return self._post_json(url, {"note": note}, "Commit 评论")

    def _post_discussion(self, body: str, position: dict[str, object]) -> bool:
        logger.info(
            "准备发布 GitLab MR 行内评论：old_path=%s, new_path=%s",
            position.get("old_path"),
            position.get("new_path"),
        )
        return self._post_json(
            f"{self._merge_request_url}/discussions",
            {"body": _format_discussion(body), "position": position},
            "MR 行内评论",
        )

    def _post_general_discussion(self, body: str) -> bool:
        logger.info("准备发布 GitLab MR 可解决普通线程：body=%d字符", len(body))
        return self._post_json(
            f"{self._merge_request_url}/discussions",
            {"body": _format_discussion(body)},
            "MR 可解决讨论",
        )

    def _post_note(self, body: str) -> bool:
        formatted_body = _format_note(body)
        logger.info("准备发布 GitLab MR 普通评论：body=%d字符", len(formatted_body))
        return self._post_json(
            f"{self._merge_request_url}/notes",
            {"body": formatted_body},
            "MR 普通评论",
        )

    def _post_json(self, url: str, payload: dict[str, Any], description: str) -> bool:
        try:
            response = requests.post(
                url,
                json=payload,
                headers=self._headers,
                timeout=30,
            )
        except requests.RequestException as exc:
            logger.error("GitLab %s发送失败：%s", description, exc)
            return False

        if 200 <= response.status_code < 300:
            logger.info("GitLab %s发送成功（HTTP %d）", description, response.status_code)
            return True

        logger.error(
            "GitLab %s发送失败：HTTP %d，响应=%s",
            description,
            response.status_code,
            str(response.text)[:200],
        )
        return False
