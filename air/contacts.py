from dataclasses import dataclass, field
import json
import logging
import re

from air.target import CommitInfo

logger = logging.getLogger(__name__)


@dataclass
class Contact:
    """联系人信息"""

    name: str  # 显示名称
    email: str
    phone: str
    regex: str  # 匹配提交信息/提交人/提交人邮箱的正则
    role: str  # maintainer / developer
    gitlab_username: str = ""  # 可选 GitLab 用户名，用于自动指派 Issue
    dingtalk_userid: str = ""  # 可选钉钉 userId，用于精确 @mention 兜底


@dataclass
class AtResult:
    """@mention 解析结果"""

    commit_phones: dict[str, list[str]] = field(default_factory=dict)
    fallback_phones: list[str] = field(default_factory=list)

    @property
    def all_phones(self) -> list[str]:
        """所有需要 @mention 的手机号（去重），用于 at.atMobiles"""
        phones: set[str] = set()
        for pl in self.commit_phones.values():
            phones.update(pl)
        phones.update(self.fallback_phones)
        return list(phones)


def parse_contacts(raw: str) -> list[Contact]:
    """从 JSON 字符串解析联系人列表"""
    data = json.loads(raw)
    users = data.get("users", [])
    return [
        Contact(
            name=u.get("name", ""),
            email=u.get("email", ""),
            phone=u.get("phone", ""),
            regex=u.get("regex", ""),
            role=u.get("role", ""),
            gitlab_username=u.get("gitlab_username", ""),
            dingtalk_userid=u.get("dingtalk_userid", ""),
        )
        for u in users
    ]


def _match_commit_contacts(contacts: list[Contact], ci: CommitInfo) -> list[Contact]:
    """返回与单个 commit 匹配的联系人列表（按配置顺序去重）。"""
    matched: list[Contact] = []
    for contact in contacts:
        if not contact.regex:
            continue
        try:
            pattern = re.compile(contact.regex)
        except re.error:
            logger.warning("联系人正则表达式无效：%s", contact.regex)
            continue
        if pattern.search(ci.subject) or pattern.search(ci.author) or pattern.search(ci.email):
            if contact not in matched:
                matched.append(contact)
    return matched


def resolve_contacts(contacts: list[Contact], commit_infos: list[CommitInfo]) -> list[Contact]:
    """按提交列表逆序（优先最新提交人）返回匹配到的去重联系人列表。"""
    resolved: list[Contact] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for ci in reversed(commit_infos):
        for contact in _match_commit_contacts(contacts, ci):
            key = (contact.name, contact.email, contact.gitlab_username)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            resolved.append(contact)
    return resolved


def resolve_at(contacts: list[Contact], commit_infos: list[CommitInfo]) -> AtResult:
    """根据提交信息匹配联系人，返回 @mention 结果"""
    result = AtResult()
    any_matched = False

    for ci in commit_infos:
        phones: list[str] = []
        for contact in _match_commit_contacts(contacts, ci):
            if contact.phone and contact.phone not in phones:
                phones.append(contact.phone)
        if phones:
            result.commit_phones[ci.sha] = phones
            any_matched = True

    if not any_matched:
        result.fallback_phones = [c.phone for c in contacts if c.role == "maintainer" and c.phone]

    return result
