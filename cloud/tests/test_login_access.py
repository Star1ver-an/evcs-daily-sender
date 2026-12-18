"""Offline admin grant tests: fake Hub, synthetic bindings and a fresh temporary directory."""

import hashlib
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))
import login_access as access
import settings


@unittest.skipUnless(sys.platform.startswith("linux") and os.getuid() == 0, "isolated Linux ownership checks")
class LoginAccess(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(self.output))
        self.enterContext(patch("socket.socket", side_effect=AssertionError("no network")))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("no CLI")))
        self.now = 2_000_000_000
        self.enterContext(patch.object(access.time, "time", side_effect=lambda: self.now))
        self.enterContext(patch.object(access.bootstrap, "RUNTIME", self.root))
        self.plan = replace(settings.PLAN, last_day=None)
        self.enterContext(patch.object(settings, "PLAN", self.plan))
        self.approve = self.enterContext(patch("builtins.input", return_value="签发登录授权"))
        self.transport = self.enterContext(patch.object(access.renew, "request", side_effect=self.request))
        self.private = self.root / "private"
        self.private.mkdir(mode=0o700)
        self.path = self.private / "login/token"
        self.bridge = self.root / "login-bridge"
        self.stage = self.private / ".login-pending"
        self.owner = "fake-owner-only-" + "0" * 32
        access.bootstrap.write_new(self.private / "owner", self.owner.encode() + b"\n", 10001)
        self.identity = dict(account=self.plan.account, name=self.plan.room, own="fake-owner-id",
                             thread="sample@chatroom", expiry=self.now + 30 * 86400,
                             target=hashlib.sha256(b"fake-owner-id\nsample@chatroom").hexdigest())
        for role, (name, _) in access.renew.ROLES.items():
            folder = self.private / role
            access.bootstrap.ensure_dir(folder, 0, 24362, 0o710)
            access.renew.save(folder / name, dict(self.identity, token="fake-" + role), 24362)
        self.account = dict(id=self.plan.account, ownUsername=self.identity["own"],
                            connection="disconnected", authenticated=False)
        self.grants = [dict(id="unrelated", name="other", scopes=["admin"], revoked=False)]
        self.lost, self.reject, self.broken = False, False, {}

    def request(self, token, url, data=None):
        if url == "/v1/accounts/" + self.plan.account:
            self.assertIsNone(data)
            self.assertEqual(token, "fake-monitor")
            return deepcopy(self.account)
        self.assertEqual((token, url), (self.owner, "/v1/tokens"))
        if data is None:
            if self.reject and len(self.grants) > 1:
                raise OSError("private-response-detail")
            return dict(items=deepcopy(self.grants))
        self.assertEqual(set(data), {"name", "scopes", "accounts", "expiresAt"})
        self.assertEqual(data["scopes"], ["read", "login"])
        self.assertEqual(data["accounts"], [self.plan.account])
        self.assertEqual(data["expiresAt"], self.now + 30 * 86400)
        self.assertRegex(data["name"], r"^wx-login-[0-9a-f]{24}$")
        grant = dict(data, id=f"synthetic-{len(self.grants)}", revoked=False)
        self.grants.append(grant)
        if self.lost:
            raise OSError("private-response-detail")
        return dict(token="login-secret-" + grant["id"], grant=grant | self.broken)

    def tearDown(self):
        for secret in (self.owner, "fake-owner-id", "fake-sender", "fake-monitor", "login-secret-",
                       "sample@chatroom", "private-response-detail", "wx-login-"):
            self.assertNotIn(secret, self.output.getvalue())
        self.assertEqual(self.grants[0], dict(id="unrelated", name="other", scopes=["admin"], revoked=False))
        for call in self.transport.call_args_list:
            self.assertIn(call.args[1], ("/v1/accounts/" + self.plan.account, "/v1/tokens"))

    def test_issue_then_rotate_with_no_login_or_revoke(self):
        self.assertEqual(access.main(["issue"]), 0)
        for path, expected in ((self.path.parent, (0, 24362, 0o710)),
                               (self.path, (24362, 24362, 0o400)), (self.bridge, (24362, 1000, 0o2750))):
            st = path.lstat()
            self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)), expected)
        self.assertEqual(self.path.read_bytes(), b"login-secret-synthetic-1\n")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertFalse(self.stage.exists())
        self.assertEqual(access.main(["issue"]), 1)
        self.approve.return_value = "轮换登录授权"
        self.now += 27 * 86400
        with self.path.open("rb") as old:
            self.assertEqual(access.main(["rotate"]), 0)
            self.assertEqual(old.read(), b"login-secret-synthetic-1\n")
            self.assertNotEqual(os.fstat(old.fileno()).st_ino, self.path.stat().st_ino)
        self.assertEqual(self.path.read_bytes(), b"login-secret-synthetic-2\n")
        self.assertFalse(self.grants[1]["revoked"])
        self.assertEqual(len(self.grants), 3)
        self.assertNotEqual(self.grants[1]["name"], self.grants[2]["name"])

    def test_confirmation_and_explicit_admin_mode_required(self):
        for args in ([], ["issue", "--yes"], ["login"], ["--account", "other"]):
            self.assertEqual(access.main(args), 2)
        with patch.object(os, "geteuid", return_value=1000):
            self.assertEqual(access.main(["issue"]), 1)
        self.transport.assert_not_called()
        self.assertEqual(access.main(["rotate"]), 1)
        self.approve.return_value = "yes"
        self.assertEqual(access.main(["issue"]), 1)
        self.assertFalse(self.path.parent.exists() or self.bridge.exists())
        self.assertEqual(len(self.grants), 1)

    def test_unbound_mismatch_or_changed_during_confirmation(self):
        for change in (dict(id="another"), dict(ownUsername="another"), dict(ownUsername=None)):
            with patch.dict(self.account, change):
                self.assertEqual(access.main(["issue"]), 1)
        self.approve.assert_not_called()

        def change_identity(_):
            self.account["ownUsername"] = "other"
            return "签发登录授权"

        self.approve.side_effect = change_identity
        self.assertEqual(access.main(["issue"]), 1)
        self.assertEqual(len(self.grants), 1)
        self.transport.reset_mock()
        sender = self.private / "sender/binding.json"
        access.renew.save(sender, dict(self.identity, target="0" * 64, token="invalid"), 24362)
        self.assertEqual(access.main(["issue"]), 1)
        sender.unlink()
        self.assertEqual(access.main(["issue"]), 1)
        self.transport.assert_not_called()

    def test_bad_files_permissions_and_expired_bindings_fail_closed(self):
        self.path.parent.symlink_to(self.private / "sender", target_is_directory=True)
        self.assertEqual(access.main(["issue"]), 1)
        self.path.parent.unlink()
        self.bridge.mkdir(mode=0o755)
        self.assertEqual(access.main(["issue"]), 1)
        self.bridge.rmdir()
        self.path.symlink_to(self.private / "owner")
        self.assertEqual(access.main(["rotate"]), 1)
        self.path.unlink()
        self.now += 31 * 86400
        self.assertEqual(access.main(["issue"]), 1)
        self.assertEqual(len(self.grants), 1)

    def test_bad_scope_or_unexpected_account_refused(self):
        for broken in (dict(scopes=["login"]), dict(scopes=["read", "login", "send"]), dict(scopes=["admin"]),
                       dict(accounts=["*"]), dict(revoked=True), dict(expiresAt=self.now + 1)):
            with self.subTest(broken=broken):
                self.grants = self.grants[:1]
                self.broken = broken
                self.assertEqual(access.main(["issue"]), 1)
                self.assertFalse(self.path.exists() or self.stage.exists())

    def test_unknown_post_outcome_does_not_issue_again(self):
        self.lost = True
        self.assertEqual(access.main(["issue"]), 1)
        self.lost = False
        self.assertEqual(access.main(["issue"]), 1)
        self.assertEqual(len(self.grants), 2)
        self.assertFalse(self.path.exists())

    def test_directory_does_not_expose_additional_private_files(self):
        access.bootstrap.ensure_dir(self.path.parent, 0, 24362, 0o710)
        (self.path.parent / "other").write_bytes(b"unexpected")
        self.assertEqual(access.main(["issue"]), 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(self.grants), 1)

    def test_committed_but_uncleared_stage_does_not_prevent_next_rotation(self):
        self.assertEqual(access.main(["issue"]), 0)
        access.renew.save(self.stage, {"token": access.current(self.path), "grant": self.grants[1]}, 0)
        self.approve.return_value = "轮换登录授权"
        self.now += 28 * 86400
        self.assertEqual(access.main(["rotate"]), 0)
        self.assertFalse(self.stage.exists())
        self.assertEqual(len(self.grants), 3)

    def test_interrupted_grant_verification_is_recoverable_only_by_root(self):
        self.reject = True
        self.assertEqual(access.main(["issue"]), 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.stage.stat().st_uid, 0)
        self.assertEqual(stat.S_IMODE(self.stage.stat().st_mode), 0o400)
        self.reject = False
        self.grants[1]["scopes"] = ["admin"]
        self.assertEqual(access.main(["issue"]), 1)
        self.assertFalse(self.path.exists())
        self.grants[1]["scopes"] = ["read", "login"]
        self.assertEqual(access.main(["issue"]), 0)
        self.assertFalse(self.stage.exists())
        self.assertEqual(len(self.grants), 2)

    def test_atomic_replace_failure_keeps_old_and_reuses_pending(self):
        self.assertEqual(access.main(["issue"]), 0)
        self.approve.return_value = "轮换登录授权"
        self.now += 86400
        old = self.path.read_bytes()
        replace_file = os.replace

        def fail(src, dst):
            if dst == self.path:
                raise OSError("private-response-detail")
            replace_file(src, dst)

        with patch.object(os, "replace", side_effect=fail):
            self.assertEqual(access.main(["rotate"]), 1)
        self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(access.main(["rotate"]), 0)
        self.assertNotEqual(self.path.read_bytes(), old)
        self.assertEqual(len(self.grants), 3)
