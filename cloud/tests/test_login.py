"""Synthetic images, local sockets and an inert CLI double. No real login or network."""

import base64
import hashlib
import json
import os
import socket
import stat
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import login as m


def png(extra=b"", width=1):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", width, width, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + (chunk(b"tEXt", extra) if extra else b"")
            + chunk(b"IDAT", zlib.compress(b"\0\0")) + chunk(b"IEND", b""))


class TestLogin(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(m, "TMP", self.root))
        self.enterContext(patch.object(socket, "SO_PEERCRED", 17, create=True))
        self.enterContext(patch("socket.socket", side_effect=AssertionError("network forbidden")))
        self.token = MagicMock()
        self.token.__str__.return_value = "/run/login/token"
        self.token.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFREG | 0o400, st_uid=m.UID, st_size=64)
        self.enterContext(patch.object(m, "TOKEN", self.token))
        self.started = (m.PLAN.expiry or 2_000_000_000) - 86400
        self.now = 10.0
        self.enterContext(patch.object(m, "time", SimpleNamespace(
            monotonic=lambda: self.now, time=lambda: self.started + self.now, sleep=self.advance)))
        self.cfg = dict(account=m.PLAN.account, name=m.PLAN.room, token="not-a-real-token",
                        own="synthetic-owner", thread="fake@chatroom", expiry=self.started + 86400,
                        target=hashlib.sha256(b"synthetic-owner\nfake@chatroom").hexdigest())
        self.enterContext(patch.object(m, "credentials", return_value=self.cfg))
        self.account = dict(id=m.PLAN.account, ownUsername=self.cfg["own"], authenticated=False,
                            connection="disconnected", profileRecoveryPending=False,
                            incomingTransport="native_push", operationId="do-not-return")
        self.get = self.enterContext(patch.object(m.Reader, "get", return_value=self.account))
        self.proc = Mock()
        self.proc.poll.return_value = None
        self.image = png(b"untrusted\0do-not-return")
        self.spawn = self.enterContext(patch.object(subprocess, "Popen", side_effect=self.fake_wx))
        self.login = m.Login()
        self.addCleanup(self.login.close)

    def advance(self, seconds):
        self.now += seconds

    def fake_wx(self, args, **opts):
        self.path = Path(args[-1])
        self.assertEqual(self.path.parent.parent, self.root)
        if self.image is not None:
            self.path.write_bytes(self.image)
        return self.proc

    def reply(self, body, *, peer=1000, extra=b""):
        raw = body if isinstance(body, bytes) else (json.dumps(body) + "\n").encode()
        conn = Mock()
        conn.getsockopt.return_value = struct.pack("iII", 27, peer, 1000)
        conn.recv.side_effect = [raw[:6], raw[6:], extra, b""]
        m.handle(conn, self.login)
        wire = conn.sendall.call_args.args[0]
        self.assertTrue(wire.endswith(b"\n") and wire.count(b"\n") == 1)
        for field in (self.cfg["token"], self.cfg["own"], "do-not-return", "fake@chatroom"):
            self.assertNotIn(field.encode(), wire)
        result = json.loads(wire)
        self.assertFalse(set(result) - {"state", "session", "qr", "expiresMs"})
        return result

    def start(self):
        return self.reply({"action": "start"})

    def request(self, action="status", session=None):
        return self.reply(dict(action=action, session=session or self.login.session))

    def sample(self, seconds=2):
        self.advance(seconds)
        self.login.tick()
        return self.request()

    def test_disconnected_starts_scoped_cli_and_hides_every_other_field(self):
        response = self.start()
        self.assertEqual(response["state"], "waiting")
        self.assertRegex(response["session"], "^[a-f0-9]{32}$")
        self.assertEqual(response["expiresMs"], int((self.started + self.now + 240) * 1000))
        self.assertEqual(base64.b64decode(response["qr"], validate=True), png())
        self.assertFalse(self.path.exists())
        self.assertRegex(self.path.name, r"^[a-f0-9]{32}\.png$")
        self.assertNotIn(response["session"], str(self.path))
        self.assertEqual(self.request(), response)
        self.get.assert_called_once_with("")
        self.spawn.assert_called_once()
        args, opts = self.spawn.call_args
        self.assertEqual(args[0], ["/usr/local/bin/wx", "--server", "http://127.0.0.1:6174",
                                  "--token-file", "/run/login/token", "--account", m.PLAN.account,
                                  "--json", "auth", "login", "--strategy", "qr", "--qr-refresh",
                                  "manual", "--timeout", "240", "--qr-output", str(self.path)])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(opts[stream], subprocess.DEVNULL)
        self.assertFalse(opts["shell"])
        self.assertTrue(opts["close_fds"])
        self.assertEqual(opts["umask"], 0o077)
        self.assertNotIn("HTTP_PROXY", opts["env"])
        self.assertEqual(opts["env"]["XDG_CONFIG_HOME"], str(self.path.parent))
        self.assertEqual(opts["env"]["XDG_DATA_HOME"], str(self.path.parent))

    def test_session_cannot_be_recovered_or_cancelled_by_another_tab(self):
        self.account["connection"] = "offline"
        original = self.start()
        self.assertEqual(original["state"], "waiting")
        self.assertEqual(self.start(), {"state": "busy"})
        for action in ("status", "cancel"):
            self.assertEqual(self.request(action, "f" * 32), {"state": "expired"})
        self.proc.terminate.assert_not_called()
        self.assertEqual(self.request(), original)
        self.assertEqual(self.request("cancel"), {"state": "cancelled"})
        self.assertEqual(self.request(), {"state": "cancelled"})
        self.proc.terminate.assert_called_once()
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual(self.start(), {"state": "busy"})
        self.advance(16)
        self.assertNotEqual(self.start()["session"], original["session"])
        self.assertEqual(self.request("cancel", original["session"]), {"state": "expired"})
        self.assertEqual(self.request()["state"], "waiting")

    def test_start_rate_limit_includes_cancelled_sessions(self):
        for _ in range(3):
            self.assertEqual(self.start()["state"], "waiting")
            self.request("cancel")
            self.advance(20)
        self.assertEqual(self.start(), {"state": "busy"})
        self.assertEqual(self.spawn.call_count, 3)
        self.advance(241)
        self.assertEqual(self.start()["state"], "waiting")

    def test_scanned_and_cli_completion_do_not_prove_login(self):
        self.start()
        self.account["loginStatus"] = "scanned"
        self.assertEqual(self.sample()["state"], "scanned")
        self.assertNotIn("qr", self.request())
        self.proc.poll.return_value = 0
        self.account.update(authenticated=True, connection="online", profileRecoveryPending=True)
        self.assertEqual(self.sample()["state"], "syncing")
        self.account.update(profileRecoveryPending=False)
        for _ in range(15):
            self.assertEqual(self.sample()["state"], "syncing")
            self.assertNotIn("qr", self.request())
        self.assertEqual(self.sample(), {"state": "online"})
        self.proc.terminate.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))
        self.assertTrue(all(call.args == ("",) for call in self.get.call_args_list))

    def test_online_or_reconnecting_account_is_not_interrupted(self):
        for changes, expected in (
            (dict(connection="online", authenticated=True), "online"),
            (dict(connection="disconnected", authenticated=True), "busy"),
            (dict(connection="online", authenticated=True, profileRecoveryPending=True), "busy"),
            (dict(connection="connecting"), "failed"),
            (dict(authenticated=0), "failed"),
            (dict(profileRecoveryPending=True), "failed"),
            (dict(ownUsername=""), "failed"),
            (dict(ownUsername="someone-else"), "mismatch"),
            (dict(id="wrong-slot"), "mismatch"),
        ):
            with self.subTest(changes=changes), patch.dict(self.account, changes):
                self.assertEqual(self.start(), {"state": expected})
                self.advance(301)
        self.get.side_effect = OSError("do-not-return")
        self.assertEqual(self.start(), {"state": "failed"})
        self.spawn.assert_not_called()

    def test_mismatch_during_login_or_rotated_binding_hides_qr(self):
        for data, changes in [(self.account, {"ownUsername": "different"}),
                              (self.account, {"id": "other"}), (self.cfg, {"target": "0" * 64})]:
            self.assertEqual(self.start()["state"], "waiting")
            with patch.dict(data, changes):
                self.assertEqual(self.sample(), {"state": "mismatch"})
            self.assertFalse(list(self.root.iterdir()))
            self.advance(16)
        self.assertEqual(self.proc.terminate.call_count, 3)

    def test_renewed_read_token_does_not_break_sync_but_recovery_resets_timer(self):
        self.start()
        self.cfg["token"] = "rotated-synthetic-token"
        self.account.update(authenticated=True, connection="online")
        for _ in range(12):
            self.assertEqual(self.sample()["state"], "syncing")
        self.account["profileRecoveryPending"] = True
        self.assertEqual(self.sample()["state"], "syncing")
        self.account["profileRecoveryPending"] = False
        for _ in range(10):
            self.assertEqual(self.sample()["state"], "syncing")
        self.assertEqual(self.sample(35)["state"], "syncing")  # no observations during the gap
        for _ in range(14):
            self.assertEqual(self.sample()["state"], "syncing")
        self.assertEqual(self.sample(), {"state": "online"})

    def test_falls_offline_again_during_stability_check(self):
        for auth, connection in ((False, "disconnected"), (False, "offline"), (True, "disconnected")):
            self.assertEqual(self.start()["state"], "waiting")
            self.account.update(authenticated=True, connection="online")
            self.assertEqual(self.sample()["state"], "syncing")
            self.account.update(authenticated=auth, connection=connection)
            for _ in range(3):
                self.assertEqual(self.sample()["state"], "syncing")
            self.assertEqual(self.sample(), {"state": "failed"})
            self.assertFalse(list(self.root.iterdir()))
            self.account["authenticated"] = False
            self.advance(20)

    def test_cli_timeout_and_nonzero_exit_clean_up_without_client_poll(self):
        self.start()
        self.proc.wait.side_effect = [subprocess.TimeoutExpired("wx", 1), 0]
        self.advance(240)
        self.login.tick()
        self.proc.terminate.assert_called_once()
        self.proc.kill.assert_called_once()
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual(self.request(), {"state": "expired"})
        self.start()
        self.proc.poll.return_value = 1
        self.login.tick()
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual(self.request(), {"state": "failed"})

    def test_missing_or_invalid_png_and_cli_start_failure_are_sanitized(self):
        for raw in (None, b"not-png", png()[:-4], png() + b"do-not-return", png(width=2049),
                    b"\0" * (m.QR_LIMIT + 1), png()[:-1] + b"X"):
            self.image = raw
            self.assertEqual(self.start(), {"state": "failed"})
            self.assertFalse(list(self.root.iterdir()))
            self.advance(301)
        self.spawn.side_effect = OSError("do-not-return")
        self.assertEqual(self.start(), {"state": "failed"})
        self.assertFalse(list(self.root.iterdir()))

    def test_only_private_login_token_and_fresh_reader_are_accepted(self):
        for mode, uid in ((stat.S_IFREG | 0o440, m.UID), (stat.S_IFREG | 0o400, 0),
                          (stat.S_IFLNK | 0o400, m.UID)):
            self.token.lstat.return_value = SimpleNamespace(st_mode=mode, st_uid=uid, st_size=20)
            self.assertEqual(self.start(), {"state": "failed"})
            self.advance(16)
        self.advance(90000)
        self.assertEqual(self.start(), {"state": "failed"})
        self.spawn.assert_not_called()

    def test_invalid_frame_or_uid_cannot_launch_or_supply_arguments(self):
        valid = b'{"action":"start"}\n'
        for raw in (b"", valid[:-1], valid + valid, valid + b"\n", valid[:-1] + b"\r\n",
                    b" " * (256 - len(valid)) + valid, b'{"action":"start","action":"start"}\n',
                    b'{}\n', b'[]\n', b'null\n', b'\xff\n', {"action": "cancel"}, {"action": "logout"},
                    dict(action="start", session="a" * 32), dict(action="status", session="A" * 32),
                    dict(action="status", session="a" * 33), dict(action="cancel", session=1),
                    dict(action="start", args=["--server", "invalid"]), dict(action="start", account="other"),
                    dict(action="start", token="do-not-return"), dict(action="start", text="unsupported")):
            self.assertEqual(self.reply(raw), {"state": "failed"})
        self.assertEqual(self.reply(valid, extra=valid), {"state": "failed"})
        for peer in (0, m.UID, 1001):
            self.assertEqual(self.reply(valid, peer=peer), {"state": "failed"})
        self.get.assert_not_called()
        self.spawn.assert_not_called()


@unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux peer credentials")
class TestLoginSocket(unittest.TestCase):
    def test_disabled_by_default(self):
        with patch.dict(os.environ, {"EVCS_WECHAT_LOGIN": "0"}), patch.object(m, "Login") as login:
            with self.assertRaises(ValueError):
                m.serve()
            login.assert_not_called()

    def test_private_socket_and_half_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            directory.chmod(0o2750)
            with (patch.object(m, "SOCK", directory / "login.sock"),
                  patch.object(m, "UID", os.getuid()), patch.object(m, "PEER", os.getgid()),
                  socket.socket(socket.AF_UNIX) as server):
                m.bind(server)
                self.assertEqual(stat.S_IMODE(m.SOCK.stat().st_mode), 0o660)
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(2)
                    peer.connect(str(m.SOCK))
                    peer.sendall(b'{"action":"start"}\n')
                    peer.shutdown(socket.SHUT_WR)
                    conn, _ = server.accept()
                    client = Mock()
                    client.request.return_value = {"state": "busy"}
                    with conn:
                        m.handle(conn, client)
                    client.request.assert_called_once_with(b'{"action":"start"}\n')
                    self.assertEqual(peer.recv(256), b'{"state":"busy"}\n')

    def test_refuse_wrong_directory_or_existing_non_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with (patch.object(m, "SOCK", directory / "login.sock"),
                  patch.object(m, "UID", os.getuid()), patch.object(m, "PEER", os.getgid())):
                with self.assertRaises(ValueError):
                    m.bind(Mock())
                directory.chmod(0o2750)
                m.SOCK.write_bytes(b"keep")
                with self.assertRaises(ValueError):
                    m.bind(Mock())
                self.assertEqual(m.SOCK.read_bytes(), b"keep")
