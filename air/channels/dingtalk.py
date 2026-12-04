import base64
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import urlencode

import requests

from air.config import AppConfig
from air.contacts import AtResult, Contact, parse_contacts, resolve_at
from air.channels.dingtalk_app import DingtalkAppClient, MentionMap
from air.channels.gitlab_issues import IssueSyncReport
from air.models import ReviewResult, meets_severity
from air.target import ReviewTarget

logger = logging.getLogger(__name__)


def _highest_severity(result: ReviewResult) -> str:
    """提取评论中的最高严重级别（仅返回 blocker / major，无则为空）"""
    if any(comment.severity == "blocker" for comment in result.comments):
        return "blocker"
    if any(meets_severity(comment.severity, "major") for comment in result.comments):
        return "major"
    return ""


def _extract_title(body: str, severity: str = "") -> str:
    """从 Agent 正文中提取钉钉消息标题。"""
    base = "Code Review 结果"
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        title = stripped.lstrip("#").strip()
        if title:
            base = title
        break
    if severity == "blocker":
        return f"[BLOCKER] {base}"
    if severity == "major":
        return f"[MAJOR] {base}"
    return base


def _format_issue_section(issue_report: IssueSyncReport) -> str:
    """构建 GitLab Issue 闭环追踪摘要段落"""
    lines = ["### GitLab Issue 追踪", ""]
    for ref in issue_report.created:
        lines.append(f"- 新建：[`#{ref.iid}` {ref.title}]({ref.web_url})")
    for ref in issue_report.closed:
        suffix = f"（{ref.reason}）" if ref.reason else ""
        lines.append(f"- 已自动关闭：[`#{ref.iid}` {ref.title}]({ref.web_url}){suffix}")
    return "\n".join(lines)


def _format_message(
    result: ReviewResult,
    target: ReviewTarget,
    project_name: str,
    at: AtResult | None = None,
    issue_report: IssueSyncReport | None = None,
    mentions: MentionMap | None = None,
    mention_by_id: bool = False,
) -> str:
    sections: list[str] = []

    severity = _highest_severity(result)
    severity_badge = ""
    if severity == "blocker":
        severity_badge = " 🔴 `[BLOCKER]`"
    elif severity == "major":
        severity_badge = " 🟠 `[MAJOR]`"

    if project_name.strip():
        sections.append(f"### 项目\n\n`{project_name.strip()}`{severity_badge}")
    elif severity_badge:
        sections.append(severity_badge.strip())

    # 涉及的提交信息
    if target.commit_infos:
        lines = ["### 涉及提交", ""]
        for ci in target.commit_infos:
            line = f"- `{ci.short_sha}` {ci.subject} — {ci.author}（{ci.date}）"
            if mentions and ci.sha in mentions.commit_users:
                at_tokens = [
                    f"@{u.userid}" if mention_by_id else f"@{u.name or u.userid}"
                    for u in mentions.commit_users[ci.sha]
                ]
                line = f"{line} {' '.join(at_tokens)}"
            elif at and ci.sha in at.commit_phones:
                at_text = " ".join(f"@{phone}" for phone in at.commit_phones[ci.sha])
                line = f"{line} {at_text}"
            lines.append(line)
        sections.append("\n".join(lines).strip())

    body = result.body.strip()
    if body:
        sections.append(body)

    if issue_report and issue_report.has_changes:
        sections.append(_format_issue_section(issue_report))

    # 没有匹配到提交人时，在末尾 @ maintainer
    if mentions and mentions.fallback_users:
        at_tokens = [
            f"@{u.userid}" if mention_by_id else f"@{u.name or u.userid}"
            for u in mentions.fallback_users
        ]
        sections.append(f"> 请相关维护者关注 {' '.join(at_tokens)}")
    elif at and at.fallback_phones:
        at_text = " ".join(f"@{phone}" for phone in at.fallback_phones)
        sections.append(f"> 请相关维护者关注 {at_text}")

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
    ) -> bool:
        self.last_card_track_id = None
        if not result.should_notify:
            logger.info("本次结果未达到钉钉通知阈值，跳过发送")
            return False

        contacts = self._load_contacts()
        severity = _highest_severity(result)
        title = _extract_title(result.body, severity=severity)
        app_client = DingtalkAppClient(self.config) if self.config.dingtalk_app_configured else None

        # 优先使用企业内部应用向群发送互动卡片 / 群消息
        if self.config.dingtalk_app_group_configured and app_client is not None:
            mentions = app_client.resolve_mentions(target.commit_infos, contacts)
            content = _format_message(
                result,
                target,
                self.config.project_name,
                issue_report=issue_report,
                mentions=mentions,
                mention_by_id=False,
            )
            if self.config.dingtalk_card_template_id:
                track_id = app_client.send_group_card(
                    title,
                    content,
                    at_user_ids=mentions.at_user_ids,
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

        logger.info("准备发送钉钉 Webhook 通知：body=%d字符", len(result.body))

        url = self.config.dingtalk_webhook_url
        if self.config.dingtalk_webhook_secret:
            logger.debug("使用签名模式构造钉钉请求 URL")
            url = _sign_url(url, self.config.dingtalk_webhook_secret)
        else:
            logger.debug("未配置签名密钥，使用原始 Webhook URL")

        at_result: AtResult | None = None
        mentions_for_webhook: MentionMap | None = None
        if contacts:
            at_result = resolve_at(contacts, target.commit_infos)
            if at_result.all_phones:
                logger.info("钉钉 @mention 手机号：%s", at_result.all_phones)

        if (not at_result or not at_result.commit_phones) and app_client is not None:
            mentions_for_webhook = app_client.resolve_mentions(target.commit_infos, contacts)
            if mentions_for_webhook.at_user_ids:
                logger.info("钉钉 @mention userId：%s", list(mentions_for_webhook.at_user_ids.keys()))
                at_result = None

        content = _format_message(
            result,
            target,
            self.config.project_name,
            at_result,
            issue_report=issue_report,
            mentions=mentions_for_webhook,
            mention_by_id=True,
        )
        logger.debug("钉钉消息完整内容：\n%s", content)

        at_payload: dict = {"isAtAll": False}
        if mentions_for_webhook and mentions_for_webhook.at_user_ids:
            at_payload["atUserIds"] = list(mentions_for_webhook.at_user_ids.keys())
        else:
            at_payload["atMobiles"] = at_result.all_phones if at_result else []

        payload: dict = {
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
