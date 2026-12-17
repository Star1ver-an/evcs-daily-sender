"""Synthetic observations only. No network connection, service account, or production data."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import observer as o
from settings import parse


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
        self.history = root / "history.json"
        self.sender_expiry = root / "sender-expiry"
        self.plan = parse(
            dict(
                account="sample-agent",
                room="sample-room",
                scheduled=True,
                manual=True,
                source="files",
                stations=[dict(id="sample", name="fixture", omit_if_empty=False)],
                first_day=date(2032, 2, 29),
                last_day=date(2032, 3, 1),
            )
        )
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
        self.watch = o.Observer(root, self.status, self.history, lambda: self.reader)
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

    def repeat(self, attempt, state="accepted", **kwargs):
        target = self.c["target"] + f":repeat:{attempt}"
        self.insert(state, path=self.manual, target=target, **kwargs)

    def continuous(self, **kwargs):
        self.plan = replace(self.plan, last_day=None, **kwargs)
        self.enterContext(patch.object(o, "PLAN", self.plan))
        self.c["expiry"] = self.now // 1000 + 30 * 86400
        self.sender_expiry.write_text(str(self.c["expiry"]), encoding="ascii")
        self.watch = o.Observer(self.main.parent, self.status, self.history, lambda: self.reader)

    def migrate(self):
        jobs = [
            dict(
                date=d,
                kind="manual",
                state="accepted",
                createdMs=self.now - 10000,
                updatedMs=self.now - 5000,
                receiptVerified=False,
                legacy=True,
            )
            for d in ("2032-02-23", "2032-02-24")
        ]
        self.history.write_text(json.dumps(jobs), encoding="ascii")
        return jobs

    def test_continuous_starts_on_first_day_and_keeps_heartbeat(self):
        self.continuous(manual=False)
        self.now += 1799000
        self.tick()
        sample = self.sample()
        self.assertTrue(sample["continuous"] and sample["scheduled"])
        self.assertFalse(sample["manual"])
        self.assertFalse(sample["jobs"])
        self.assertFalse(active(sample))
        self.now += 1000
        self.assertEqual(active(self.sample()), {("missed", self.day)})
        self.now += 2 * 86400000
        self.assertIn(("worker", None), active(self.sample()))
        self.tick()
        self.assertNotIn(("worker", None), active(self.sample()))

    def test_continuous_skips_dates_before_activation(self):
        self.continuous(first_day=date(2032, 3, 1))
        self.now += 1800000
        self.tick()
        self.assertFalse(self.sample()["jobs"])
        self.now += 86400000
        self.tick()
        self.assertEqual(active(self.sample()), {("missed", "2032-03-01")})

    def test_rolling_limit_removes_old_misses_and_retains_migrated_jobs(self):
        self.continuous(first_day=date(2030, 1, 1))
        self.migrate()
        self.now += 1800000
        self.tick()
        for _ in range(3):
            v = self.sample()
            missed = {j["date"] for j in v["jobs"] if j["state"] == "missed"}
            today = datetime.fromtimestamp(self.now / 1000, o.BEIJING).date()
            self.assertEqual(missed, {str(today - timedelta(days=d)) for d in range(1, 91)})
            self.assertEqual(len(v["jobs"]), 92)
            self.assertEqual({d for code, d in active(v) if code == "missed"}, missed)
            self.now += 86400000
            self.tick()

    def test_long_fixed_plan_uses_same_rolling_limit_without_continuous_fields(self):
        first_day = date(2030, 1, 1)
        self.enterContext(patch.object(o, "PLAN", replace(self.plan, first_day=first_day)))
        self.now += 1800000
        self.tick()
        v = self.sample()
        self.assertEqual(len(v["jobs"]), 90)
        self.assertNotIn(str(first_day), self.watch.windows)
        self.assertNotIn("continuous", v)
        self.assertNotIn("tokenExpiryMs", v)
        self.assertNotIn(("renewal", None), active(v))

    def test_both_expiries_rotate_in_place_without_restart(self):
        self.continuous()
        self.watch = o.Observer(self.main.parent, self.status, self.history)
        first = self.c | {"expiry": (self.now + o.RENEWAL_MS) // 1000}
        second = self.c | {"token": "fixture-next"}
        with patch.object(o, "credentials", side_effect=[first, second, second]) as load, patch.object(
            o.Reader, "get", side_effect=[self.profile, self.group] * 3
        ):
            v = self.sample()
            self.assertEqual(v["tokenExpiryMs"], self.now + o.RENEWAL_MS)
            self.assertEqual(active(v), {("renewal", None)})
            self.now += 30000
            sender = self.now // 1000 + 60
            self.sender_expiry.write_text(str(sender), encoding="ascii")
            v2 = self.sample()
            self.assertEqual(v2["tokenExpiryMs"], sender * 1000)
            self.assertEqual(v2["alerts"], v["alerts"])
            self.sender_expiry.write_text(str(second["expiry"]), encoding="ascii")
            self.now += 30000
            v3 = self.sample()
            self.assertFalse(active(v3))
            self.assertEqual(v3["alerts"][0]["recoveredMs"], self.now)
            self.assertEqual(load.call_count, 3)
            self.assertNotIn("fixture-next", self.status.read_text("utf-8"))

    def test_missing_corrupt_or_expired_sender_expiry_is_not_a_wechat_outage(self):
        self.continuous()
        self.sender_expiry.unlink()
        for value in (None, "abc", "9" * 10, "1234567890\n", "0000000000"):
            if value is not None:
                self.sender_expiry.write_bytes(value.encode("ascii"))
            sample = self.sample()
            self.assertIsNone(sample["tokenExpiryMs"])
            self.assertEqual(sample["wechat"], "online")
            self.assertEqual(active(sample), {("renewal", None)})
        self.sender_expiry.write_text(str(self.now // 1000), encoding="ascii")
        v = self.sample()
        self.assertEqual(v["tokenExpiryMs"], self.now)
        self.assertEqual(v["wechat"], "online")
        self.assertEqual(active(v), {("renewal", None)})

    def test_expired_reader_is_unknown_and_does_not_touch_hub(self):
        self.continuous()
        self.c["expiry"] = self.now // 1000
        with patch.object(self.reader, "get", side_effect=AssertionError("expired")):
            v = self.sample()
        self.assertEqual(v["tokenExpiryMs"], self.now)
        self.assertEqual((v["wechat"], v["group"]), ("unknown", "unknown"))
        self.assertEqual(active(v), {("probe", None), ("renewal", None)})

    def test_rotating_credentials_cannot_switch_target_or_extend_authority(self):
        self.continuous()
        previous = self.sample()
        other = self.c | {"thread": "other-fixture@chatroom"}
        other["target"] = sha256((other["own"] + "\n" + other["thread"]).encode()).hexdigest()
        for invalid in (other, self.c | {"expiry": self.now // 1000 + 32 * 86400}):
            self.reader = o.Reader(invalid)
            with patch.object(self.reader, "get", side_effect=AssertionError("untrusted")):
                v = self.sample()
            self.assertEqual(v["targetHash"], previous["targetHash"])
            self.assertIsNone(v["tokenExpiryMs"])
            self.assertEqual(v["wechat"], "unknown")
            self.assertEqual(active(v), {("probe", None), ("renewal", None)})

    def test_partial_probe_response_is_not_a_logout(self):
        self.continuous()
        self.profile.pop("connection")
        v = self.sample()
        self.assertEqual(v["wechat"], "unknown")
        self.assertEqual(active(v), {("probe", None)})

    def test_renewal_remains_visible_when_history_is_full(self):
        self.continuous()
        self.sender_expiry.unlink()
        prior = self.sample()
        issues = {("failed", str(date(2032, 1, 1) - timedelta(days=i))) for i in range(100)}
        issues.add(("renewal", None))
        alerts = o.incidents(prior, issues, self.now + 30000)
        self.assertEqual(len(alerts), 100)
        self.assertIn(prior["alerts"][0], alerts)

    def test_unreadable_reader_survives_a_restart_without_reusing_credentials(self):
        self.continuous()
        self.insert("accepted")
        previous = self.sample()
        with patch.object(o, "credentials", side_effect=FileNotFoundError):
            self.watch = o.Observer(self.main.parent, self.status, self.history)
            v = self.sample()
        self.assertEqual(v["jobs"], previous["jobs"])
        self.assertEqual(v["wechat"], "unknown")
        self.assertIsNone(v["tokenExpiryMs"])
        self.assertEqual(active(v), {("probe", None), ("renewal", None)})
        self.watch.reader_factory = lambda: self.reader
        self.assertFalse(active(self.sample()))

    def test_migration_keeps_history_and_active_alerts_on_same_day(self):
        old = self.migrate()
        self.insert("accepted")
        prepare(self.manual)
        for j in old:
            self.insert("failed", path=self.manual, day=j["date"])
        previous = self.sample()
        self.assertEqual(len(previous["jobs"]), 5)
        self.assertEqual(active(previous), {("failed", j["date"]) for j in old})
        self.continuous()
        self.now += 30000
        v = self.sample()
        self.assertEqual(v["jobs"], previous["jobs"])
        self.assertEqual(v["alerts"], previous["alerts"])
        self.assertEqual([j for j in v["jobs"] if j.get("legacy")], old)
        self.history.unlink()
        v = self.sample()
        self.assertIn(("ledger", None), active(v))
        self.assertEqual(v["jobs"], previous["jobs"])

    def test_legacy_requires_two_pinned_manual_receipts_and_no_extra_fields(self):
        self.continuous()
        a, b = self.migrate()
        for invalid in (
            [a], [a, a], [a, b | {"kind": "scheduled"}], [a, b | {"state": "failed"}],
            [a, b | {"legacy": False}], [a, b | {"text": "redact-me"}], [a, b | {"attempt": 2}],
        ):
            self.history.write_text(json.dumps(invalid), encoding="ascii")
            sample = self.sample()
            self.assertIn(("ledger", None), active(sample))
            self.assertFalse(sample["jobs"])
            self.assertNotIn("redact-me", self.status.read_text("utf-8"))
        self.migrate()
        sample = self.sample()
        self.assertFalse(active(sample))
        self.assertEqual(sample["jobs"], [a, b])

    def test_repeat_same_day_preserves_first_send_and_migrated_history_after_restart(self):
        self.continuous()
        old = self.migrate()
        d = old[0]["date"]
        prepare(self.manual)
        self.insert("accepted", path=self.manual, day=d)
        original = self.sample()["jobs"][0]
        self.assertNotIn("attempt", original)
        for n in range(2, 12):
            self.repeat(n, day=d, receipt=f"private-receipt-{n}")
        v = self.sample()
        self.assertEqual(v["schema"], 1)
        self.assertFalse(active(v))
        expected = [original | {"attempt": n} for n in range(11, 1, -1)]
        self.assertEqual(v["jobs"], expected + [original, *old])
        self.assertNotIn("private-receipt", self.status.read_text("utf-8"))
        self.watch = o.Observer(self.main.parent, self.status, self.history, lambda: self.reader)
        self.assertEqual(self.sample()["jobs"], v["jobs"])
        self.manual.unlink()
        offline = self.sample()
        self.assertEqual(active(offline), {("ledger", None)})
        self.assertEqual(offline["jobs"], v["jobs"])

    def test_repeat_after_scheduler_has_independent_receipt_and_alerts(self):
        self.continuous()
        self.insert("accepted")
        scheduled = self.sample()["jobs"][0]
        self.assertNotIn("attempt", scheduled)
        prepare(self.manual)
        self.now += o.WINDOW_MS
        self.tick()
        self.repeat(2, "queued")
        self.assertEqual(self.sample()["jobs"][0]["state"], "pending")
        self.repeat(2, receipt=None)
        v = self.sample()
        self.assertEqual(active(v), {("uncertain", self.day)})
        self.assertEqual(v["jobs"][0]["state"], "uncertain")
        self.repeat(2)
        self.assertFalse(active(self.sample()))
        self.repeat(3, "failed")
        failed = self.sample()
        self.assertEqual(active(failed), {("failed", self.day)})
        self.assertEqual(failed["jobs"][2], scheduled)
        self.assertEqual(
            [(j["attempt"], j["state"]) for j in failed["jobs"][:2]],
            [(3, "failed"), (2, "accepted")],
        )

    def test_rolling_history_retains_current_schedule_and_highest_numeric_attempts(self):
        self.continuous(first_day=date(2030, 1, 1))
        self.migrate()
        self.insert("accepted")
        prepare(self.manual)
        self.now += o.WINDOW_MS
        self.tick()
        for n in range(2, 112):
            self.repeat(n)
        v = self.sample()
        self.assertEqual(len(v["jobs"]), 100)
        self.assertEqual(sum(j["kind"] == "scheduled" for j in v["jobs"]), 90)
        self.assertEqual(sum(bool(j.get("legacy")) for j in v["jobs"]), 2)
        attempts = [j["attempt"] for j in v["jobs"] if "attempt" in j]
        self.assertEqual(attempts, list(range(111, 103, -1)))
        self.assertNotIn(("missed", self.day), active(v))
        self.assertEqual(self.sample(), v)
        # A separate day's failed repeat is still in the ledger but not the display.
        other = "2029-12-31"
        self.now += 1000
        self.insert("accepted", path=self.manual, day=other)
        self.repeat(2, "failed", day=other)
        self.now += 1000
        for n in range(112, 120):
            self.repeat(n)
        sample = self.sample()
        self.assertNotIn(other, {j["date"] for j in sample["jobs"]})
        self.assertIn(("failed", other), active(sample))

    def test_repeat_suffix_requires_manual_ledger_exact_group_and_canonical_number(self):
        self.continuous()
        prepare(self.manual)
        self.repeat(999_999_999)
        self.assertEqual(self.sample()["jobs"][0]["attempt"], 999_999_999)
        t = self.c["target"]
        for suffix in ("0", "1", "02", "+2", "2.0", "２", "2:extra", "1000000000", ""):
            with self.subTest(suffix=suffix):
                with closing(sqlite3.connect(self.manual)) as db, db:
                    db.execute("DELETE FROM deliveries")
                self.repeat(suffix)
                with self.assertRaises(ValueError):
                    o.read_ledger(self.manual, "manual", t, self.now)
        self.insert("accepted", target=t + ":repeat:2")
        with self.assertRaises(ValueError):
            o.read_ledger(self.main, "scheduled", t, self.now)
        with closing(sqlite3.connect(self.manual)) as db, db:
            db.execute("DELETE FROM deliveries")
        self.insert("accepted", path=self.manual, target="0" * 64 + ":repeat:2")
        with self.assertRaises(ValueError):
            o.read_ledger(self.manual, "manual", t, self.now)

    def test_previous_sample_rejects_invalid_or_duplicate_attempts(self):
        self.continuous()
        prepare(self.manual)
        self.insert("accepted", path=self.manual)
        self.repeat(2)
        v = self.sample()
        repeated = v["jobs"][0]
        invalid = [{"attempt": value} for value in (1, True, None, 2.0, "2", 1_000_000_000)]
        for changes in [*invalid, {"kind": "scheduled"}, {"legacy": True}, {}]:
            with self.subTest(changes=changes):
                bad = v | {"jobs": [repeated, repeated | changes]}
                self.status.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ValueError):
                    o.load_previous(self.status, self.c["target"], self.now)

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
        self.sample()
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
        self.enterContext(patch.object(o, "PLAN", replace(self.plan, scheduled=False)))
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
            self.reader = o.Reader(self.c)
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
