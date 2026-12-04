import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

import requests

from air.contacts import Contact, _match_commit_contacts
from air.target import CommitInfo
from air.config import AppConfig

logger = logging.getLogger(__name__)

_NEW_API_BASE = "https://api.dingtalk.com"
_OLD_API_BASE = "https://oapi.dingtalk.com"


@dataclass(frozen=True)
class DingtalkUser:
    """钉钉企业内部成员信息"""

    userid: str
    name: str = ""
    email: str = ""
    org_email: str = ""
    mobile: str = ""


@dataclass
class MentionMap:
    """钉钉企业应用通讯录 @mention 解析结果"""

    commit_users: dict[str, list[DingtalkUser]] = field(default_factory=dict)
    fallback_users: list[DingtalkUser] = field(default_factory=list)

    @property
    def at_user_ids(self) -> dict[str, str]:
        """合并去重后的 {userid: 展示名} 映射"""
        mapping: dict[str, str] = {}
        for users in self.commit_users.values():
            for user in users:
                if user.userid and user.userid not in mapping:
                    mapping[user.userid] = user.name or user.userid
        for user in self.fallback_users:
            if user.userid and user.userid not in mapping:
                mapping[user.userid] = user.name or user.userid
        return mapping


def _parse_user_dict(raw: dict[str, Any]) -> DingtalkUser | None:
    userid = raw.get("userid")
    if not isinstance(userid, str) or not userid.strip():
        return None
    return DingtalkUser(
        userid=userid.strip(),
        name=str(raw.get("name") or "").strip(),
        email=str(raw.get("email") or "").strip(),
        org_email=str(raw.get("org_email") or "").strip(),
        mobile=str(raw.get("mobile") or "").strip(),
    )


def _email_prefix(email: str) -> str:
    cleaned = email.strip().lower()
    if "@" not in cleaned:
        return ""
    return cleaned.split("@", 1)[0].strip()


def _match_in_users(users: list[DingtalkUser], ci: CommitInfo) -> DingtalkUser | None:
    """按邮箱精确匹配 > 唯一姓名匹配 > 邮箱前缀唯一匹配"""
    ci_email = ci.email.strip().lower()
    if ci_email:
        for user in users:
            emails = {e.lower() for e in (user.org_email, user.email) if e}
            if ci_email in emails:
                return user

    ci_author = ci.author.strip().lower()
    if ci_author:
        name_hits = [u for u in users if u.name and u.name.strip().lower() == ci_author]
        if len(name_hits) == 1:
            return name_hits[0]
        if len(name_hits) > 1:
            logger.warning(
                "钉钉通讯录存在多个同名成员 %r 且邮箱未匹配（%s），跳过自动 @ 以防误提醒",
                ci.author,
                ci.email or "无邮箱",
            )

    prefix = _email_prefix(ci_email)
    if prefix:
        prefix_hits = [
            u for u in users
            if prefix in {_email_prefix(e) for e in (u.org_email, u.email) if e}
        ]
        if len(prefix_hits) == 1:
            return prefix_hits[0]

    return None


class DingtalkAppClient:
    """钉钉企业内部应用客户端（通讯录自动 @人、群互动卡片、群机器人消息）"""

    def __init__(self, config: AppConfig):
        self.config = config
        self._access_token: str | None = None
        self._dept_users: list[DingtalkUser] | None = None
        self._user_cache: dict[str, DingtalkUser | None] = {}

    def _get_access_token(self) -> str | None:
        if self._access_token:
            return self._access_token
        if not self.config.dingtalk_app_configured:
            return None

        payload = self._request_json(
            "POST",
            f"{_NEW_API_BASE}/v1.0/oauth2/accessToken",
            "获取钉钉 accessToken",
            json_body={
                "appKey": self.config.dingtalk_client_id,
                "appSecret": self.config.dingtalk_client_secret,
            },
        )
        if not isinstance(payload, dict):
            return None
        token = payload.get("accessToken")
        if not isinstance(token, str) or not token:
            logger.error("钉钉 accessToken 响应缺少 accessToken 字段")
            return None

        self._access_token = token
        return token

    def _load_department_users(self, token: str) -> list[DingtalkUser]:
        if self._dept_users is not None:
            return self._dept_users

        users: list[DingtalkUser] = []
        seen_ids: set[str] = set()
        for raw_dept in self.config.dingtalk_dept_ids:
            if not raw_dept.isdigit():
                logger.warning("DINGTALK_DEPT_IDS 包含非数字部门 ID，已跳过：%s", raw_dept)
                continue
            dept_id = int(raw_dept)
            cursor = 0
            while True:
                payload = self._request_json(
                    "POST",
                    f"{_OLD_API_BASE}/topapi/v2/user/list",
                    f"拉取部门 {dept_id} 成员",
                    params={"access_token": token},
                    json_body={"dept_id": dept_id, "cursor": cursor, "size": 100},
                )
                if not isinstance(payload, dict) or payload.get("errcode") != 0:
                    break
                result = payload.get("result")
                if not isinstance(result, dict):
                    break
                raw_list = result.get("list")
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if not isinstance(item, dict):
                            continue
                        user = _parse_user_dict(item)
                        if user and user.userid not in seen_ids:
                            seen_ids.add(user.userid)
                            users.append(user)
                            self._user_cache[user.userid] = user

                next_cursor = result.get("next_cursor")
                if not result.get("has_more") or not isinstance(next_cursor, int) or next_cursor == cursor:
                    break
                cursor = next_cursor

        self._dept_users = users
        return users

    def _get_user_by_id(self, token: str, userid: str) -> DingtalkUser | None:
        cleaned = userid.strip()
        if not cleaned:
            return None
        if cleaned in self._user_cache:
            return self._user_cache[cleaned]

        payload = self._request_json(
            "POST",
            f"{_OLD_API_BASE}/topapi/v2/user/get",
            f"查询钉钉成员 {cleaned}",
            params={"access_token": token},
            json_body={"userid": cleaned},
        )
        user: DingtalkUser | None = None
        if isinstance(payload, dict) and payload.get("errcode") == 0:
            raw_user = payload.get("result")
            if isinstance(raw_user, dict):
                user = _parse_user_dict(raw_user)

        self._user_cache[cleaned] = user
        return user

    def _search_user_by_commit(self, token: str, ci: CommitInfo) -> DingtalkUser | None:
        if self.config.dingtalk_dept_ids:
            dept_users = self._load_department_users(token)
            if matched := _match_in_users(dept_users, ci):
                return matched

        queries: list[str] = []
        for candidate in (ci.email.strip(), ci.author.strip()):
            if candidate and candidate not in queries:
                queries.append(candidate)

        for query_word in queries:
            payload = self._request_json(
                "POST",
                f"{_NEW_API_BASE}/v1.0/contact/users/search",
                f"搜索钉钉通讯录 {query_word}",
                headers={"x-acs-dingtalk-access-token": token},
                json_body={"queryWord": query_word, "offset": 0, "size": 10},
            )
            if not isinstance(payload, dict):
                continue
            raw_ids = payload.get("list")
            if not isinstance(raw_ids, list) or not raw_ids:
                continue

            candidates: list[DingtalkUser] = []
            for raw_id in raw_ids:
                if isinstance(raw_id, str) and raw_id.strip():
                    user = self._get_user_by_id(token, raw_id)
                    if user is not None:
                        candidates.append(user)

            if matched := _match_in_users(candidates, ci):
                return matched

        return None

    def resolve_mentions(
        self,
        commit_infos: list[CommitInfo],
        contacts: list[Contact] | None = None,
    ) -> MentionMap:
        """根据提交信息解析钉钉成员映射，未匹配到则回退兜底维护者"""
        result = MentionMap()
        token = self._get_access_token()
        contact_list = contacts or []
        any_matched = False

        for ci in commit_infos:
            users: list[DingtalkUser] = []
            seen_ids: set[str] = set()

            if token:
                matched = self._search_user_by_commit(token, ci)
                if matched and matched.userid not in seen_ids:
                    seen_ids.add(matched.userid)
                    users.append(matched)

            for contact in _match_commit_contacts(contact_list, ci):
                uid = contact.dingtalk_userid.strip()
                if uid and uid not in seen_ids:
                    seen_ids.add(uid)
                    users.append(DingtalkUser(userid=uid, name=contact.name or uid))

            if users:
                result.commit_users[ci.sha] = users
                any_matched = True

        if not any_matched:
            fallback_seen: set[str] = set()
            for uid in self.config.dingtalk_fallback_user_ids:
                cleaned = uid.strip()
                if not cleaned or cleaned in fallback_seen:
                    continue
                fallback_seen.add(cleaned)
                resolved = self._get_user_by_id(token, cleaned) if token else None
                result.fallback_users.append(
                    resolved or DingtalkUser(userid=cleaned, name=cleaned)
                )

            for contact in contact_list:
                uid = contact.dingtalk_userid.strip()
                if contact.role == "maintainer" and uid and uid not in fallback_seen:
                    fallback_seen.add(uid)
                    result.fallback_users.append(
                        DingtalkUser(userid=uid, name=contact.name or uid)
                    )

        return result

    def send_group_card(
        self,
        title: str,
        content: str,
        at_user_ids: dict[str, str] | None = None,
    ) -> str | None:
        """向企业内部应用所在群投放互动卡片，成功返回 outTrackId"""
        token = self._get_access_token()
        if not token:
            return None
        if not (
            self.config.dingtalk_open_conversation_id
            and self.config.dingtalk_card_template_id
            and self.config.dingtalk_robot_code
        ):
            logger.warning("钉钉群互动卡片配置不完整，跳过发送")
            return None

        out_track_id = f"air_{uuid.uuid4().hex}"
        preview = (title or "AiR 代码审查通知").strip()[:60] or "AiR 代码审查通知"
        content_key = self.config.dingtalk_card_content_key

        deliver_model: dict[str, Any] = {"robotCode": self.config.dingtalk_robot_code}
        if at_user_ids:
            deliver_model["atUserIds"] = at_user_ids

        payload: dict[str, Any] = {
            "cardTemplateId": self.config.dingtalk_card_template_id,
            "outTrackId": out_track_id,
            "callbackType": "STREAM",
            "userIdType": 1,
            "cardData": {
                "cardParamMap": {
                    content_key: "" if self.config.dingtalk_card_streaming else content,
                }
            },
            "openSpaceId": f"dtv1.card//IM_GROUP.{self.config.dingtalk_open_conversation_id}",
            "imGroupOpenSpaceModel": {
                "supportForward": True,
                "lastMessageI18n": {"ZH_CN": preview},
                "notification": {"alertContent": preview, "notificationOff": False},
            },
            "imGroupOpenDeliverModel": deliver_model,
        }

        res = self._request_json(
            "POST",
            f"{_NEW_API_BASE}/v1.0/card/instances/createAndDeliver",
            "投放钉钉群互动卡片",
            headers={"x-acs-dingtalk-access-token": token},
            json_body=payload,
        )
        if not isinstance(res, dict) or res.get("success") is not True:
            logger.error("钉钉群互动卡片投放未成功确认")
            return None

        result_data = res.get("result")
        deliver_results = result_data.get("deliverResults") if isinstance(result_data, dict) else None
        if isinstance(deliver_results, list) and deliver_results:
            first = deliver_results[0]
            if isinstance(first, dict) and first.get("success") is False:
                logger.error("钉钉群互动卡片投放被拒绝：%s", first.get("errorMsg") or first)
                return None

        if self.config.dingtalk_card_streaming:
            ack = self._request_json(
                "PUT",
                f"{_NEW_API_BASE}/v1.0/card/streaming",
                "填充钉钉群流式卡片内容",
                headers={"x-acs-dingtalk-access-token": token},
                json_body={
                    "outTrackId": out_track_id,
                    "guid": str(uuid.uuid4()),
                    "key": content_key,
                    "content": content,
                    "isFull": True,
                    "isFinalize": True,
                    "isError": False,
                },
            )
            if not isinstance(ack, dict) or ack.get("success") is not True or ack.get("result") is not True:
                logger.error("钉钉群流式卡片内容写入未确认")
                return None

        return out_track_id

    def send_group_markdown(self, title: str, content: str) -> bool:
        """未配卡片模板时，通过企业内部机器人向群发送 Markdown 消息"""
        token = self._get_access_token()
        if not token:
            return False
        if not (self.config.dingtalk_open_conversation_id and self.config.dingtalk_robot_code):
            logger.warning("钉钉企业内部群消息配置不完整，跳过发送")
            return False

        res = self._request_json(
            "POST",
            f"{_NEW_API_BASE}/v1.0/robot/groupMessages/send",
            "发送钉钉企业内部群消息",
            headers={"x-acs-dingtalk-access-token": token},
            json_body={
                "robotCode": self.config.dingtalk_robot_code,
                "openConversationId": self.config.dingtalk_open_conversation_id,
                "msgKey": "sampleMarkdown",
                "msgParam": json.dumps(
                    {"title": title or "AiR 代码审查通知", "text": content},
                    ensure_ascii=False,
                ),
            },
        )
        return isinstance(res, dict) and bool(res.get("processQueryKey"))

    def update_card_content(self, out_track_id: str, content: str) -> bool:
        """原地更新已投放互动卡片的 Markdown 正文"""
        token = self._get_access_token()
        if not token or not out_track_id.strip():
            return False

        res = self._request_json(
            "PUT",
            f"{_NEW_API_BASE}/v1.0/card/instances",
            f"更新钉钉卡片 {out_track_id}",
            headers={"x-acs-dingtalk-access-token": token},
            json_body={
                "outTrackId": out_track_id,
                "cardData": {
                    "cardParamMap": {
                        self.config.dingtalk_card_content_key: content,
                    }
                },
            },
        )
        return isinstance(res, dict) and res.get("success") is not False

    def _request_json(
        self,
        method: str,
        url: str,
        description: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> object | None:
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        try:
            response = requests.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=req_headers,
                timeout=30,
            )
        except requests.RequestException as exc:
            logger.error("%s失败：%s", description, exc)
            return None

        if not 200 <= response.status_code < 300:
            logger.error(
                "%s失败：HTTP %d，响应=%s",
                description,
                response.status_code,
                str(response.text)[:200],
            )
            return None

        try:
            return response.json()
        except ValueError:
            logger.error("%s响应不是有效 JSON", description)
            return None
