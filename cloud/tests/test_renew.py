"""Isolated lease logic. The transport and uid changes are mocked, the filesystem is real."""

import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import renew


class Hub:
    def __init__(self):
        self.rows = []
        self.account = {
            "id": "sample",
            "ownUsername": "fake-user",
            "authenticated": True,
            "profileRecoveryPending": False,
            "connection": "online",
        }
        self.lost = False
        self.denied = False

    def __call__(self, token, path, data=None):
        if path == "/v1/accounts/sample" and data is None:
            if self.denied and token != "owner-example":
                raise renew.RenewalError("hub_unavailable")
            return self.account.copy()
        if path != "/v1/tokens" or token != "owner-example":
            raise AssertionError("unexpected request")
        if data is None:
            return {"items": deepcopy(self.rows)}
        row = dict(data, id=f"row-{len(self.rows)}", revoked=False)
        self.rows.append(row)
        if self.lost:
            raise renew.RenewalError("hub_unavailable")
        return {"token": "sample-" + row["id"], "grant": deepcopy(row)}


class Renewal(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plan = SimpleNamespace(account="sample", room="练习群", continuous=True, expiry=None)
        self.now = 2_000_000_000
        self.enterContext(patch.object(renew.time, "time", side_effect=lambda: self.now))
        self.enterContext(patch.object(renew, "LEASES", self.root))
        self.enterContext(patch.object(renew, "OWNER", self.root / "owner"))
        self.hub = Hub()
        self.enterContext(patch.object(renew, "request", side_effect=self.hub))
        # Permit tests under an unprivileged runner with no CAP_CHOWN.
        self.enterContext(patch.object(renew.os, "fchown"))
        self.enterContext(patch.object(renew, "secure_read", side_effect=self.read_file))
        renew.OWNER.write_bytes(b"owner-example\n")
        renew.OWNER.chmod(0o400)
        self.paths = {}
        for role, (name, _) in renew.ROLES.items():
            path = self.root / role / name
            path.parent.mkdir(mode=0o700)
            self.paths[role] = path
            renew.save(
                path,
                dict(
                    account="sample",
                    name=self.plan.room,
                    own="fake-user",
                    thread="mock@chatroom",
                    token="previous-" + role,
                    target=sha256(b"fake-user\nmock@chatroom").hexdigest(),
                    expiry=self.now + renew.LEAD,
                ),
                renew.UID,
            )
        self.before = self.snapshot()

    def read_file(self, path, uid):
        expected = 10001 if path == renew.OWNER else (0 if path.name.startswith(".") else 24362)
        self.assertEqual(uid, expected)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
        return path.read_bytes()

    def snapshot(self):
        return {role: json.loads(p.read_bytes()) for role, p in self.paths.items()}

    def test_renew_on_boundary_and_only_once(self):
        self.assertEqual(renew.run(self.plan, health=True), dict(sender="due", monitor="due"))
        self.assertEqual(self.hub.rows, [])
        self.assertEqual(renew.run(self.plan), dict(sender="renewed", monitor="renewed"))
        for role, row in zip(("monitor", "sender"), self.hub.rows, strict=True):
            self.assertEqual(row["accounts"], ["sample"])
            self.assertEqual(row["scopes"], ["read"] if role == "monitor" else ["read", "send"])
            self.assertEqual(row["expiresAt"], self.now + 30 * 86400)
            self.assertEqual(
                self.snapshot()[role],
                dict(self.before[role], expiry=row["expiresAt"], token="sample-" + row["id"]),
            )
        self.assertEqual(renew.run(self.plan), dict(sender="current", monitor="current"))
        self.assertEqual(len(self.hub.rows), 2)

    def test_expired_and_reconnected(self):
        self.now += renew.LEAD + 1
        self.hub.account["connection"] = "offline"
        self.assertEqual(renew.run(self.plan)["sender"], "account_unverified")
        self.assertEqual(self.before, self.snapshot())
        self.assertFalse(self.hub.rows)
        self.hub.account["connection"] = "online"
        self.assertEqual(renew.run(self.plan)["sender"], "renewed")

    def test_pending_reused_on_verification_timeout(self):
        self.hub.denied = True
        self.assertEqual(renew.run(self.plan)["sender"], "hub_unavailable")
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(len(self.hub.rows), 2)
        self.now += 3600
        self.hub.denied = False
        self.assertEqual(renew.run(self.plan)["sender"], "renewed")
        self.assertEqual(len(self.hub.rows), 2)
        self.assertFalse(list(self.root.glob("*/.renew-pending")))

    def test_response_loss_is_not_permission_to_create_immediately(self):
        self.hub.lost = True
        self.assertEqual(renew.run(self.plan)["monitor"], "hub_unavailable")
        self.hub.lost = False
        self.now += 3600
        self.assertEqual(renew.run(self.plan)["sender"], "unknown_grant_cooldown")
        self.assertEqual(self.before, self.snapshot())
        self.assertEqual(len(self.hub.rows), 2)
        self.now += 86400
        self.assertEqual(renew.run(self.plan)["sender"], "renewed")

    def test_invalid_server_metadata_blocks_replacement(self):
        self.hub.denied = True
        renew.run(self.plan)
        self.hub.denied = False
        for prop, invalid in (
            ("scopes", ["admin"]),
            ("expiresAt", 17),
            ("accounts", ["*"]),
            ("revoked", True),
            ("name", "other"),
        ):
            original = deepcopy(self.hub.rows)
            self.hub.rows[1][prop] = invalid
            self.assertEqual(renew.run(self.plan)["sender"], "grant_mismatch")
            self.assertEqual(self.snapshot()["sender"], self.before["sender"])
            self.hub.rows = original
        self.assertEqual(renew.run(self.plan)["sender"], "renewed")
        self.assertEqual(len(self.hub.rows), 2)

    def test_atomic_failure_preserves_previous_and_other_role(self):
        replace = os.replace

        def fail(src, dst):
            if dst == self.paths["sender"]:
                raise OSError("sensitive detail")
            return replace(src, dst)

        with patch.object(renew.os, "replace", side_effect=fail):
            self.assertEqual(renew.run(self.plan), dict(monitor="renewed", sender="filesystem"))
        self.assertEqual(self.snapshot()["sender"], self.before["sender"])
        self.assertFalse(list(self.root.glob("*/.rotate-*")))
        self.assertEqual(renew.run(self.plan), dict(monitor="current", sender="renewed"))
        self.assertEqual(len(self.hub.rows), 2)

    def test_mismatch_or_finite_plan_never_issues(self):
        self.plan.continuous = False
        with self.assertRaises(renew.RenewalError):
            renew.run(self.plan)
        self.plan.continuous = True
        self.hub.account["ownUsername"] = "someone-else"
        self.assertEqual(renew.run(self.plan)["monitor"], "account_unverified")
        renew.save(self.paths["sender"], dict(self.before["sender"], target="other"), renew.UID)
        with self.assertRaises(renew.RenewalError):
            renew.run(self.plan)
        self.assertEqual(self.hub.rows, [])

    def test_no_secrets_in_output(self):
        output = StringIO()
        with redirect_stdout(output), patch.object(renew, "request", side_effect=OSError("secret")):
            self.assertEqual(renew.tick(self.plan), 1)
        report = json.loads(output.getvalue())
        self.assertFalse(report["ok"])
        self.assertEqual(set(report), {"sender", "monitor", "ok", "time"})
        for s in ("owner-example", "secret", "mock", "sample", "previous", "fake-user"):
            self.assertNotIn(s, output.getvalue())


if __name__ == "__main__":
    unittest.main()
