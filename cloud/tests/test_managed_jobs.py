"""Exercise versioned scheduling, room routing and monitoring without live services."""

import fcntl
import json
import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import managed as m
import observer as o
import run_trial as t
from delivery import Journal, digest
from example import synthetic


class ManagedJobs(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch.dict(os.environ, EVCS_MANAGED_PLAN="1"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime(2026, 12, 16, 5, 0, tzinfo=t.BEIJING)
        self.day = self.now.date() - timedelta(days=1)
        plan = replace(t.PLAN, source="platform", scheduled=True, manual=True, last_day=None)
        for module in (m, t, o):
            self.enterContext(patch.object(module, "PLAN", plan))
        self.enterContext(patch.object(t, "END", None))
        self.enterContext(patch.object(t, "HOME", self.root))
        self.enterContext(patch.object(t, "clock", side_effect=lambda: self.now))
        self.enterContext(patch("delivery.time.time", side_effect=lambda: self.now.timestamp()))
        self.enterContext(patch.object(m, "PATH", self.root / "cloud-plan.json"))
        self.cfg = dict(
            name=plan.room, account=plan.account, own="bot", thread="original@chatroom",
            target=digest("bot\noriginal@chatroom"), token="fake-test-token",
            expiry=int(self.now.timestamp()) + 30 * 86400,
        )
        self.enterContext(patch.object(t, "binding_config", return_value=self.cfg))
        self.initial = m.initialize(self.cfg)
        self.scheduled = self.enterContext(closing(Journal(self.root / "outbox.sqlite")))
        self.manual = self.enterContext(closing(Journal(self.root / "manual-web.sqlite")))
        self.scheduled.db.execute("CREATE TABLE ticks(t INTEGER,state TEXT)")
        self.other = "other@chatroom"
        self.names = {self.cfg["thread"]: plan.room, self.other: "其他演练群"}
        self.enterContext(patch.object(m, "resolve", side_effect=lambda cfg, name: next(
            thread for thread, label in self.names.items() if label == name
        )))
        self.fail_post = set()
        self.queue_post = set()
        self.lookups = []
        self.unreachable = set()
        self.sent = []
        self.enterContext(patch.object(t.TrialHub, "_request", side_effect=self.request))
        self.enterContext(patch.object(t, "read_snapshot", side_effect=self.preview))
        self.reader = o.Reader(self.cfg)
        self.reader.get = self.request
        self.status = self.root / "status.json"
        self.history = self.root / "history.json"
        self.watcher = o.Observer(self.root, self.status, self.history, lambda: self.reader)
        t.publish_expiry(self.cfg["expiry"])

    def request(self, path, **kwargs):
        if path == "":
            return dict(
                id=self.cfg["account"], ownUsername="bot", authenticated=True,
                connection="online", incomingTransport="native_push", profileRecoveryPending=False,
            )
        if path.startswith("/groups/"):
            room = path.split("/")[-1].replace("%40", "@")
            if room in self.unreachable:
                raise TimeoutError("no response")
            name = self.names[room]
            return dict(id=room, roomId=room, name=name, displayName=name, isInGroup=True)
        if path.startswith("/sends/by-idempotency-key?"):
            key = parse_qs(urlsplit(path).query)["key"][0]
            self.lookups.append(key)
            room = next(room for room in self.names if key.endswith(m.fingerprint(self.cfg, room)))
            return dict(
                id="receipt-" + room.split("@")[0], destination=room,
                accountId=self.cfg["account"], state="accepted",
            )
        self.assertEqual(path, "/sends")
        with m.PATH.with_suffix(".lock").open("a+b") as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = json.loads(kwargs["data"])
        self.sent.append(data["threadId"])
        state = "failed" if data["threadId"] in self.fail_post else "accepted"
        return dict(
            id="receipt-" + data["threadId"].split("@")[0], destination=data["threadId"],
            accountId=self.cfg["account"], state="queued" if data["threadId"] in self.queue_post else state,
        )

    def preview(self, day, *, preview):
        self.assertTrue(preview)
        sample = synthetic(day, int(self.now.timestamp() * 1000))
        return sample | dict(changed=True, revision=0, updatedMs=None)

    def change(self, **edits):
        if "groupName" in edits:
            edits.setdefault("groupNames", [edits["groupName"]])
        with m.lock():
            return m.save(self.cfg, m.load(self.cfg).public() | edits, self.now)

    def sample(self):
        with self.scheduled.db as db:
            db.execute("INSERT INTO ticks VALUES(?, 'waiting')", (int(self.now.timestamp()),))
        return self.watcher.publish(int(self.now.timestamp() * 1000))

    def record(self, journal, day, target, suffix=""):
        now = int(self.now.timestamp())
        key = t.key_for(day, target) + suffix
        with journal.db as db:
            db.execute(
                "INSERT INTO deliveries VALUES(?,?,'accepted',?,?,'sample-receipt')",
                (key, "a" * 64, now, now),
            )

    def test_early_preview_delivery_rechecks_target_and_holds_lock(self):
        updated = self.change(time="05:21", windowMinutes=9, groupName=self.names[self.other])
        self.now = self.now.replace(minute=21)
        self.assertEqual(t.slot(self.now.astimezone(timezone.utc), updated), self.day)
        self.assertIsNone(t.slot(self.now + timedelta(minutes=9), updated))
        self.names[self.other] = "已改名"
        with self.assertRaises(t.AgentWechatError):
            t.cycle(self.scheduled, True, self.cfg["target"])
        self.assertFalse(self.sent)
        self.names[self.other] = updated.group_name
        binding, state = t.cycle(self.scheduled, False, self.cfg["target"])
        self.assertEqual((binding, state), (self.cfg["target"], "accepted"))
        self.assertEqual(t.cycle(self.scheduled, False, binding)[1], "accepted")
        self.assertEqual(self.sent, [self.other])
        self.assertEqual(self.sample()["jobs"][0]["groupName"], updated.group_name)

    def test_observer_upgrades_seven_records_without_relabeling_or_duplicates(self):
        previous = [
            dict(date=d, kind="manual", state="accepted", createdMs=1, updatedMs=2,
                 receiptVerified=False, legacy=True)
            for d in ("2026-12-12", "2026-12-13")
        ]
        self.history.write_text(json.dumps(previous), encoding="utf-8")
        original = self.cfg["target"]
        self.record(self.scheduled, self.day, original)
        for i in (1, 2):
            d = self.day - timedelta(days=i)
            self.record(self.manual, d, original)
            self.record(self.manual, d, original, ":repeat:2")
        with patch.dict(os.environ, EVCS_MANAGED_PLAN="0"):
            before = self.sample()
            self.assertEqual(len(before["jobs"]), 7)
            self.assertTrue(all("roomKey" not in j for j in before["jobs"]))
        updated = self.change(time="09:15", groupName=self.names[self.other])
        after = self.sample()
        self.assertEqual(after["plan"], updated.public())
        self.assertEqual(after["nextMs"], updated.next_ms(self.now))
        self.assertEqual(after["targetHash"], original)
        self.assertEqual(after["group"], "verified")
        self.assertEqual(after["jobs"][-2:], previous)
        self.assertFalse(after["alerts"])
        self.assertEqual(len(after["jobs"]), 7)
        for j in after["jobs"][:-2]:
            self.assertEqual((j["groupName"], j["roomKey"]), (self.cfg["name"], original[:16]))
        self.record(self.manual, self.day - timedelta(days=1), updated.target)
        self.record(self.manual, self.day - timedelta(days=1), updated.target, ":repeat:2")
        self.assertEqual(len(self.sample()["jobs"]), 9)
        self.assertFalse(self.sample()["alerts"])
        self.assertNotIn("@chatroom", self.status.read_text())
        self.assertNotIn(updated.target, self.status.read_text())
        self.assertNotIn(self.cfg["token"], self.status.read_text())
        self.now = self.now.replace(hour=9, minute=16)
        t.cycle(self.scheduled, True, original)
        self.assertFalse(self.sent)

    def test_pause_expiry_and_settings_revisions_keep_historical_windows(self):
        updated = self.change(time="08:15", windowMinutes=15, until="2026-12-16")
        self.now = self.now.replace(hour=8, minute=29)
        self.assertFalse(self.sample()["jobs"])
        self.assertFalse(t.summary(self.scheduled.db)["unconfirmed"])
        self.now += timedelta(minutes=1)
        miss = self.sample()["jobs"][0]
        self.assertEqual(miss["state"], "missed")
        self.assertEqual(miss["createdMs"], int(updated.start(self.day).timestamp() * 1000))
        self.assertEqual(miss["updatedMs"], int(self.now.timestamp() * 1000))
        self.now += timedelta(days=1)
        self.assertEqual(self.sample()["jobs"], [miss])
        self.assertIsNone(self.sample()["nextMs"])
        self.change(enabled=False, groupName=self.names[self.other])
        self.now += timedelta(days=1)
        self.assertFalse(self.sample()["scheduled"])
        self.assertEqual(self.sample()["jobs"], [miss])
        self.assertEqual(t.summary(self.scheduled.db)["unconfirmed"], [str(self.day)])
        self.assertFalse(self.sent)

    def test_moved_time_never_reuses_another_rooms_existing_delivery(self):
        self.record(self.scheduled, self.day, self.cfg["target"])
        self.change(time="09:10", groupName=self.names[self.other])
        self.now = self.now.replace(hour=9, minute=10)
        self.assertEqual(t.cycle(self.scheduled, True, None)[1], "room_verified")
        self.assertFalse(self.sent)
        self.now += timedelta(minutes=31)
        rows = self.sample()["jobs"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["groupName"], self.cfg["name"])
        self.assertFalse(t.summary(self.scheduled.db)["unconfirmed"])

    def test_old_plan_instance_cannot_submit_after_configuration_changes(self):
        self.now = self.now.replace(hour=7)
        cached = t.TrialHub(self.cfg)
        updated = self.change(time="08:30", groupName=self.names[self.other])
        with self.assertRaises(ValueError):
            t.transmit(self.day, cached, self.scheduled)
        self.assertFalse(self.sent)
        self.assertFalse(self.sample()["jobs"])
        self.assertEqual(self.sample()["nextMs"], updated.next_ms(self.now))
        self.now = self.now.replace(hour=8, minute=5)
        self.assertFalse(self.sample()["jobs"])

    def test_manual_receipt_blocks_rescheduling_and_false_missed_warning(self):
        self.record(self.manual, self.day, self.cfg["target"])
        self.change(time="08:00")
        self.now = self.now.replace(hour=8)
        self.assertEqual(t.cycle(self.scheduled, True, None)[1], "manual_exists")
        self.assertFalse(self.sent)
        self.now += timedelta(minutes=30)
        self.assertEqual([j["kind"] for j in self.sample()["jobs"]], ["manual"])
        self.assertFalse(t.summary(self.scheduled.db)["unconfirmed"])

    def test_damaged_plan_never_restores_static_sends_or_reports_group_as_verified(self):
        self.sample()
        self.now = self.now.replace(hour=7)
        m.PATH.write_text("{}", encoding="utf-8")
        with self.assertRaises(m.PlanError):
            t.cycle(self.scheduled, True, None)
        self.assertFalse(self.sent)
        sample = self.sample()
        self.assertEqual(sample["group"], "unknown")
        self.assertIsNone(sample["tokenExpiryMs"])

    def test_reject_room_alias_spoofing_in_previous_status(self):
        self.record(self.scheduled, self.day, self.cfg["target"])
        self.change(groupName=self.names[self.other])
        sample = self.sample()
        sample["jobs"][0]["groupName"] = self.names[self.other]
        self.status.write_text(json.dumps(sample), encoding="utf-8")
        checked = self.sample()
        self.assertEqual(checked["jobs"][0]["groupName"], self.cfg["name"])
        self.assertTrue(any(alert["code"] == "error" for alert in checked["alerts"]))

    def test_watcher_interrupts_wait_on_plan_change(self):
        with patch.object(o.time, "monotonic", return_value=40), patch.object(o.time, "sleep") as nap:
            with patch.object(o, "plan_stamp", side_effect=[100, 101]):
                o.wait_for_change(40, 100)
            nap.assert_called_once_with(1)

    def test_twenty_rooms_one_snapshot_and_independent_confirmations(self):
        self.names.update({f"room-{n}@chatroom": f"演练群{n}" for n in range(3, 21)})
        current = self.change(groupNames=list(self.names.values()))
        self.now = self.now.replace(hour=7)
        self.assertEqual(t.cycle(self.scheduled, True, None)[1], "accepted")
        self.assertEqual(t.cycle(self.scheduled, False, self.cfg["target"])[1], "accepted")
        self.assertCountEqual(self.sent, self.names.keys())
        t.read_snapshot.assert_called_once_with(self.day, preview=True)
        records = self.scheduled.db.execute("SELECT business_key, receipt FROM deliveries").fetchall()
        self.assertEqual({k for k, _ in records}, {t.key_for(self.day, p) for p in current.active_rooms()})
        self.assertEqual(len({ref for _, ref in records}), 20)
        status = self.sample()
        self.assertEqual(status["rooms"], [dict(groupName=n, verified=True) for n in self.names.values()])
        self.assertEqual(len(status["jobs"]), 20)
        self.assertFalse(status["alerts"])

    def test_first_group_unavailable_does_not_skip_other_rooms_or_resend(self):
        self.change(groupNames=list(self.names.values()))
        self.now = self.now.replace(hour=7)
        self.unreachable.add(self.cfg["thread"])
        t.cycle(self.scheduled, True, None)
        v = self.sample()
        self.assertEqual(self.sent, [self.other])
        self.assertEqual(v["group"], "verified")
        self.assertEqual([x["verified"] for x in v["rooms"]], [False, True])
        self.assertEqual(t.verify_rooms(t.client())["rooms"], v["rooms"])
        self.assertTrue(any(a["code"] == "group" for a in v["alerts"]))
        self.unreachable.add(self.other)
        self.assertEqual(self.sample()["group"], "mismatch")
        self.unreachable.clear()
        self.now += timedelta(minutes=1)
        self.assertEqual(t.cycle(self.scheduled, False, None)[1], "accepted")
        self.assertEqual(self.sent, [self.other, self.cfg["thread"]])
        self.assertTrue(all(a["recoveredMs"] for a in self.sample()["alerts"]))

    def test_queued_group_reconciles_its_own_receipt_without_reposting(self):
        updated = self.change(groupNames=list(self.names.values()))
        self.now = self.now.replace(hour=7)
        self.queue_post.add(self.other)
        with patch.object(t.time, "sleep"):
            self.assertEqual(t.cycle(self.scheduled, True, None)[1], "accepted")
        self.assertEqual(self.lookups, [t.key_for(self.day, updated.for_room(1).target)])
        self.assertEqual(t.cycle(self.scheduled, False, None)[1], "accepted")
        self.assertCountEqual(self.sent, self.names.keys())
        self.assertEqual([j["state"] for j in self.sample()["jobs"]], ["accepted", "accepted"])

    def test_failed_submission_is_never_replayed_and_other_receipt_cannot_cover_it(self):
        self.change(groupNames=list(self.names.values()))
        self.now = self.now.replace(hour=7)
        self.fail_post.add(self.other)
        for _ in range(2):
            self.assertEqual(t.cycle(self.scheduled, True, None)[1], "failed")
        self.assertCountEqual(self.sent, self.names.keys())
        self.now += timedelta(minutes=30)
        v = self.sample()
        self.assertEqual({j["groupName"]: j["state"] for j in v["jobs"]}, {
            self.cfg["name"]: "accepted", self.names[self.other]: "failed",
        })
        self.assertTrue(any(a["code"] == "failed" for a in v["alerts"]))
        self.assertEqual(t.summary(self.scheduled.db)["unconfirmed"], [str(self.day)])

    def test_prior_manual_send_suppresses_only_its_own_group(self):
        self.change(groupNames=list(self.names.values()))
        self.record(self.manual, self.day, self.cfg["target"])
        self.now = self.now.replace(hour=7)
        self.assertEqual(t.cycle(self.scheduled, True, None)[1], "accepted")
        self.assertEqual(self.sent, [self.other])
        self.now += timedelta(minutes=30)
        self.assertFalse(self.sample()["alerts"])
        self.assertFalse(t.summary(self.scheduled.db)["unconfirmed"])

    def test_missed_per_room_and_prior_membership_survive_later_switch(self):
        self.change(groupNames=list(self.names.values()))
        self.now = self.now.replace(hour=7, minute=30)
        self.record(self.scheduled, self.day, self.cfg["target"])
        v = self.sample()
        self.assertEqual({j["groupName"]: j["state"] for j in v["jobs"]}, {
            self.cfg["name"]: "accepted", self.names[self.other]: "missed",
        })
        self.assertTrue(any(a["code"] == "missed" for a in v["alerts"]))
        self.now += timedelta(days=1)
        self.change(groupName=self.cfg["name"], enabled=False)
        self.assertEqual(self.sample()["jobs"], v["jobs"])
        self.assertEqual(t.summary(self.scheduled.db)["unconfirmed"], [str(self.day)])

    def test_hundred_row_display_limit_does_not_create_false_missing_rooms(self):
        self.names.update({f"room-{n}@chatroom": f"演练群{n}" for n in range(3, 21)})
        current = self.change(groupNames=list(self.names.values()))
        self.now = self.now.replace(hour=7, minute=30)
        for i in range(7):
            if i:
                self.now += timedelta(days=1)
            for target in current.active_rooms():
                self.record(self.scheduled, self.day + timedelta(days=i), target)
        sample = self.sample()
        self.assertEqual(len(sample["jobs"]), 100)
        self.assertFalse(sample["alerts"])
        self.assertFalse(t.summary(self.scheduled.db)["unconfirmed"])
