"""Mock HTTP over BytesIO. No network, user configuration, credentials or scheduler."""
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import muse_bridge as bridge

READ = "a" * 64
CHECK = "b" * 64
SAFE = dict(date="2026-01-31", state="no_task", action="none", retry_count=0, checked_ms=1770000000000)


class MemorySocket:
    def __init__(self, raw):
        self.data = BytesIO(raw)
        self.response = BytesIO()

    def settimeout(self, timeout):
        pass

    def makefile(self, *args):
        return self.data

    def sendall(self, data):
        self.response.write(data)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.inspect = self.enterContext(patch("muse_bridge._inspect", return_value=SAFE))
        self.keys = {"status": bridge._digest(READ), "recheck": bridge._digest(CHECK)}

    def invoke(self, path="GET /v1/status", token=READ, extra="", payload=b"", host="127.0.0.1:6189"):
        headers = path + " HTTP/1.1\r\nHost: " + host + "\r\n"
        if token:
            headers += "Authorization: Bearer " + token + "\r\n"
        socket = MemorySocket((headers + extra + "\r\n").encode("ascii") + payload)
        with redirect_stderr(StringIO()) as log:
            bridge.Handler(socket, ("127.0.0.1", 1234), SimpleNamespace(keys=self.keys))
        self.assertFalse(log.getvalue())
        raw = socket.response.getvalue().decode("ascii")
        self.assertNotIn(READ, raw)
        self.assertNotIn(CHECK, raw)
        self.assertIn("Cache-Control: no-store", raw)
        self.assertNotIn("Location:", raw)
        status = int(raw.split(" ")[1])
        value = json.loads(raw.split("\r\n\r\n")[1])
        if status != 200:
            self.assertIn(value, [{"error": "denied"}, {"error": "unavailable"}])
        return status, value

    def test_only_fixed_json_requests(self):
        self.assertEqual(self.invoke(), (200, SAFE))
        self.inspect.assert_called_once_with(False)
        for length, payload in ((0, b""), (2, b"{}")):
            self.inspect.reset_mock()
            headers = f"Content-Type: application/json\r\nContent-Length: {length}\r\n"
            self.assertEqual(self.invoke("POST /v1/recheck", CHECK, headers, payload), (200, SAFE))
            self.inspect.assert_called_once_with(True)

    def test_strict_authorization_and_routing(self):
        self.assertEqual(self.invoke(token=None)[0], 403)
        for token in (CHECK, "x", "c" * 64, READ + " "):
            self.assertEqual(self.invoke(token=token)[0], 403)
        self.assertEqual(self.invoke("POST /v1/recheck", READ, "Content-Length: 0\r\n")[0], 403)
        self.assertEqual(self.invoke(host="example.org")[0], 400)
        for path in ("GET /v1/status?", "GET /v1/status?a=b", "GET //v1/status", "GET /v1/status/",
                     "GET /v1/recheck", "POST /v1/status", "GET http://other.invalid/v1/status", "PUT /v1/status"):
            self.assertGreaterEqual(self.invoke(path)[0], 400)
        for header in ("Authorization: Bearer " + READ, "authorization: invalid", "Cookie: value",
                       "Origin: null", "Referer: x", "X-Forwarded-Host: example.org", "Host: 127.0.0.1:6189",
                       "Transfer-Encoding: chunked", "Connection: Upgrade", "Content-Length: 999999",
                       "Accept: */*\r\n secret", "Accept: x\r\nAccept: y"):
            self.assertGreaterEqual(self.invoke(extra=header+"\r\n")[0], 400)
        self.keys.pop("recheck")
        self.assertEqual(self.invoke("POST /v1/recheck", CHECK, "Content-Length: 0\r\n")[0], 403)
        self.inspect.assert_not_called()

    def test_reject_user_parameters_and_unframed_body(self):
        for header in ("", "Content-Length: -1\r\n", "Content-Length: 3\r\n",
                       "Content-Length: 0\r\nContent-Length: 2\r\n", "Transfer-Encoding: chunked\r\n",
                       "Content-Type: text/plain\r\nContent-Length: 2\r\n", "Content-Length: 2\r\n"):
            self.assertGreaterEqual(self.invoke("POST /v1/recheck", CHECK, header, b"[]")[0], 400)
        headers = "Content-Length: 2\r\nContent-Type: application/json\r\n"
        self.assertEqual(self.invoke("POST /v1/recheck", CHECK, headers, b"[]")[0], 400)
        self.inspect.assert_not_called()

    def test_reject_extra_or_unsafe_results_without_leaks(self):
        for change in (dict(receipt=CHECK), dict(state=READ), dict(action=READ), dict(retry_count=True),
                       dict(retry_count=3), dict(checked_ms=-1), dict(date="2026-02-31")):
            self.inspect.return_value = SAFE | change
            self.assertEqual(self.invoke()[0], 503)
        self.inspect.side_effect = RuntimeError(CHECK)
        self.assertEqual(self.invoke()[0], 503)

    def test_private_file_defaults_and_separate_recheck_opt_in(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        path = directory / "bridge.json"
        if os.name == "nt":
            self.enterContext(patch("local_settings._dpapi", side_effect=lambda b, protect: b[::-1]))
        prompt = self.enterContext(patch("bootstrap._private_input", side_effect=[READ, READ, CHECK, CHECK, CHECK]))
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(bridge.main(["init", str(path)]), 0)
            self.assertEqual(bridge.main(["init", str(path)]), 1)
            self.assertEqual(bridge.load(path), {"status": self.keys["status"]})
            with self.assertRaises(ValueError):
                bridge.load(path, True)
            both = directory / "both.json"
            bridge.initialize(both, True)
            self.assertEqual(bridge.load(both), {"status": self.keys["status"]})
            self.assertEqual(bridge.load(both, True), self.keys)
            with self.assertRaises(ValueError):
                bridge.initialize(directory / "duplicate.json", True)
            self.assertEqual(prompt.call_count, 5)
        for secret in (READ, CHECK):
            self.assertNotIn(secret, output.getvalue())
            self.assertNotIn(secret.encode(), both.read_bytes())
        if os.name == "posix":
            path.chmod(0o644)
            with self.assertRaises(PermissionError):
                bridge.load(path)

    def test_bind_address_is_fixed(self):
        with patch.object(bridge.HTTPServer, "__init__", return_value=None) as factory:
            bridge.Bridge({"status": self.keys["status"]})
        factory.assert_called_once_with(("127.0.0.1", 6189), bridge.Handler)
