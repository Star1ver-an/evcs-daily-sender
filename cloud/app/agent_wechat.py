"""Agent-WeChat v4.8.0 adapter for a single, explicitly bound ordinary WeChat group.

The caller persists a stable idempotency key before submission. A lost response
requires lookup with that key, never a new submission based on an exception.
"""

from http.client import HTTPConnection, HTTPException
from hashlib import sha256
import json
import re
from urllib.parse import quote, urlencode


class AgentWechatError(RuntimeError):
    """Sanitized local error. An exception is not proof the message was rejected."""


_STATES = {"queued", "submitting", "accepted", "failed", "needs_review", "cancelled"}
_MAX_RESPONSE = 1024 * 1024


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _key(value: str | None) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,200}", value):
        raise AgentWechatError("任务编号无效")
    return value


class AgentWechat:
    """Requires only the bound account's read and send scopes."""

    def __init__(self, token: str, account_id: str, thread_id: str, *, own_username=None, group_name=None,
                 allow_daily_reports=False):
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise AgentWechatError("本机令牌格式无效")
        if not isinstance(account_id, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", account_id):
            raise AgentWechatError("请指定本机账号 ID")
        if not isinstance(thread_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,247}@chatroom", thread_id):
            raise AgentWechatError("请指定普通微信群会话 ID")
        self._token = token
        self._account = account_id
        self._thread = thread_id
        self._own_username = own_username
        self._group_name = group_name
        self._allow_daily_reports = allow_daily_reports is True
        self._base = "/v1/accounts/" + quote(account_id, safe="")

    def target_hash(self) -> str:
        if not self._allow_daily_reports:
            raise AgentWechatError("该绑定未授权接收正式日报")
        return self.binding_hash()

    def binding_hash(self) -> str:
        """Stable routing proof for heartbeat checks, including read-only test groups."""
        if (not isinstance(self._own_username, str) or not self._own_username.strip()
                or not isinstance(self._group_name, str) or not self._group_name.strip()):
            raise AgentWechatError("本机缺少完整的账号和群绑定")
        return sha256((self._own_username + "\n" + self._thread).encode("utf-8")).hexdigest()

    @property
    def group_name(self):
        return self._group_name

    def _request(self, path: str, *, data: bytes | None = None, key: str | None = None,
                 allow_missing: bool = False) -> dict | None:
        # A direct loopback socket ignores system proxies and never follows redirects.
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        if data is not None:
            headers.update({"Content-Type": "application/json", "Idempotency-Key": _key(key)})
        conn = HTTPConnection("127.0.0.1", 6174, timeout=5)
        try:
            conn.request("GET" if data is None else "POST", self._base + path, body=data, headers=headers)
            response = conn.getresponse()
            missing = allow_missing and response.status == 404
            if not missing and response.status != (200 if data is None else 202):
                raise AgentWechatError(f"本机微信服务请求未通过（HTTP {response.status}）")
            if response.headers.get_content_type() != "application/json":
                raise AgentWechatError("本机微信服务未返回 JSON")
            raw = response.read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE or response.length not in (None, 0):
                raise AgentWechatError("本机微信服务响应过大或不完整")
            result = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            if not isinstance(result, dict):
                raise AgentWechatError("本机微信服务响应格式异常")
            if missing:
                if result == {"error": {"code": "not_found"}}:
                    return None
                raise AgentWechatError("无法确认发送记录是否存在")
            return result
        except (OSError, HTTPException, ValueError, RecursionError):
            # Neither an upstream error body nor a low-level exception may be logged.
            raise AgentWechatError("本机微信服务通信异常，操作结果未确认") from None
        finally:
            conn.close()

    def check_target(self) -> None:
        """Check the saved account and its single saved group. No directory scan."""
        account = self._request("")
        if (not account or account.get("id") != self._account
                or (self._own_username is not None and account.get("ownUsername") != self._own_username)
                or account.get("authenticated") is not True or account.get("connection") != "online"
                or not isinstance(account.get("ownUsername"), str) or not account["ownUsername"].strip()
                or account.get("incomingTransport") not in ("native_push", "heartbeat_polling")
                or account.get("profileRecoveryPending") is not False):
            raise AgentWechatError("专用微信账号未在线或身份未确认")
        group = self._request("/groups/" + quote(self._thread, safe=""))
        if (not group or group.get("id") != self._thread or group.get("roomId") != self._thread
                or (self._group_name is not None and group.get("displayName") != self._group_name)
                or group.get("isInGroup") is not True or group.get("accountId", self._account) != self._account):
            raise AgentWechatError("指定群身份或专号成员资格未确认")

    def _receipt(self, result: dict | None) -> dict[str, str]:
        if (not result or result.get("accountId") != self._account or result.get("destination") != self._thread
                or not isinstance(result.get("state"), str) or result["state"] not in _STATES
                or not isinstance(result.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", result["id"])):
            raise AgentWechatError("发送记录的账号、群、状态或编号无法确认")
        return {"state": result["state"], "id": result["id"]}

    def send_text(self, text: str, key: str, *, valid=lambda: True) -> dict[str, str]:
        """Submit once. A 202 is a receipt, not an acknowledgement of delivery."""
        _key(key)
        self.target_hash()  # A read-only binding cannot submit, including via direct calls.
        try:
            if not isinstance(text, str) or not text.strip() or "\x00" in text or len(text.encode("utf-8")) > 65536:
                raise AgentWechatError("日报正文无效或超过 64 KiB")
        except UnicodeError:
            raise AgentWechatError("日报正文编码无效") from None
        self.check_target()
        body = json.dumps({"threadId": self._thread, "text": text}, ensure_ascii=False).encode("utf-8")
        if not valid():
            raise AgentWechatError("核验账号与群后已超出发送时段，暂停提交")
        return self._receipt(self._request("/sends", data=body, key=key))

    def lookup(self, key: str) -> dict[str, str] | None:
        """Read the original receipt even while offline. None is not permission to retry."""
        path = "/sends/by-idempotency-key?" + urlencode({"key": _key(key)})
        result = self._request(path, allow_missing=True)
        return None if result is None else self._receipt(result)
