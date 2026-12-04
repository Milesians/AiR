import json
import unittest
from typing import Any
from unittest.mock import Mock, patch

from air.contacts import Contact
from air.channels.dingtalk_app import DingtalkAppClient
from air.target import CommitInfo
from air.config import AppConfig


def _response(status_code: int, payload=None, text: str = "") -> Mock:
    response = Mock(status_code=status_code, text=text)
    if payload is not None:
        response.json.return_value = payload
    return response


def _config(**overrides: Any) -> AppConfig:
    defaults: dict[str, Any] = {
        "dingtalk_client_id": "ding_app_key",
        "dingtalk_client_secret": "ding_app_secret",
        "dingtalk_robot_code": "ding_app_key",
        "dingtalk_open_conversation_id": "cidGroup123==",
        "dingtalk_card_template_id": "cb13c81f-1c49-4212-8cfc-1e81a371a57b.schema",
    }
    defaults.update(overrides)
    return AppConfig(**defaults)


def _commit(author: str = "张三", email: str = "zhangsan@nhsoft.cn") -> CommitInfo:
    return CommitInfo(
        sha="abcdef123456",
        short_sha="abcdef12",
        author=author,
        email=email,
        date="2026-12-03 14:00:00 +0800",
        subject="fix: 修复扣款逻辑",
    )


class DingtalkAppClientTest(unittest.TestCase):
    def test_resolves_department_users_by_org_email_and_caches_token(self) -> None:
        client = DingtalkAppClient(_config(dingtalk_dept_ids=["666006008"]))

        with patch(
            "air.channels.dingtalk_app.requests.request",
            side_effect=[
                _response(200, {"accessToken": "tok-1"}),
                _response(200, {
                    "errcode": 0,
                    "result": {
                        "has_more": False,
                        "list": [
                            {"userid": "u1", "name": "黄涛", "email": "", "org_email": "huangt@nhsoft.cn"},
                            {"userid": "u2", "name": "张三", "email": "", "org_email": "zhangsan@nhsoft.cn"},
                        ],
                    },
                }),
            ],
        ) as req:
            mentions = client.resolve_mentions([_commit(author="san.zhang", email="ZHANGSAN@nhsoft.cn")])

        self.assertEqual(req.call_count, 2)
        self.assertEqual(mentions.at_user_ids, {"u2": "张三"})
        self.assertEqual(mentions.commit_users["abcdef123456"][0].userid, "u2")

    def test_skips_ambiguous_duplicate_names_and_falls_back(self) -> None:
        client = DingtalkAppClient(_config(dingtalk_fallback_user_ids=["boss-1"]))

        with patch(
            "air.channels.dingtalk_app.requests.request",
            side_effect=[
                _response(200, {"accessToken": "tok-1"}),
                _response(200, {"list": []}),  # search by email
                _response(200, {"list": ["u-a", "u-b"]}),  # search by name
                _response(200, {"errcode": 0, "result": {"userid": "u-a", "name": "黄涛", "org_email": "a@nhsoft.cn"}}),
                _response(200, {"errcode": 0, "result": {"userid": "u-b", "name": "黄涛", "org_email": "b@nhsoft.cn"}}),
                _response(200, {"errcode": 0, "result": {"userid": "boss-1", "name": "负责人"}}),
            ],
        ):
            mentions = client.resolve_mentions(
                [_commit(author="黄涛", email="personal@gmail.com")],
                contacts=[Contact(name="老张", email="", phone="", regex="none", role="maintainer", dingtalk_userid="u-maint")],
            )

        self.assertEqual(mentions.commit_users, {})
        self.assertEqual(mentions.at_user_ids, {"boss-1": "负责人", "u-maint": "老张"})

    def test_searches_company_users_and_matches_exact_email_among_duplicates(self) -> None:
        client = DingtalkAppClient(_config())

        with patch(
            "air.channels.dingtalk_app.requests.request",
            side_effect=[
                _response(200, {"accessToken": "tok-1"}),
                _response(200, {"list": ["u-a", "u-b"]}),
                _response(200, {"errcode": 0, "result": {"userid": "u-a", "name": "黄涛", "org_email": "other@nhsoft.cn"}}),
                _response(200, {"errcode": 0, "result": {"userid": "u-b", "name": "黄涛", "org_email": "huangt@nhsoft.cn"}}),
            ],
        ):
            mentions = client.resolve_mentions([_commit(author="黄涛", email="huangt@nhsoft.cn")])

        self.assertEqual(mentions.at_user_ids, {"u-b": "黄涛"})

    def test_sends_streaming_group_card_with_at_user_ids(self) -> None:
        client = DingtalkAppClient(_config())

        with patch(
            "air.channels.dingtalk_app.requests.request",
            side_effect=[
                _response(200, {"accessToken": "tok-1"}),
                _response(200, {
                    "success": True,
                    "result": {"deliverResults": [{"spaceType": "IM_GROUP", "success": True}]},
                }),
                _response(200, {"success": True, "result": True}),
            ],
        ) as req:
            track_id = client.send_group_card(
                title="[BLOCKER] 发现问题",
                content="### 详情\n\n有问题 @张三",
                at_user_ids={"u2": "张三"},
            )

        self.assertIsNotNone(track_id)
        assert track_id is not None
        self.assertTrue(track_id.startswith("air_"))

        create_call = req.call_args_list[1]
        self.assertIn("/v1.0/card/instances/createAndDeliver", create_call.args[1])
        body = create_call.kwargs["json"]
        self.assertEqual(body["openSpaceId"], "dtv1.card//IM_GROUP.cidGroup123==")
        self.assertEqual(body["cardData"]["cardParamMap"]["content"], "")
        self.assertEqual(body["imGroupOpenDeliverModel"], {"robotCode": "ding_app_key", "atUserIds": {"u2": "张三"}})

        stream_call = req.call_args_list[2]
        self.assertIn("/v1.0/card/streaming", stream_call.args[1])
        self.assertEqual(stream_call.kwargs["json"]["outTrackId"], track_id)
        self.assertTrue(stream_call.kwargs["json"]["isFinalize"])
        self.assertEqual(stream_call.kwargs["json"]["content"], "### 详情\n\n有问题 @张三")

    def test_sends_static_group_card_and_updates_card_content(self) -> None:
        client = DingtalkAppClient(_config(dingtalk_card_streaming=False, dingtalk_card_content_key="markdown"))

        with patch(
            "air.channels.dingtalk_app.requests.request",
            side_effect=[
                _response(200, {"accessToken": "tok-1"}),
                _response(200, {"success": True, "result": {"deliverResults": [{"success": True}]}}),
                _response(200, {"success": True}),
            ],
        ) as req:
            track_id = client.send_group_card("标题", "静态正文")
            updated = client.update_card_content(track_id or "", "已修复")

        self.assertIsNotNone(track_id)
        self.assertTrue(updated)
        self.assertEqual(req.call_args_list[1].kwargs["json"]["cardData"]["cardParamMap"]["markdown"], "静态正文")
        self.assertEqual(req.call_args_list[2].args[0], "PUT")
        self.assertIn("/v1.0/card/instances", req.call_args_list[2].args[1])

    def test_sends_group_markdown_when_no_template_configured(self) -> None:
        client = DingtalkAppClient(_config(dingtalk_card_template_id=""))

        with patch(
            "air.channels.dingtalk_app.requests.request",
            side_effect=[
                _response(200, {"accessToken": "tok-1"}),
                _response(200, {"processQueryKey": "pqk-1"}),
            ],
        ) as req:
            ok = client.send_group_markdown("标题", "内容")

        self.assertTrue(ok)
        sent = req.call_args_list[1].kwargs["json"]
        self.assertEqual(sent["msgKey"], "sampleMarkdown")
        self.assertEqual(json.loads(sent["msgParam"])["title"], "标题")


if __name__ == "__main__":
    unittest.main()
