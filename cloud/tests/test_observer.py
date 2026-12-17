"""Synthetic observations only. No network connection, service account, or production data."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import observer as o


def active(sample):
    return {(a["code"], a["date"]) for a in sample["alerts"] if a["recoveredMs"] is None}


def prepare(path, scheduler=False):
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TABLE deliveries(business_key TEXT PRIMARY KEY, status TEXT,
                       created INTEGER, updated INTEGER, receipt TEXT, content_hash TEXT)""")
        if scheduler:
            db.execute("CREATE TABLE ticks(t INTEGER, state TEXT)")


class TestObserver(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket", side_effect=AssertionError("network forbidden")))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.main, self.manual, self.status = (
            root / "outbox.sqlite",
            root / "manual-web.sqlite",
            root / "status.json",
        )
        prepare(self.main, scheduler=True)
        self.plan = SimpleNamespace(
            account="sample-agent",
            room="sample-room",
            scheduled=True,
            manual=True,
            days=(date(2032, 2, 29), date(2032, 3, 1)),
            end=datetime(2032, 3, 2, 7, 30, tzinfo=o.BEIJING),
        )
        self.plan.expiry = int(self.plan.end.timestamp()) + 3600
        self.enterContext(patch.object(o, "PLAN", self.plan))
        own, thread = "fixture-self", "fixture-room@chatroom"
        self.c = dict(
            name=self.plan.room,
            account=self.plan.account,
            own=own,
            thread=thread,
            target=sha256((own + "\n" + thread).encode()).hexdigest(),
            token="fixture-read-only",
            expiry=self.plan.expiry,
        )
        self.reader = o.Reader(self.c)
        self.profile = dict(
            id=self.c["account"],
            ownUsername=own,
            authenticated=True,
            connection="online",
            incomingTransport="native_push",
            profileRecoveryPending=False,
        )
        self.group = dict(
            id=thread,
            roomId=thread,
            name=self.c["name"],
            displayName=self.c["name"],
            isInGroup=True,
        )
        self.reader.get = lambda suffix: self.profile if not suffix else self.group
        self.watch = o.Observer(self.reader, root, self.status)
        self.day = self.plan.days[0].isoformat()
        self.now = int(datetime(2032, 3, 1, 7, tzinfo=o.BEIJING).timestamp() * 1000)
        self.tick()

    def tick(self, state="waiting"):
        with closing(sqlite3.connect(self.main)) as db, db:
            db.execute("INSERT INTO ticks VALUES(?,?)", (self.now // 1000, state))

    def insert(
        self, state, receipt="fixture-receipt", content="a" * 64, target=None, path=None, day=None
    ):
        with closing(sqlite3.connect(path or self.main)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO deliveries VALUES(?,?,?,?,?,?)",
                (
                    "evcs:daily:" + (day or self.day) + ":" + (target or self.c["target"]),
                    state,
                    self.now // 1000,
                    self.now // 1000,
                    receipt,
                    content,
                ),
            )

    def sample(self):
        return self.watch.publish(self.now)

    def test_projection_is_read_only_and_omits_private_fields(self):
        self.insert("accepted")
        prepare(self.manual)
        self.insert("accepted", path=self.manual, day="2032-02-24")
        original = self.manual.read_bytes(), self.main.read_bytes()
        v = self.sample()
        self.assertEqual((v["schema"], v["wechat"], v["group"]), (1, "online", "verified"))
        self.assertFalse(v["alerts"])
        self.assertEqual(v["targetHash"], self.c["target"])
        self.assertEqual({j["kind"] for j in v["jobs"]}, {"manual", "scheduled"})
        self.assertTrue(
            all(j["state"] == "accepted" and not j["receiptVerified"] for j in v["jobs"])
        )
        self.assertEqual(json.loads(self.status.read_bytes()), v)
        self.assertEqual((self.manual.read_bytes(), self.main.read_bytes()), original)
        for secret in [self.c[k] for k in ("own", "thread", "account", "name", "token")] + [
            "fixture-receipt",
            "a" * 64,
        ]:
            self.assertNotIn(secret, self.status.read_text("utf-8"))
        if os.name == "posix":
            self.assertEqual(self.status.stat().st_mode & 0o777, 0o640)

    def test_no_manual_file_required(self):
        self.assertFalse(self.sample()["alerts"])
        self.assertFalse(self.manual.exists())

    def test_history_from_prior_plan_does_not_authorize_other_rooms(self):
        self.insert("accepted", day="2032-02-25")
        head = self.sample()
        self.assertEqual(
            [(j["date"], j["state"]) for j in head["jobs"]], [("2032-02-25", "accepted")]
        )
        head["targetHash"] = "0" * 64
        self.status.write_text(json.dumps(head), encoding="utf-8")
        self.main.unlink()
        fresh = self.sample()
        self.assertFalse(fresh["jobs"])
        self.assertIn(("error", None), active(fresh))

    @unittest.skipUnless(os.name == "posix", "POSIX secret file permissions")
    def test_secret_requires_private_mode_and_regular_file(self):
        path = self.main.parent / "reader.json"
        path.write_text(json.dumps(self.c), encoding="utf-8")
        with patch.object(o, "READER", path):
            path.chmod(0o400)
            self.assertEqual(o.credentials(), self.c)
            path.chmod(0o440)
            with self.assertRaises(ValueError):
                o.credentials()
            path.chmod(0o400)
            link = self.main.parent / "link"
            link.symlink_to(path)
            with patch.object(o, "READER", link), self.assertRaises(ValueError):
                o.credentials()

    def test_binding_must_match_plan_and_target(self):
        for invalid in (
            {"name": "different"},
            {"account": "other"},
            {"expiry": self.plan.expiry + 1},
            {"target": "0" * 64},
            {"token": "invalid\nline"},
            {"thread": "someone"},
            {"own": "other"},
            {"private": "extra"},
        ):
            with self.subTest(field=next(iter(invalid))), self.assertRaises(ValueError):
                o.Reader(self.c | invalid)
        self.insert("accepted", target="0" * 64)
        v = self.sample()
        self.assertIn(("ledger", None), active(v))
        self.assertFalse(v["jobs"])

    def test_invalid_or_missing_receipt_never_counts_as_accepted(self):
        for ref, content in (
            (None, "a" * 64),
            ("bad.thing", "b" * 64),
            ("abc", "invalid"),
            ("", "c" * 64),
        ):
            with self.subTest(receipt=ref):
                self.insert("accepted", ref, content)
                v = self.sample()
                self.assertEqual(v["jobs"][0]["state"], "uncertain")
                self.assertIn(("uncertain", self.day), active(v))

    def test_pending_ages_to_uncertain_and_recovery(self):
        self.insert("unconfirmed", None)
        self.assertEqual(self.sample()["jobs"][0]["state"], "pending")
        self.now += 151000
        self.tick()
        self.assertIn(("uncertain", self.day), active(self.sample()))
        self.insert("cancelled")
        self.assertIn(("failed", self.day), active(self.sample()))
        self.insert("accepted")
        self.assertFalse(active(self.sample()))

    def test_window_after_leap_day_and_heartbeat_grace(self):
        self.assertEqual(self.watch.windows[self.day], self.now)
        self.now += 1799000
        self.tick()
        self.assertFalse(self.sample()["jobs"])
        self.now += 1000
        self.tick()
        v = self.sample()
        self.assertIn(("missed", self.day), active(v))
        self.assertEqual(v["jobs"][0]["updatedMs"], self.now)
        self.now = int(datetime(2032, 3, 2, 7, 39, tzinfo=o.BEIJING).timestamp() * 1000)
        self.assertIn(("worker", None), active(self.sample()))
        self.now += 60000
        v = self.sample()
        self.assertNotIn(("worker", None), active(v))
        self.assertEqual({j["date"] for j in v["jobs"]}, set(self.watch.windows))

    def test_disabled_schedule_never_invents_missed_jobs(self):
        self.plan.scheduled = False
        self.now += 1800000
        self.tick()
        v = self.sample()
        self.assertFalse(v["jobs"])
        self.assertFalse(active(v))

    def test_unknown_does_not_close_unverified_incidents(self):
        self.group["name"] = "changed"
        first = self.sample()
        self.now += 30000
        self.profile["authenticated"] = False
        self.assertEqual(active(self.sample()), {("group", None), ("wechat", None)})
        self.now += 30000
        with patch.object(self.reader, "online", side_effect=TimeoutError):
            v = self.sample()
        self.assertEqual(active(v), {("group", None), ("wechat", None), ("probe", None)})
        self.assertEqual(
            first["alerts"][0]["startedMs"],
            next(x["startedMs"] for x in v["alerts"] if x["code"] == "group"),
        )
        self.profile["authenticated"] = True
        self.group["name"] = self.c["name"]
        self.assertFalse(active(self.sample()))

    def test_expired_reader_never_probes(self):
        self.now = self.plan.expiry * 1000
        with patch.object(self.reader, "get", side_effect=AssertionError("expired")):
            v = self.sample()
        self.assertEqual((v["wechat"], v["group"]), ("unknown", "unknown"))
        self.assertIn(("probe", None), active(v))

    def test_ledger_outage_keeps_prior_records_without_creating_files(self):
        self.insert("accepted")
        prev = self.sample()
        self.main.unlink()
        self.now += 30000
        v = self.sample()
        self.assertFalse(self.main.exists())
        self.assertEqual(v["jobs"], prev["jobs"])
        self.assertEqual(v["lastTickMs"], prev["lastTickMs"])
        self.assertIn(("ledger", None), active(v))

    def test_freshness_source_alerts_and_recovery(self):
        for state, code in (
            ("platform_not_ready", "platform"),
            ("data_not_ready", "data"),
            ("error", "error"),
        ):
            self.tick(state)
            self.assertEqual(active(self.sample()), {(code, self.day)})
        self.now += 160000
        v = self.sample()
        self.assertIn(("worker", None), active(v))
        self.assertTrue(any(a["code"] == "collector" and a["recoveredMs"] for a in v["alerts"]))
        self.tick()
        self.assertFalse(active(self.sample()))

    def test_wrong_identity_fails_closed(self):
        self.profile["ownUsername"] = "wrong"
        v = self.sample()
        self.assertEqual((v["wechat"], v["group"]), ("unknown", "unknown"))
        self.assertEqual(active(v), {("probe", None)})

    def test_fixed_read_only_endpoints(self):
        with patch.object(o, "HTTPConnection") as factory:
            http = factory.return_value
            res = http.getresponse.return_value.__enter__.return_value
            res.status = 200
            res.headers.get_content_type.return_value = "application/json"
            res.length = 0
            res.read.side_effect = [json.dumps(x).encode() for x in (self.profile, self.group)]
            self.watch.reader = o.Reader(self.c)
            self.assertFalse(self.sample()["alerts"])
            self.assertEqual(factory.call_count, 2)
            factory.assert_called_with("127.0.0.1", 6174, timeout=4)
            self.assertEqual(
                [call.args for call in http.request.call_args_list],
                [
                    ("GET", "/v1/accounts/sample-agent"),
                    ("GET", "/v1/accounts/sample-agent/groups/fixture-room%40chatroom"),
                ],
            )

    def test_never_export_prior_unexpected_fields(self):
        self.insert("accepted")
        v = self.sample()
        v["jobs"][0]["private"] = "redact-me"
        self.status.write_text(json.dumps(v), encoding="utf-8")
        fresh = self.sample()
        self.assertIn(("error", None), active(fresh))
        self.assertNotIn("redact-me", json.dumps(fresh))


if __name__ == "__main__":
    unittest.main()
