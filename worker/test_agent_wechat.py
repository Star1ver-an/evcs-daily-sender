"""No network, credentials, or installed client needed."""

from email.message import Message
import json
import unittest
from unittest.mock import Mock, call, patch

from agent_wechat import AgentWechat, AgentWechatError


TOKEN = "synthetic-token"
ACCOUNT = "test-account"
GROUP = "123456@chatroom"
BASE = "/v1/accounts/" + ACCOUNT
KEY = "ops:example+01"
TEXT = "合成日报\n示例场站"
ONLINE = {"id": ACCOUNT, "authenticated": True, "connection": "online", "ownUsername": "wxid_example",
          "incomingTransport": "native_push", "profileRecoveryPending": False}
JOINED = {"id": GROUP, "roomId": GROUP, "isInGroup": True, "displayName": "A"}
RECEIPT = {"id": "test-01", "state": "queued", "accountId": ACCOUNT, "destination": GROUP}


def reply(body, status=200, mime="application/json"):
    headers = Message()
    headers["Content-Type"] = mime
    response = Mock(status=status, headers=headers, length=0)
    response.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
    return response


class LocalSenderTests(unittest.TestCase):
    def setUp(self):
        # Patch the socket owner, not only the application-level request method.
        self.conn = self.enterContext(patch("agent_wechat.HTTPConnection"))
        self.http = self.conn.return_value
        self.agent = AgentWechat(TOKEN, ACCOUNT, GROUP, own_username="wxid_example", group_name="A",
                                 allow_daily_reports=True)

    def test_one_text_submission_only_after_verified_account_and_group(self):
        self.http.getresponse.side_effect = [reply(ONLINE), reply(JOINED), reply(RECEIPT, 202)]
        self.assertEqual(self.agent.send_text(TEXT, KEY), {"state": "queued", "id": "test-01"})
        self.assertEqual(self.conn.call_args_list, [call("127.0.0.1", 6174, timeout=5)] * 3)
        requests = self.http.request.call_args_list
        self.assertEqual([item.args for item in requests], [
            ("GET", BASE), ("GET", BASE + "/groups/123456%40chatroom"), ("POST", BASE + "/sends")])
        for item in requests:
            self.assertEqual(item.kwargs["headers"]["Authorization"], "Bearer " + TOKEN)
            self.assertNotIn(TOKEN, item.args[1])
        self.assertEqual(requests[-1].kwargs["headers"]["Idempotency-Key"], KEY)
        self.assertEqual(json.loads(requests[-1].kwargs["body"]), {"text": TEXT, "threadId": GROUP})
        self.assertEqual(self.http.close.call_count, 3)

    def test_bad_configuration_or_parameters_make_no_call(self):
        for token, account, group in [(TOKEN, ACCOUNT, "filehelper"), (TOKEN, ACCOUNT, "a/b@chatroom"),
                                      (TOKEN, ACCOUNT, "x@chatroom#"), (TOKEN, "..", GROUP),
                                      (TOKEN, "foo/../other", GROUP), ("abc\r\ndef", ACCOUNT, GROUP)]:
            with self.assertRaises(AgentWechatError):
                AgentWechat(token, account, group)
        for key in ("", "x\nX-Header:1", "a" * 201, " "):
            with self.assertRaises(AgentWechatError):
                self.agent.send_text(TEXT, key)
            with self.assertRaises(AgentWechatError):
                self.agent.lookup(key)
        for body in ("", "\t ", "x\x00", "\ud800", "中" * 22000):
            with self.assertRaises(AgentWechatError):
                self.agent.send_text(body, KEY)
        self.conn.assert_not_called()

    def test_window_can_expire_while_checking_group_and_rename_blocks_submission(self):
        self.http.getresponse.side_effect = [reply(ONLINE), reply(JOINED)]
        with self.assertRaises(AgentWechatError):
            self.agent.send_text(TEXT, KEY, valid=lambda: False)
        bound = AgentWechat(TOKEN, ACCOUNT, GROUP, own_username="wxid_example", group_name="A",
                            allow_daily_reports=True)
        self.http.getresponse.side_effect = [reply(ONLINE), reply(JOINED | {"displayName": "B"})]
        with self.assertRaises(AgentWechatError):
            bound.send_text(TEXT, KEY)
        self.http.getresponse.side_effect = [reply(ONLINE | {"ownUsername": "wxid_new"})]
        with self.assertRaises(AgentWechatError):
            bound.send_text(TEXT, KEY)
        self.assertEqual([c.args[0] for c in self.http.request.call_args_list], ["GET"] * 5)

    def test_test_group_binding_cannot_post_or_register_for_daily_reports(self):
        bound = AgentWechat(TOKEN, ACCOUNT, GROUP, own_username="wxid_example", group_name="A")
        self.assertEqual(bound.binding_hash(), self.agent.target_hash())
        self.assertNotIn(GROUP, bound.binding_hash())
        changed = AgentWechat(TOKEN, ACCOUNT, "654321@chatroom", own_username="wxid_example", group_name="A")
        self.assertNotEqual(bound.binding_hash(), changed.binding_hash())
        with self.assertRaises(AgentWechatError):
            bound.target_hash()
        for key in (KEY, "evcs:daily:2026-12-14:test"):
            with self.assertRaises(AgentWechatError):
                bound.send_text(TEXT, key)
        self.conn.assert_not_called()

    def test_unknown_or_mismatched_identity_cannot_submit(self):
        for delta in ({"id": "other"}, {"authenticated": 1}, {"connection": "reconnecting"},
                      {"incomingTransport": "simulator_push"}, {"ownUsername": None}, {"profileRecoveryPending": True}):
            self.http.getresponse.side_effect = [reply(ONLINE | delta)]
            with self.assertRaises(AgentWechatError):
                self.agent.send_text(TEXT, KEY)
        for delta in ({"id": "other@chatroom"}, {"roomId": "other@chatroom"}, {"isInGroup": None},
                      {"isInGroup": False}, {"isInGroup": 1}, {"accountId": "other"}):
            self.http.getresponse.side_effect = [reply(ONLINE), reply(JOINED | delta)]
            with self.assertRaises(AgentWechatError):
                self.agent.send_text(TEXT, KEY)
        self.assertTrue(all(item.args[0] == "GET" for item in self.http.request.call_args_list))

    def test_lookup_preserves_all_states_and_encodes_the_original_key(self):
        for state in ("accepted", "failed", "queued", "submitting", "needs_review", "cancelled"):
            self.http.getresponse.return_value = reply(RECEIPT | {"state": state})
            self.assertEqual(self.agent.lookup(KEY), {"id": "test-01", "state": state})
        self.assertEqual(self.http.request.call_args.args, ("GET", BASE + "/sends/by-idempotency-key?key=ops%3Aexample%2B01"))
        self.http.getresponse.return_value = reply({"error": {"code": "not_found"}}, 404)
        self.assertIsNone(self.agent.lookup(KEY))
        self.assertTrue(all(item.args[0] == "GET" for item in self.http.request.call_args_list))

    def test_reject_ambiguous_receipts_for_both_requests(self):
        for bad in ({"id": ""}, {"accountId": "other"}, {"destination": "other@chatroom"},
                    {"state": "unknown"}, {"state": []}, {"destination": None}):
            self.http.getresponse.side_effect = [reply(ONLINE), reply(JOINED), reply(RECEIPT | bad, 202),
                                                 reply(RECEIPT | bad)]
            with self.assertRaises(AgentWechatError):
                self.agent.send_text(TEXT, KEY)
            with self.assertRaises(AgentWechatError):
                self.agent.lookup(KEY)

    def test_bad_status_redirect_and_invalid_json_never_count_as_key_absence(self):
        short = reply(RECEIPT)
        short.length = 1
        for bad in (reply({"error": {"code": "account_not_found"}}, 404), reply({}, 404),
                    reply({}, 410), reply({}, 401), reply({}, 503), reply({}, 307),
                    reply({}, 409), reply(b"[]"), reply(b"{bad"), reply(b'{"id":0,"id":1}'),
                    reply(b"x" * 1048577), reply(RECEIPT, mime="text/html"), short):
            self.http.getresponse.return_value = bad
            with self.assertRaises(AgentWechatError):
                self.agent.lookup(KEY)
        self.assertTrue(all(item.args[0] == "GET" for item in self.http.request.call_args_list))

    def test_post_timeout_or_redirect_is_never_replayed_and_errors_do_not_expose_secrets(self):
        redirected = reply({"message": TEXT + TOKEN}, 307)
        redirected.headers["Location"] = "https://invalid.example/"
        for failure in (TimeoutError(TOKEN + TEXT), redirected, reply({"error": TEXT + TOKEN}, 500)):
            self.http.reset_mock()
            self.http.getresponse.side_effect = [reply(ONLINE), reply(JOINED), failure]
            with self.assertRaises(AgentWechatError) as caught:
                self.agent.send_text(TEXT, KEY)
            self.assertNotIn(TEXT, str(caught.exception))
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertEqual([r.args[0] for r in self.http.request.call_args_list], ["GET", "GET", "POST"])
            self.assertEqual(self.http.close.call_count, 3)


if __name__ == "__main__":
    unittest.main()
