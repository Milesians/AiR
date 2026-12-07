import base64
import hashlib
import hmac
import json
import logging
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import requests

from air.channels.dingtalk_app import DingtalkAppClient, MentionMap
from air.channels.gitlab_issues import IssueSyncReport
from air.config import AppConfig, NotifyLevel
from air.contacts import AtResult, Contact, parse_contacts, resolve_at
from air.models import ReviewComment, ReviewResult, ReviewSeverity, meets_severity
from air.target import CommitInfo, ReviewTarget

if TYPE_CHECKING:
    from air.mr_review import HistoricalMrComment, MrReviewContext

logger = logging.getLogger(__name__)

_MAX_COMMITS_SHOWN = 5

_SEVERITY_RANK: dict[ReviewSeverity, int] = {
    "blocker": 0,
    "major": 1,
    "minor": 2,
}

_SEVERITY_BADGE: dict[ReviewSeverity, str] = {
    "blocker": "🔴 阻塞",
    "major": "🟠 严重",
    "minor": "🟡 建议",
}

_SEVERITY_NAME: dict[ReviewSeverity, str] = {
    "blocker": "阻塞",
    "major": "严重",
    "minor": "建议",
}

_HEADER_EMOJI: dict[str, str] = {
    "blocker": "🔴",
    "major": "🟠",
    "minor": "🟡",
    "": "✅",
}

_TITLE_PREFIX: dict[str, str] = {
    "blocker": "[阻塞]",
    "major": "[严重]",
    "minor": "[建议]",
    "": "✅",
}

_CATEGORY_LABELS: dict[str, str] = {
    "bug": "缺陷",
    "security": "安全",
    "performance": "性能",
    "maintainability": "可维护性",
    "documentation": "文档",
    "style": "风格",
    "logic": "逻辑",
    "concurrency": "并发",
    "reliability": "可靠性",
    "correctness": "正确性",
    "error-handling": "异常处理",
    "error_handling": "异常处理",
    "testing": "测试",
    "test": "测试",
    "design": "设计",
    "architecture": "架构",
    "readability": "可读性",
    "refactor": "重构",
    "compatibility": "兼容性",
    "data": "数据",
    "database": "数据库",
    "sql": "SQL",
}


def _short_project_name(project_name: str) -> str:
    """提取简短仓库名（如 amazon-server/amazon-retail -> amazon-retail）"""
    cleaned = project_name.strip().strip("/")
    if not cleaned:
        return ""
    return cleaned.rsplit("/", 1)[-1]


def _highest_severity(result: ReviewResult) -> str:
    """提取评论中的最高严重级别（blocker / major / minor，无问题返回空串）"""
    if not result.comments:
        return ""
    if any(comment.severity == "blocker" for comment in result.comments):
        return "blocker"
    if any(comment.severity == "major" for comment in result.comments):
        return "major"
    return "minor"


def _build_title(result: ReviewResult, project_name: str = "") -> str:
    """构造钉钉会话列表预览标题"""
    severity = _highest_severity(result)
    prefix = _TITLE_PREFIX[severity]
    short_name = _short_project_name(project_name)
    if short_name:
        return f"{prefix} Code Review · {short_name}"
    return f"{prefix} Code Review"


def _format_category(category: str) -> str:
    """将常见英文分类映射为简洁中文标签"""
    cleaned = category.strip()
    if not cleaned:
        return ""
    return _CATEGORY_LABELS.get(cleaned.lower(), cleaned)


def _format_commit_line(ci: CommitInfo, gitlab_project_url: str = "") -> str:
    """渲染单条提交概览（不附带冗余时区时间戳）"""
    base_url = gitlab_project_url.strip().rstrip("/")
    sha_text = f"[{ci.short_sha}]({base_url}/-/commit/{ci.sha})" if base_url else ci.short_sha
    subject = " ".join(ci.subject.split())
    parts = [f"**{sha_text}**"]
    if subject:
        parts.append(subject)
    line = " ".join(parts)
    if ci.author.strip():
        line = f"{line} · {ci.author.strip()}"
    return line


def _format_stats_line(
    result: ReviewResult,
    mr_context: "MrReviewContext | None" = None,
) -> str:
    """渲染审查结论与非零级别统计行"""
    if mr_context is not None and mr_context.review_mode == "skip_no_changes":
        base = "无新增代码改动，已跳过重复审查"
        if mr_context.unresolved_comments:
            return f"{base} · 已有未解决问题 {len(mr_context.unresolved_comments)} 条"
        return base

    meta: list[str] = []
    if result.files_reviewed is not None:
        meta.append(f"{result.files_reviewed} 个文件")
    if result.elapsed.strip():
        meta.append(result.elapsed.strip())
    if mr_context is not None and mr_context.unresolved_comments:
        meta.append(f"已有未解决问题 {len(mr_context.unresolved_comments)} 条")

    if not result.comments:
        return f"审查通过，未发现问题 · {' · '.join(meta)}" if meta else "审查通过，未发现问题"

    counts: dict[ReviewSeverity, int] = {"blocker": 0, "major": 0, "minor": 0}
    for comment in result.comments:
        counts[comment.severity] += 1

    non_zero = [
        f"{_SEVERITY_NAME[sev]} {counts[sev]}"
        for sev in ("blocker", "major", "minor")
        if counts[sev] > 0
    ]
    breakdown = f"（{' · '.join(non_zero)}）" if non_zero else ""
    if meta:
        sep = "· " if breakdown else " · "
        return f"发现 **{len(result.comments)}** 条问题{breakdown}{sep}{' · '.join(meta)}"
    return f"发现 **{len(result.comments)}** 条问题{breakdown}"


def _collect_at_line(
    result: ReviewResult,
    target: ReviewTarget,
    at: AtResult | None,
    mentions: MentionMap | None,
    mention_by_id: bool,
) -> str:
    """收集并去重 @提醒文本；0 条问题时永远返回空串"""
    if not result.comments:
        return ""

    commit_tokens: list[str] = []
    seen: set[str] = set()

    def _add(token: str) -> None:
        if token and token not in seen:
            seen.add(token)
            commit_tokens.append(token)

    if mentions and mentions.commit_users:
        ordered_shas = [ci.sha for ci in target.commit_infos] or list(mentions.commit_users.keys())
        for sha in ordered_shas:
            for user in mentions.commit_users.get(sha, []):
                _add(f"@{user.userid}" if mention_by_id else f"@{user.name or user.userid}")
    elif at and at.commit_phones:
        ordered_shas = [ci.sha for ci in target.commit_infos] or list(at.commit_phones.keys())
        for sha in ordered_shas:
            for phone in at.commit_phones.get(sha, []):
                _add(f"@{phone}")

    if commit_tokens:
        return f"请关注 {' '.join(commit_tokens)}"

    fallback_tokens: list[str] = []
    if mentions and mentions.fallback_users:
        for user in mentions.fallback_users:
            token = f"@{user.userid}" if mention_by_id else f"@{user.name or user.userid}"
            if token not in seen:
                seen.add(token)
                fallback_tokens.append(token)
    elif at and at.fallback_phones:
        for phone in at.fallback_phones:
            token = f"@{phone}"
            if token not in seen:
                seen.add(token)
                fallback_tokens.append(token)

    if fallback_tokens:
        return f"请相关维护者关注 {' '.join(fallback_tokens)}"
    return ""


def _format_comment_location(
    comment: ReviewComment,
    gitlab_project_url: str = "",
    ref_sha: str = "",
) -> str:
    """渲染简短文件名与行号；具备 GitLab 项目地址时生成可直达代码行的链接"""
    path = (comment.new_path or comment.old_path or "").strip()
    if not path:
        return ""

    filename = path.rsplit("/", 1)[-1]
    start = (
        (comment.start_line.new_line or comment.start_line.old_line)
        if comment.start_line is not None
        else None
    )
    end = (
        (comment.end_line.new_line or comment.end_line.old_line)
        if comment.end_line is not None and comment.end_line != comment.start_line
        else None
    )

    if start and end:
        label = f"{filename}:{start}-{end}"
        anchor = f"#L{start}-{end}"
    elif start:
        label = f"{filename}:{start}"
        anchor = f"#L{start}"
    else:
        label = filename
        anchor = ""

    base_url = gitlab_project_url.strip().rstrip("/")
    sha = ref_sha.strip()
    if base_url and sha:
        encoded_path = quote(path.lstrip("/"), safe="/")
        return f"[{label}]({base_url}/-/blob/{sha}/{encoded_path}{anchor})"
    return f"**{label}**"


def _format_finding(
    index: int,
    comment: ReviewComment,
    gitlab_project_url: str = "",
    ref_sha: str = "",
) -> str:
    """渲染单条审查问题：独立标题行 + 文件链接 + 正文段落"""
    badge = _SEVERITY_BADGE[comment.severity]
    category = _format_category(comment.category)
    head = f"**{index}. {badge} · {category}**" if category else f"**{index}. {badge}**"

    loc = _format_comment_location(comment, gitlab_project_url=gitlab_project_url, ref_sha=ref_sha)
    header_block = f"{head}  \n📄 {loc}" if loc else head
    body = comment.body.strip()
    return f"{header_block}\n\n{body}" if body else header_block


def _format_issue_section(issue_report: IssueSyncReport) -> str:
    """构建 GitLab Issue 闭环追踪段落"""
    lines = ["**GitLab Issue 追踪**"]
    for ref in issue_report.created:
        lines.append(f"- 新建：[#{ref.iid} {ref.title}]({ref.web_url})")
    for ref in issue_report.closed:
        suffix = f"（{ref.reason}）" if ref.reason else ""
        lines.append(f"- 已关闭：[#{ref.iid} {ref.title}]({ref.web_url}){suffix}")
    return "  \n".join(lines)


def _format_mr_round_line(
    mr_context: "MrReviewContext",
    target: ReviewTarget,
) -> str:
    """渲染 MR 审查轮次与范围模式"""
    if mr_context.review_mode == "skip_no_changes":
        return f"第 {mr_context.round_number} 轮 MR 审查 · 无新增代码改动（已跳过重复审查）"
    if mr_context.review_mode == "incremental" and mr_context.last_reviewed_sha:
        head = mr_context.effective_target.after_sha or target.after_sha
        return (
            f"第 {mr_context.round_number} 轮 MR 审查 · "
            f"增量（{mr_context.last_reviewed_sha[:8]}..{head[:8]}）"
        )
    if mr_context.fallback_reason:
        return f"第 {mr_context.round_number} 轮 MR 审查 · 回退全量（{mr_context.fallback_reason}）"
    return f"第 {mr_context.round_number} 轮 MR 审查 · 全量"


def _format_unresolved_section(unresolved: list["HistoricalMrComment"]) -> str:
    """构建 MR 历史未解决线程汇总段落"""
    shown = unresolved[:5]
    lines = ["**已有待处理问题（历史未解决）**"]
    for item in shown:
        loc = item.file_path or "(全局)"
        if item.line:
            loc = f"{loc}:{item.line}"
        round_label = f"第 {item.round_number} 轮" if item.round_number > 0 else "历史轮次"
        title = item.title or item.body_excerpt or "(无标题)"
        lines.append(f"- `{loc}` {title}（{round_label}）")
    overflow = len(unresolved) - len(shown)
    if overflow > 0:
        lines.append(f"- 其余 {overflow} 条历史未解决问题请前往 MR 查看")
    return "  \n".join(lines)


def _format_report_link(
    gitlab_project_url: str,
    target: ReviewTarget,
    merge_request_iid: str = "",
) -> str:
    """生成直达 GitLab 完整审查报告（MR 或 Commit 评论）的底部链接"""
    base_url = gitlab_project_url.strip().rstrip("/")
    if not base_url:
        return ""
    if merge_request_iid.strip():
        return f"[查看 MR 完整审查 →]({base_url}/-/merge_requests/{merge_request_iid.strip()})"
    if target.after_sha.strip():
        return f"[查看完整审查报告 →]({base_url}/-/commit/{target.after_sha.strip()})"
    return ""


def _format_message(
    result: ReviewResult,
    target: ReviewTarget,
    project_name: str,
    at: AtResult | None = None,
    issue_report: IssueSyncReport | None = None,
    mentions: MentionMap | None = None,
    mention_by_id: bool = False,
    *,
    gitlab_project_url: str = "",
    merge_request_iid: str = "",
    notify_min_severity: NotifyLevel = "all",
    mr_context: "MrReviewContext | None" = None,
) -> str:
    """渲染适配钉钉 Markdown 的紧凑、层次分明审查消息"""
    severity = _highest_severity(result)
    emoji = _HEADER_EMOJI[severity]
    short_name = _short_project_name(project_name)
    header = f"#### {emoji} Code Review · {short_name}" if short_name else f"#### {emoji} Code Review"

    quote_lines: list[str] = []
    if target.commit_infos:
        shown = target.commit_infos[:_MAX_COMMITS_SHOWN]
        for ci in shown:
            quote_lines.append(_format_commit_line(ci, gitlab_project_url=gitlab_project_url))
        overflow = len(target.commit_infos) - len(shown)
        if overflow > 0:
            quote_lines.append(f"其余 {overflow} 个提交已折叠（共 {len(target.commit_infos)} 个）")

    if mr_context is not None:
        quote_lines.append(_format_mr_round_line(mr_context, target))
        if mr_context.is_over_round_limit and (result.comments or mr_context.unresolved_comments):
            quote_lines.append(
                f"⚠️ 已连续审查超 {mr_context.incremental_after_rounds} 轮，"
                "建议暂停局部修补、反思整体思路或转人工评审"
            )

    # 判断是否为自定义自由正文（非 OCR 空结果），避免无评论的纯文本调用被覆盖
    raw_body = result.body.strip()
    is_custom_body = (
        not result.comments
        and result.files_reviewed is None
        and bool(raw_body)
        and not raw_body.startswith("## Code Review 摘要")
    )
    if not is_custom_body:
        quote_lines.append(_format_stats_line(result, mr_context=mr_context))

    at_line = _collect_at_line(result, target, at, mentions, mention_by_id)
    if at_line:
        quote_lines.append(at_line)

    sections: list[str] = [header]
    if quote_lines:
        quote_block = "  \n".join(f"> {line}" for line in quote_lines)
        sections.append(quote_block)

    if result.comments:
        if notify_min_severity == "all":
            display_comments = list(result.comments)
        else:
            filtered = [c for c in result.comments if meets_severity(c.severity, notify_min_severity)]
            display_comments = filtered or list(result.comments)
        display_comments.sort(key=lambda c: _SEVERITY_RANK[c.severity])

        findings = [
            _format_finding(
                idx,
                comment,
                gitlab_project_url=gitlab_project_url,
                ref_sha=target.after_sha,
            )
            for idx, comment in enumerate(display_comments, 1)
        ]
        suppressed = len(result.comments) - len(display_comments)
        if suppressed > 0:
            findings.append(f"> 另有 {suppressed} 条低于 {notify_min_severity} 级别的提示已省略")

        sections.append("---")
        sections.extend(findings)
    elif is_custom_body:
        sections.append(raw_body)

    if mr_context is not None and mr_context.unresolved_comments:
        sections.append("---")
        sections.append(_format_unresolved_section(mr_context.unresolved_comments))

    if issue_report and issue_report.has_changes:
        sections.append("---")
        sections.append(_format_issue_section(issue_report))

    if result.comments or (mr_context is not None and mr_context.unresolved_comments):
        report_link = _format_report_link(
            gitlab_project_url=gitlab_project_url,
            target=target,
            merge_request_iid=merge_request_iid,
        )
        if report_link:
            sections.append("---")
            sections.append(report_link)

    return "\n\n".join(section for section in sections if section)


def _sign_url(webhook_url: str, secret: str) -> str:
    """为钉钉 Webhook 添加加签参数"""
    timestamp = str(round(time.time() * 1000))
    sign_str = f"{timestamp}\n{secret}"
    sign = base64.b64encode(
        hmac.new(secret.encode(), sign_str.encode(), digestmod=hashlib.sha256).digest()
    ).decode()
    return f"{webhook_url}&{urlencode({'timestamp': timestamp, 'sign': sign})}"


class DingtalkChannel:
    """钉钉推送渠道（优先企业内部应用群互动卡片，支持通讯录自动 @人，兼容自定义 Webhook）"""

    def __init__(self, config: AppConfig):
        self.config = config
        self.last_card_track_id: str | None = None

    def _load_contacts(self) -> list[Contact]:
        if not self.config.contacts_json:
            return []
        try:
            return parse_contacts(self.config.contacts_json)
        except json.JSONDecodeError:
            logger.warning("AIR_CONTACTS 环境变量 JSON 格式无效，跳过联系人解析")
            return []

    def send(
        self,
        result: ReviewResult,
        target: ReviewTarget,
        issue_report: IssueSyncReport | None = None,
        *,
        mr_context: "MrReviewContext | None" = None,
    ) -> bool:
        self.last_card_track_id = None
        if not result.should_notify:
            logger.info("本次结果未达到钉钉通知阈值，跳过发送")
            return False

        should_at = bool(result.comments)
        if not should_at:
            logger.info("本次审查未发现问题，消息不 @任何人")

        contacts = self._load_contacts() if should_at else []
        title = _build_title(result, self.config.project_name)
        app_client = DingtalkAppClient(self.config) if self.config.dingtalk_app_configured else None

        # 优先使用企业内部应用向群发送互动卡片 / 群消息
        if self.config.dingtalk_app_group_configured and app_client is not None:
            mentions = (
                app_client.resolve_mentions(target.commit_infos, contacts)
                if should_at
                else None
            )
            content = _format_message(
                result,
                target,
                self.config.project_name,
                issue_report=issue_report,
                mentions=mentions,
                mention_by_id=False,
                gitlab_project_url=self.config.gitlab_project_url,
                merge_request_iid=self.config.gitlab_merge_request_iid,
                notify_min_severity=self.config.notify_min_severity,
                mr_context=mr_context,
            )
            if self.config.dingtalk_card_template_id:
                track_id = app_client.send_group_card(
                    title,
                    content,
                    at_user_ids=mentions.at_user_ids if mentions else {},
                )
                if track_id:
                    self.last_card_track_id = track_id
                    logger.info("钉钉群互动卡片发送成功：outTrackId=%s", track_id)
                    return True
            else:
                if app_client.send_group_markdown(title, content):
                    logger.info("钉钉企业内部群消息发送成功")
                    return True

            if not self.config.dingtalk_webhook_url:
                return False
            logger.warning("钉钉企业内部应用发送失败，降级使用自定义群机器人 Webhook")

        if not self.config.dingtalk_webhook_url:
            logger.warning("钉钉 Webhook URL 与企业应用群配置均未完整配置，跳过发送")
            return False

        logger.info("准备发送钉钉 Webhook 通知：comments=%d", len(result.comments))

        url = self.config.dingtalk_webhook_url
        if self.config.dingtalk_webhook_secret:
            logger.debug("使用签名模式构造钉钉请求 URL")
            url = _sign_url(url, self.config.dingtalk_webhook_secret)
        else:
            logger.debug("未配置签名密钥，使用原始 Webhook URL")

        at_result: AtResult | None = None
        mentions_for_webhook: MentionMap | None = None
        if should_at:
            if contacts:
                at_result = resolve_at(contacts, target.commit_infos)
                if at_result.all_phones:
                    logger.info("钉钉 @mention 手机号：%s", at_result.all_phones)

            if (not at_result or not at_result.commit_phones) and app_client is not None:
                mentions_for_webhook = app_client.resolve_mentions(target.commit_infos, contacts)
                if mentions_for_webhook.at_user_ids:
                    logger.info(
                        "钉钉 @mention userId：%s",
                        list(mentions_for_webhook.at_user_ids.keys()),
                    )
                    at_result = None

        content = _format_message(
            result,
            target,
            self.config.project_name,
            at_result,
            issue_report=issue_report,
            mentions=mentions_for_webhook,
            mention_by_id=True,
            gitlab_project_url=self.config.gitlab_project_url,
            merge_request_iid=self.config.gitlab_merge_request_iid,
            notify_min_severity=self.config.notify_min_severity,
            mr_context=mr_context,
        )
        logger.debug("钉钉消息完整内容：\n%s", content)

        at_payload: dict[str, Any] = {"isAtAll": False}
        if should_at:
            if mentions_for_webhook and mentions_for_webhook.at_user_ids:
                at_payload["atUserIds"] = list(mentions_for_webhook.at_user_ids.keys())
            elif at_result and at_result.all_phones:
                at_payload["atMobiles"] = at_result.all_phones

        payload: dict[str, Any] = {
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "text": content,
            },
            "at": at_payload,
        }

        resp = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=30,
        )
        if resp.status_code == 200:
            logger.info("钉钉消息发送成功（HTTP %d）", resp.status_code)
        else:
            logger.error("钉钉消息发送失败：HTTP %d，响应=%s", resp.status_code, resp.text[:200])
        return resp.status_code == 200
