"""Bootstrap tests. Never run Docker, load a real plan or talk to a hub."""

import hashlib
import importlib.util
import json
import os
import stat
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "daily_bootstrap", Path(__file__).resolve().parents[1] / "ops" / "setup.py"
)
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)


class Bootstrap(unittest.TestCase):
    def setUp(self):
        self.plan = SimpleNamespace(account="demo", room="练习群", expiry=123456789)
        self.row = dict(
            id="demo",
            authenticated=True,
            connection="online",
            ownUsername="sample",
            profileRecoveryPending=False,
        )
        self.thread = "demo654321@chatroom"
        self.group = dict(
            id=self.thread,
            roomId=self.thread,
            name=self.plan.room,
            displayName=self.plan.room,
            isInGroup=True,
        )
        self.log = StringIO()
        self.enterContext(redirect_stdout(self.log))
        self.enterContext(redirect_stderr(self.log))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(ops, "RUNTIME", self.root))
        self.enterContext(patch.object(ops.time, "time", return_value=123456000))
        self.sub = self.enterContext(patch.object(ops.subprocess, "run"))
        self.input = self.enterContext(patch("builtins.input", return_value="绑定 654321"))
        self.cli = self.enterContext(patch.object(ops, "wx", side_effect=self.command))
        self.private = self.root / "private"
        self.private.mkdir()
        for child in ("monitor", "sender"):
            (self.private / child).mkdir()
        self.grants = []
        self.revoked = []
        self.pages = [[], [self.group]]

    def command(self, *args):
        if args[:2] == ("accounts", "list"):
            return {"items": [self.row]}
        if args[:4] == ("--account", "demo", "groups", "list"):
            if "--cursor" not in args:
                return {"items": self.pages[0], "nextCursor": "another-page"}
            self.assertEqual(args[-1], "another-page")
            return {"items": self.pages[1]}
        if args == ("--account", "demo", "groups", "get", self.thread):
            return self.group
        if args[:2] == ("tokens", "create"):
            self.grants.append(args)
            return {"token": "example-only-" + str(len(self.grants))}
        if args == ("tokens", "list"):
            return {
                "items": [{"id": "old", "name": "unrelated"}]
                + [{"id": str(i), "name": g[2]} for i, g in enumerate(self.grants)]
            }
        if args[:2] == ("tokens", "revoke"):
            self.revoked.append(args[2])
            return {}
        self.fail("Unexpected command")

    def test_pagination_grant_boundaries_and_private_data(self):
        with patch.object(ops.os, "fchown", create=True) as chown:
            ops.bind(self.plan)
        self.assertEqual(len(self.grants), 2)
        self.assertEqual(
            self.grants[0][3:],
            ("--accounts", "demo", "--scopes", "read", "--expires-at", str(self.plan.expiry)),
        )
        self.assertEqual(
            self.grants[1][3:],
            (
                "--accounts",
                "demo",
                "--scopes",
                "read",
                "--scopes",
                "send",
                "--expires-at",
                str(self.plan.expiry),
            ),
        )
        self.assertEqual([c.args[1:] for c in chown.call_args_list], [(24362, 24362)] * 2)
        for i, name in enumerate(("reader", "binding"), 1):
            path = self.private / ("monitor" if name == "reader" else "sender") / (name + ".json")
            record = json.loads(path.read_bytes())
            self.assertEqual(
                record,
                dict(
                    account="demo",
                    own="sample",
                    thread=self.thread,
                    name=self.plan.room,
                    expiry=self.plan.expiry,
                    target=hashlib.sha256(("sample\n" + self.thread).encode()).hexdigest(),
                    token="example-only-" + str(i),
                ),
            )
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
        self.assertNotIn("example-only-", self.log.getvalue())
        self.assertNotIn(self.thread, self.log.getvalue())
        self.sub.assert_not_called()

    def test_no_overwrite(self):
        previous = self.private / "reader.json"
        previous.write_text("previous")
        with self.assertRaises(ops.SetupError):
            ops.bind(self.plan)
        self.assertEqual(previous.read_text(), "previous")
        self.cli.assert_not_called()

    def test_no_match_duplicate_or_not_joined(self):
        for first, last, joined in (
            ([], [], True),
            ([self.group], [self.group], True),
            ([], [self.group], False),
        ):
            self.pages = [first, last]
            self.group["isInGroup"] = joined
            with self.assertRaises(ops.SetupError):
                ops.bind(self.plan)
        self.input.assert_not_called()
        self.assertFalse(self.grants)

    def test_no_consent(self):
        self.input.return_value = "654321"
        with self.assertRaises(ops.SetupError):
            ops.bind(self.plan)
        self.assertFalse(self.grants)

    def test_identity_changed_during_confirmation(self):
        def confirm(_):
            self.row["ownUsername"] = "other"
            return "绑定 654321"

        self.input.side_effect = confirm
        with self.assertRaises(ops.SetupError):
            ops.bind(self.plan)
        self.assertFalse(self.grants)

    def test_expiry(self):
        self.plan.expiry = 1
        with self.assertRaises(ops.SetupError):
            ops.bind(self.plan)
        self.cli.assert_not_called()

    def test_write_failure_only_revokes_new_grants(self):
        if os.name == "nt":
            # Windows prevents unlink of read-only fixtures. The bootstrap itself is Linux-only.
            original_open = os.open
            self.enterContext(
                patch.object(
                    ops.os,
                    "open",
                    side_effect=lambda p, flags, mode: original_open(p, flags, 0o600),
                )
            )
        with patch.object(ops.os, "fchown", create=True, side_effect=[None, OSError()]):
            with self.assertRaises(OSError):
                ops.bind(self.plan)
        self.assertEqual(self.revoked, ["0", "1"])
        self.assertEqual(list(self.private.rglob("*.json")), [])

    def test_online_login_is_idempotent(self):
        ops.login(self.plan)
        self.sub.assert_not_called()

    def test_login_failure_removes_qr_and_hides_output(self):
        self.row["authenticated"] = False
        self.sub.side_effect = [SimpleNamespace(returncode=1), SimpleNamespace(returncode=0)]
        with self.assertRaises(ops.SetupError):
            ops.login(self.plan)
        login, cleanup = self.sub.call_args_list
        self.assertEqual(login.kwargs["stdout"], ops.subprocess.DEVNULL)
        self.assertEqual(login.kwargs["stderr"], ops.subprocess.DEVNULL)
        self.assertIn("--qr-output", login.args[0])
        self.assertEqual(cleanup.args[0], ops.EXEC + ["rm", "-f", login.args[0][-1]])

    @unittest.skipUnless(
        os.name == "posix" and os.getuid() == 0,
        "requires Linux ownership changes in an isolated container",
    )
    def test_init_twice_permissions_and_owner_preserved(self):
        for role in ("sender","monitor"):
            (self.private/role).rmdir()
        self.private.chmod(0o700)
        ops.init()
        original = (self.private / "owner").read_bytes()
        ops.init()
        self.assertEqual(original, (self.private / "owner").read_bytes())
        for name, uid, gid, mode in (
            ("private/owner", 10001, 10001, 0o400),
            ("wx-data", 10001, 10001, 0o700),
            ("wx-cache", 10001, 10001, 0o700),
            ("input", 24362, 1000, 0o2750),
            ("records", 24362, 24362, 0o700),
            ("bridge", 24362, 1000, 0o2750),
            ("export", 24362, 1000, 0o2750),
        ):
            st = (self.root / name).lstat()
            self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)), (uid, gid, mode))


if __name__ == "__main__":
    unittest.main()
