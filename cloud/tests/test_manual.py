"""Synthetic production-shaped data, temporary journals and fake transport. No network or WeChat."""

import json
import os
import socket
import struct
import tempfile
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import manual as m


def sample(day, stamp):
    rows = [
        dict(
            stationId=i,
            name=n,
            coverage="complete",
            pendingCount=0,
            orderCount=1,
            amountMismatch=False,
            energyWh="1000",
            totalFen="100",
            electricityFen="80",
            serviceFen="20",
        )
        for i, n in (("A01", "东区"), ("B02", "西区"), ("C03", "南区"))
    ]
    manual = [
        dict(stationId=s["stationId"], generationKwh="", saleYuan="", chargingNote="", solarNote="")
        for s in rows
    ]
    block = "场站\n1.充电量：1度\n2.充电次数：1次\n3.收入：1.00元\n4.电费：0.80元\n5.服务费：0.20元"
    text = f"{day.month}月{day.day}日运营日报\n" + "\n\n".join(s["name"] + block for s in rows)
    return dict(
        date=day.isoformat(),
        ready=True,
        changed=True,
        revision=0,
        updatedMs=None,
        asOfMs=stamp,
        stations=rows,
        manual=manual,
        text=text,
    )


class TestManual(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"EVCS_MANAGED_PLAN": "0"}))
        self.enterContext(patch.object(m, "PLAN", replace(m.PLAN, manual=True, scheduled=True)))
        self.enterContext(patch("socket.socket", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch.object(socket, "SO_PEERCRED", 17, create=True))
        self.now = datetime(2026, 12, 15, 17, 0, tzinfo=m.BEIJING)
        self.enterContext(patch.object(m, "clock", side_effect=lambda: self.now))
        self.enterContext(patch("delivery.time.time", side_effect=lambda: self.now.timestamp()))
        self.source = self.enterContext(
            patch.object(
                m,
                "read_snapshot",
                side_effect=lambda day, *, preview: self.report if preview else None,
            )
        )
        self.cfg = dict(
            account="daily-lab",
            name=m.ROOM,
            token="test",
            thread="test@chatroom",
            own="bot",
            expiry=1797556500,
            target=m.digest("bot\ntest@chatroom"),
        )
        self.hub = m.ManualHub(self.cfg)
        self.account = dict(
            id="daily-lab",
            authenticated=True,
            connection="online",
            ownUsername="bot",
            incomingTransport="native_push",
            profileRecoveryPending=False,
        )
        self.group = dict(
            name=m.ROOM,
            displayName=m.ROOM,
            id="test@chatroom",
            roomId="test@chatroom",
            isInGroup=True,
        )
        self.hub._request = self.request
        self.posts, self.lookups = [], []
        self.reply, self.receipt = "accepted", "accepted"
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.auto, self.web = self.root / "outbox.sqlite", self.root / "manual-web.sqlite"
        m.Journal(self.auto).close()
        self.restart()
        self.prepare(date(2026, 12, 13))

    def restart(self):
        self.journal = self.enterContext(closing(m.Journal(self.web)))
        self.bridge = m.Bridge(self.hub, self.journal, self.auto)

    def prepare(self, day):
        self.day = day
        self.key = m.key_for(day, self.cfg["target"])
        self.stamp = int(self.now.timestamp() * 1000)
        self.report = sample(day, self.stamp)
        self.payload = dict(
            date=day.isoformat(), hash=m.digest(self.report["text"]), expires=self.stamp + 300000
        )

    def request(self, path, **kw):
        if path == "":
            return self.account
        if path == "/groups/test%40chatroom":
            return self.group
        if path == "/sends":
            self.posts.append((kw["key"], json.loads(kw["data"])))
            state = self.reply
        elif path.startswith("/sends/by-idempotency-key?"):
            self.lookups.append(path)
            state = self.receipt
        else:
            raise AssertionError("unexpected endpoint")
        if state == "lost":
            raise m.AgentWechatError("simulated timeout")
        if state is None:
            return None
        return dict(state=state, accountId="daily-lab", destination="test@chatroom", id="abc")

    def line(self, **changes):
        return (json.dumps(self.payload | changes) + "\n").encode()

    def request_frame(self, line=None, uid=1000, *, extra=b""):
        wire = self.line() if line is None else line
        conn = Mock()
        conn.getsockopt.return_value = struct.pack("iII", 25, uid, 1000)
        conn.recv.side_effect = [wire[:7], wire[7:], extra, b""]
        m.handle(conn, self.bridge)
        conn.sendall.assert_called_once()
        return conn.sendall.call_args.args[0]

    def call(self, line=None, uid=1000, *, extra=b""):
        answer = self.request_frame(line, uid, extra=extra)
        self.assertRegex(
            answer,
            rb'^\{"state":"(accepted|pending|failed|uncertain|changed|reserved|blocked)"\}\n\Z',
        )
        return json.loads(answer)["state"]

    def inspect(self):
        frame = (json.dumps(dict(action="inspect", date=self.day.isoformat())) + "\n").encode()
        return json.loads(self.request_frame(frame))

    def continuous(self):
        self.enterContext(patch.object(m, "PLAN", replace(m.PLAN, last_day=None)))

    def control(self):
        plan = replace(m.PLAN, last_day=None, source="platform")
        self.enterContext(patch.dict(os.environ, {"EVCS_MANAGED_PLAN": "1"}))
        self.enterContext(patch.object(m, "PLAN", plan))
        self.enterContext(patch.object(m.managed, "PLAN", plan))
        self.enterContext(patch.object(m, "HOME", self.root))
        self.enterContext(patch.object(m.managed, "PATH", self.root / "cloud-plan.json"))
        self.enterContext(patch.object(m.time, "sleep"))
        self.now = datetime(2026, 12, 17, 9, 5, tzinfo=m.BEIJING)
        self.prepare(date(2026, 12, 16))
        base = dict(revision=1, groupName=m.ROOM, thread=self.cfg["thread"], time="07:00",
                    windowMinutes=30, until=None, enabled=True, skip=False)
        base["from"] = "2026-12-16"
        self.plan = m.managed.Schedule(self.cfg, [base])
        self.check = dict(action="testCloud", revision=1, requestId="5400e67a-2ed1-4d15-8a94-8a00f48499a0")
        self.in_lock = False

        @contextmanager
        def lock():
            self.assertFalse(self.in_lock)
            self.in_lock = True
            try:
                yield
            finally:
                self.in_lock = False

        def load(cfg):
            self.assertTrue(self.in_lock)
            self.assertEqual(cfg, self.cfg)
            return self.plan

        def persist(saved):
            self.assertTrue(self.in_lock)
            self.plan = saved

        def request(hub, path, **kw):
            self.assertTrue(self.in_lock)
            if path == "/groups/new%40chatroom":
                return dict(self.group, id="new@chatroom", roomId="new@chatroom",
                            name=hub.group_name, displayName=hub.group_name)
            data = self.request(path, **kw)
            if data and path.startswith("/sends"):
                data["destination"] = hub._thread
            return data

        self.enterContext(patch.object(m.managed, "lock", lock))
        self.enterContext(patch.object(m.managed, "load", load))
        self.enterContext(patch.object(m.managed, "persist", persist))
        self.resolve = self.enterContext(patch.object(m.managed, "resolve", return_value="new@chatroom"))
        self.enterContext(patch.object(m.AgentWechat, "_request", autospec=True, side_effect=request))
        self.bridge.refresh(self.cfg)

    def frame(self, body, **kw):
        return json.loads(self.request_frame((json.dumps(body) + "\n").encode(), **kw))

    def test_managed_mode_is_opt_in_and_requires_version_bound_frames(self):
        self.continuous()
        self.assertEqual(self.frame({"action": "saveCloud", "plan": {}})["state"], "blocked")
        self.assertEqual(self.call(self.line(planRevision=1)), "blocked")
        self.control()
        lookup = dict(action="inspect", date=str(self.day))
        for body in (self.payload, lookup):
            self.assertEqual(self.frame(body)["state"], "blocked")
            for value in (True, 1.0, "1", None, -1, 0, 2):
                self.assertEqual(self.frame(dict(body, planRevision=value))["state"], "blocked")
        self.assertEqual(self.frame(dict(lookup, planRevision=1)), {"state": "new", "attempt": 0})
        self.assertFalse(self.posts)
        self.assertFalse((self.root / "cloud-tests.sqlite").exists())
        self.source.assert_not_called()

    def test_managed_save_and_current_group_repeats(self):
        self.control()
        self.insert(self.auto, self.key)
        destination = "新群" + "🚗" * 60
        change = dict(self.plan.public(), groupName=destination, groupNames=[destination], enabled=False, time="10:15")
        frame = dict(action="saveCloud", plan=change)
        saved = self.frame(frame)
        self.assertEqual(saved, {"state": "saved", "plan": dict(change, revision=2), "nextMs": None})
        self.assertEqual(self.frame(frame), {"state": "blocked", "code": "stale"})
        self.assertEqual(self.frame(self.check), {"state": "blocked", "code": "stale"})
        self.assertEqual(self.frame(dict(self.payload, planRevision=1))["code"], "stale")
        self.assertFalse(self.posts)
        self.assertEqual(self.frame(dict(action="inspect", date=str(self.day), planRevision=2)),
                         {"state": "new", "attempt": 0})
        self.assertEqual(self.frame(dict(self.check, revision=2)), {"state": "accepted"})
        self.assertEqual(self.call(self.line(planRevision=2)), "accepted")
        self.assertEqual(self.call(self.line(planRevision=2, attempt=2)), "accepted")
        self.assertEqual(self.call(self.line(planRevision=2, attempt=2)), "accepted")
        self.assertEqual([body["threadId"] for _, body in self.posts], ["new@chatroom"] * 3)
        self.assertEqual(self.posts[1][0], m.key_for(self.day, self.plan.target))
        self.assertEqual(self.posts[2][0], self.posts[1][0] + ":repeat:2")
        self.assertEqual(self.cfg["thread"], "test@chatroom")
        self.assertIsNone(self.journal.read(self.key))

    def test_managed_cutoff_and_disabled_schedule(self):
        self.control()
        change = dict(self.plan.public(), time="10:15", windowMinutes=15)
        saved = self.frame(dict(action="saveCloud", plan=change))
        self.assertEqual(saved["nextMs"], int(self.now.replace(hour=10, minute=15).timestamp() * 1000))
        self.assertEqual(self.call(self.line(planRevision=2)), "reserved")
        self.assertEqual(self.frame(dict(action="inspect", date=str(self.day), planRevision=2))["state"], "reserved")
        self.assertFalse(self.posts)
        self.now = self.now.replace(hour=10, minute=30)
        self.prepare(self.day)
        self.assertEqual(self.call(self.line(planRevision=2)), "accepted")

    def test_managed_self_check_is_separate_deduplicated_and_rate_limited(self):
        self.control()
        before = self.web.read_bytes(), self.auto.read_bytes()
        self.reply = "queued"
        self.assertEqual(self.frame(self.check), {"state": "accepted"})
        self.assertEqual(self.posts[0][1], {"threadId": self.cfg["thread"], "text":
                         "【微信日报自检】这是一条测试消息，用于确认群消息发送正常。"})
        self.restart()
        self.bridge.refresh(self.cfg)
        self.assertEqual(self.frame(self.check), {"state": "accepted"})
        second = dict(self.check, requestId="53948f2c-41c2-4885-87fe-6298c486f54d")
        self.assertEqual(self.frame(second), {"state": "blocked", "code": "cooldown"})
        self.assertEqual(len(self.posts), 1)
        self.now += timedelta(seconds=m.CHECK_COOLDOWN + 1)
        self.assertEqual(self.frame(second), {"state": "accepted"})
        self.assertEqual(len(self.posts), 2)
        self.assertTrue((self.root / "cloud-tests.sqlite").is_file())
        self.assertEqual((self.web.read_bytes(), self.auto.read_bytes()), before)
        self.source.assert_not_called()

    def test_managed_self_check_reconciles_lost_receipts_only(self):
        self.control()
        self.reply, self.receipt = "lost", None
        self.assertEqual(self.frame(self.check), {"state": "uncertain"})
        self.receipt = "queued"
        self.assertEqual(self.frame(self.check), {"state": "pending"})
        self.receipt = "failed"
        self.assertEqual(self.frame(self.check), {"state": "failed"})
        self.assertEqual(self.frame(self.check), {"state": "failed"})
        self.assertEqual(len(self.posts), 1)
        self.source.assert_not_called()

    def test_managed_control_frames_are_closed_and_never_take_text_or_target(self):
        self.control()
        save = dict(action="saveCloud", plan=self.plan.public())
        for body in (self.check, save):
            self.assertEqual(self.frame(body, uid=0)["state"], "blocked")
            for field in ("text", "account", "thread", "target", "planRevision", "date"):
                self.assertEqual(self.frame(body | {field: "tampered"})["state"], "blocked")
        for value in (True, None, 1, "invalid", self.check["requestId"].upper(),
                      self.check["requestId"].replace("-4d15-", "-1d15-")):
            self.assertEqual(self.frame(dict(self.check, requestId=value))["state"], "blocked")
        self.assertEqual(self.frame(dict(self.check, revision=True))["state"], "blocked")
        self.assertEqual(self.frame(dict(save, plan=dict(save["plan"], until="bad")))["code"], "invalid")
        self.resolve.side_effect = m.managed.PlanError("ambiguous")
        ambiguous = dict(save["plan"], groupName="同名群", groupNames=["同名群"])
        self.assertEqual(self.frame(dict(save, plan=ambiguous))["code"], "ambiguous")
        with patch.dict(self.group, {"name": "changed"}):
            self.assertEqual(self.frame(self.check), {"state": "blocked", "code": "offline"})
        with patch.dict(self.account, {"connection": "offline"}):
            self.assertEqual(self.frame(self.check), {"state": "blocked", "code": "offline"})
        self.assertFalse(self.posts)
        self.source.assert_not_called()

    def test_managed_multiple_rooms_isolate_reports_and_self_checks(self):
        self.control()
        self.insert(self.auto, self.key)
        targets = [m.ROOM, "模拟备选群"]
        change = dict(self.plan.public(), groupNames=targets, enabled=False)
        self.assertEqual(self.frame(dict(action="saveCloud", plan=change))["state"], "saved")
        legacy = {k: v for k, v in self.plan.public().items() if k != "groupNames"}
        self.assertEqual(self.frame(dict(action="saveCloud", plan=legacy)), {"state": "blocked", "code": "stale"})
        lookup = dict(action="inspect", date=str(self.day), planRevision=2)
        check = dict(self.check, revision=2)
        body = dict(self.payload, planRevision=2)
        for candidate in (check, lookup, body):
            for invalid in (None, False, True, 0.0, 1.0, -1, "1", 2, 19, 20, 1_000_000):
                self.assertEqual(self.frame(dict(candidate, groupIndex=invalid))["state"], "blocked")
        self.assertEqual(self.frame(lookup), {"state": "accepted", "attempt": 1})
        self.assertEqual(self.frame(dict(lookup, groupIndex=1)), {"state": "new", "attempt": 0})
        self.assertFalse(self.posts)
        # A duplicate request never multiplies within one room. The same UUID in
        # another room must not claim that first room's receipt or cooldown.
        for index in (1, 1, 0, 0):
            self.assertEqual(self.frame(dict(check, groupIndex=index)), {"state": "accepted"})
        self.assertEqual(self.frame(check), {"state": "accepted"})
        self.assertEqual([d["threadId"] for _, d in self.posts], ["new@chatroom", "test@chatroom"])
        self.assertEqual(len({k for k, _ in self.posts}), 2)
        self.reply = self.receipt = "queued"
        self.assertEqual(self.frame(dict(body, groupIndex=1)), {"state": "pending"})
        self.assertEqual(self.frame(dict(lookup, groupIndex=1)), {"state": "pending", "attempt": 1})
        self.receipt = self.reply = "accepted"
        self.assertEqual(self.frame(dict(body, attempt=2)), {"state": "accepted"})
        self.bridge.refresh(self.cfg)
        self.bridge.poll()
        self.assertEqual(self.frame(dict(lookup, groupIndex=1)), {"state": "accepted", "attempt": 1})
        self.assertEqual(self.frame(lookup), {"state": "accepted", "attempt": 2})
        self.assertEqual(self.frame(dict(body, groupIndex=1, attempt=2)), {"state": "accepted"})
        self.assertEqual([d["threadId"] for _, d in self.posts[2:]],
                         ["new@chatroom", "test@chatroom", "new@chatroom"])
        unchanged = dict(change, revision=2, groupNames=[m.ROOM])
        self.assertEqual(self.frame(dict(action="saveCloud", plan=unchanged))["state"], "saved")
        self.assertEqual(self.frame(dict(check, groupIndex=1))["code"], "stale")
        self.assertEqual(self.frame(dict(body, planRevision=3, groupIndex=1))["state"], "blocked")
        self.assertEqual(len(self.posts), 5)

    def test_managed_save_frame_supports_twenty_full_unicode_names(self):
        self.control()
        names = [f"{i:02}" + "🚗" * 62 for i in range(20)]
        change = dict(self.plan.public(), groupName=names[0], groupNames=names)
        frame = dict(action="saveCloud", plan=change)
        with patch.object(m.managed, "save", return_value=self.plan) as save:
            for ascii_only in (False, True):
                raw = (json.dumps(frame, ensure_ascii=ascii_only) + "\n").encode()
                self.assertGreater(len(raw), 2048)
                self.assertLess(len(raw), m.MAX_FRAME)
                self.assertEqual(json.loads(self.request_frame(raw))["state"], "saved")
                save.assert_called_with(self.cfg, change, self.now)
                save.reset_mock()
            self.assertEqual(self.call(b" " * m.MAX_FRAME + raw), "blocked")
            save.assert_not_called()

    def insert(self, path, key, status="accepted", *, content=None, receipt="original"):
        with closing(m.Journal(path)) as ledger, ledger.db:
            ledger.db.execute(
                "INSERT INTO deliveries VALUES(?,?,?,1,1,?)",
                (key, content or self.payload["hash"], status, receipt),
            )

    def test_valid_and_persistent(self):
        self.assertEqual(self.call(), "accepted")
        self.assertIsNone(self.hub.permit)
        self.journal.close()
        self.restart()
        self.assertEqual(self.call(), "accepted")
        self.source.assert_called_once_with(self.day, preview=True)
        self.assertEqual(
            self.posts, [(self.key, {"threadId": "test@chatroom", "text": self.report["text"]})]
        )
        self.assertEqual(self.posts[0][1]["text"].splitlines()[0], "12月13日运营日报")
        self.assertNotIn("待更新", self.posts[0][1]["text"])
        self.assertFalse(self.lookups)
        self.assertEqual(self.call(self.line(hash="3" * 64)), "changed")
        self.assertEqual(len(self.posts), 1)

    def test_only_continuous_and_explicit_sequential_attempts(self):
        self.assertEqual(self.call(), "accepted")
        self.assertEqual(self.inspect(), {"state": "blocked", "attempt": 0})
        self.assertEqual(self.call(self.line(attempt=2)), "blocked")
        self.continuous()
        self.assertEqual(self.inspect(), {"state": "accepted", "attempt": 1})
        for invalid in (None, 0, 1, -1, True, False, 2.0, "2", 3, 1_000_000_000):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.call(self.line(attempt=invalid)), "blocked")
        self.assertEqual(self.call(self.line(action="inspect")), "blocked")
        self.assertEqual(self.call(self.line(attempt=2, text="other")), "blocked")
        self.assertEqual(self.call(self.line(attempt=2, expires=self.stamp)), "blocked")
        self.assertEqual(self.call(self.line(attempt=2, hash="a" * 64)), "changed")
        self.assertEqual(self.call(self.line(attempt=2), uid=0), "blocked")
        self.assertEqual(self.call(), "accepted")
        self.assertEqual(len(self.posts), 1)

    def test_each_explicit_repeat_is_once_even_after_restart(self):
        self.continuous()
        self.assertEqual(self.inspect(), {"state": "new", "attempt": 0})
        self.assertEqual(self.call(self.line(attempt=2)), "blocked")
        self.source.assert_not_called()
        self.assertEqual(self.call(), "accepted")
        expected = [self.key]
        for n in range(2, 12):
            frame = self.line(attempt=n)
            expected.append(self.key + ":repeat:" + str(n))
            self.assertEqual(self.call(frame), "accepted")
            self.journal.close()
            self.restart()
            self.assertEqual(self.call(frame), "accepted")
            self.assertEqual(self.call(), "accepted")
            self.assertEqual(self.inspect(), {"state": "accepted", "attempt": n})
            self.assertIsNone(self.hub.permit)
        self.assertEqual(self.call(self.line(attempt=2)), "accepted")
        self.assertEqual([key for key, _ in self.posts], expected)
        self.assertEqual(self.source.call_count, len(expected))

    def test_scheduled_original_kept_and_updated_body_revalidated(self):
        self.continuous()
        self.now = datetime(2026, 12, 16, 7, 29, 59, tzinfo=m.BEIJING)
        self.prepare(date(2026, 12, 15))
        self.insert(self.auto, self.key)
        original = self.auto.read_bytes()
        self.assertEqual(self.inspect(), {"state": "reserved", "attempt": 1})
        self.assertEqual(self.call(self.line(attempt=2)), "reserved")
        self.now += timedelta(seconds=1)
        self.assertEqual(self.inspect(), {"state": "accepted", "attempt": 1})
        self.report["stations"][0]["orderCount"] = 2
        self.report["text"] = self.report["text"].replace("2.充电次数：1次", "2.充电次数：2次", 1)
        self.assertEqual(self.call(self.line(attempt=2)), "changed")
        self.payload["hash"] = m.digest(self.report["text"])
        self.assertEqual(self.call(), "changed")
        with patch.dict(self.group, {"isInGroup": False}):
            self.assertEqual(self.call(self.line(attempt=2)), "blocked")
        self.assertEqual(self.call(self.line(attempt=2)), "accepted")
        self.assertEqual(self.call(self.line(attempt=3)), "accepted")
        self.assertEqual(self.inspect(), {"state": "accepted", "attempt": 3})
        self.assertEqual([key for key, _ in self.posts], [self.key + ":repeat:2", self.key + ":repeat:3"])
        self.assertTrue(all(body["text"] == self.report["text"] for _, body in self.posts))
        self.assertIsNone(self.journal.read(self.key))
        self.assertEqual(self.auto.read_bytes(), original)

    def test_uncertain_repeat_only_checks_original_key_after_restart(self):
        self.continuous()
        self.assertEqual(self.call(), "accepted")
        self.reply = "lost"
        self.receipt = None
        self.assertEqual(self.call(self.line(attempt=2)), "uncertain")
        self.journal.close()
        self.restart()
        before = self.web.read_bytes()
        self.assertEqual(self.inspect(), {"state": "uncertain", "attempt": 2})
        self.assertEqual(self.web.read_bytes(), before)
        self.assertEqual(self.call(self.line(attempt=3)), "uncertain")
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(self.call(self.line(attempt=2)), "uncertain")
        self.receipt = "accepted"
        self.bridge.poll()
        self.assertEqual(self.inspect(), {"state": "accepted", "attempt": 2})
        self.assertEqual(len(self.posts), 2)
        path = "/sends/by-idempotency-key?key=" + (self.key + ":repeat:2").replace(":", "%3A")
        self.assertEqual(self.lookups, [path] * 3)

    def test_missing_conflicting_or_invalid_predecessor(self):
        self.continuous()
        for status, expected in (("queued", "pending"), ("failed", "failed"), ("needs_review", "uncertain")):
            self.insert(self.auto, self.key, status)
            self.assertEqual(self.inspect(), {"state": expected, "attempt": 1})
            self.assertEqual(self.call(self.line(attempt=2)), expected)
            self.prepare(self.day - timedelta(days=1))
        for suffix in ("", ":repeat:1", ":repeat:02", ":repeat:3", ":repeat:2:bad"):
            self.insert(self.auto, self.key)
            self.insert(self.web, self.key + suffix)
            self.assertEqual(self.inspect()["state"], "uncertain")
            self.assertEqual(self.call(self.line(attempt=2)), "uncertain")
            self.prepare(self.day - timedelta(days=1))
        self.insert(self.web, self.key + ":repeat:2")
        self.assertEqual(self.call(), "uncertain")
        self.assertEqual(self.call(self.line(attempt=3)), "uncertain")
        self.prepare(self.day - timedelta(days=1))
        self.insert(self.web, self.key, receipt=None)
        self.insert(self.web, self.key + ":repeat:2")
        self.assertEqual(self.call(self.line(attempt=3)), "uncertain")
        self.assertFalse(self.posts)
        self.source.assert_not_called()

    def test_racing_repeat_confirmations_submit_once(self):
        self.continuous()
        self.insert(self.auto, self.key)
        frame = self.line(attempt=2)
        second = m.ManualHub(self.cfg)
        second._request = self.request
        with closing(m.Journal(self.web)) as ledger:
            other = m.Bridge(second, ledger, self.auto)
            with patch.object(self.hub, "check_target", side_effect=lambda: other.confirm(frame)):
                self.assertEqual(self.call(frame), "accepted")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.inspect(), {"state": "accepted", "attempt": 2})

    def test_manual_rejects_an_approved_but_stale_placeholder_template(self):
        self.report["text"] += "\n光伏发电量待更新，售电收入待更新"
        self.payload["hash"] = m.digest(self.report["text"])
        self.assertEqual(self.call(), "blocked")
        self.assertFalse(self.posts)
        self.assertIsNone(self.journal.read(self.key))

    def test_duplicate_or_invalid_input(self):
        valid = self.line()
        for wire in (
            b"",
            b"\n",
            valid[:-1],
            valid + b"\n",
            valid.replace(b"\n", b"\r\n"),
            b"\xff\n",
            b"[]\n",
            b"null\n",
            b"{}\n",
            valid + valid,
            b" " * (512 - len(valid)) + valid,
            b'{"date":"2026-12-12",' + valid[1:],
            valid.replace(b'"hash"', b'"missing"'),
            self.line(text="arbitrary"),
            self.line(date="20261213"),
            self.line(date="2026-02-29"),
            self.line(date=1),
            self.line(hash="z" * 64),
            self.line(hash="0" * 65),
            self.line(hash=None),
            self.line(expires=True),
            self.line(expires=self.stamp + 1.0),
            self.line(expires=self.stamp),
            self.line(expires=self.stamp - 1),
            self.line(expires=self.stamp + 310001),
        ):
            with self.subTest(wire=wire):
                self.assertEqual(self.call(wire), "blocked")
        self.assertEqual(self.call(extra=valid), "blocked")
        self.assertEqual(self.call(uid=0), "blocked")
        self.assertEqual(self.call(uid=24362), "blocked")
        self.assertFalse(self.posts)
        self.source.assert_not_called()
        self.assertEqual(self.call(self.line(expires=self.stamp + 310000)), "accepted")

    def test_old_prefixed_preview_cannot_authorize_new_body(self):
        old = m.digest("【测试】" + self.report["text"])
        self.assertEqual(self.call(self.line(hash=old)), "changed")
        self.assertFalse(self.posts)
        self.assertIsNone(self.journal.read(self.key))

    def test_old_prefixed_receipts_never_resend(self):
        for path in (self.auto, self.web):
            with self.subTest(path=path.name), closing(m.Journal(path)) as ledger:
                old = m.digest("【测试】" + self.report["text"])
                with ledger.db:
                    ledger.db.execute(
                        "INSERT INTO deliveries VALUES(?,?,'accepted',1,1,'original')",
                        (self.key, old),
                    )
                self.assertEqual(self.call(), "changed")
                self.assertEqual(self.call(self.line(hash=old)), "accepted")
                self.assertEqual(ledger.read(self.key), ("accepted", old, "original"))
                self.prepare(self.day - timedelta(days=1))
        self.source.assert_not_called()
        self.assertFalse(self.posts)

    def test_permit_locks_date_and_full_body(self):
        def valid():
            return True

        body = self.report["text"]
        for text, approved in (
            ("【测试】" + body, "【测试】" + body),
            ("12月12日运营日报\n其他", "12月12日运营日报\n其他"),
            (body + "附加内容", body),
        ):
            self.hub.permit = self.day, m.digest(approved), valid, 1
            with self.assertRaises(m.AgentWechatError):
                self.hub.send_text(text, self.key, valid=valid)
        self.assertFalse(self.posts)

    def test_not_closed_or_beyond_trial(self):
        for value in (self.now.date(), self.now.date() + timedelta(days=1)):
            self.assertEqual(self.call(self.line(date=value.isoformat())), "blocked")
        for now in (m.START - timedelta(seconds=1), m.END, m.END + timedelta(minutes=1)):
            self.now = now
            self.prepare(self.day)
            self.assertEqual(self.call(), "blocked")
        self.source.assert_not_called()
        self.assertFalse(self.posts)

    def test_reserved_until_next_day_0730(self):
        for n in (15, 16, 17):
            self.now = datetime(2026, 12, n + 1, 7, 29, 59, tzinfo=m.BEIJING)
            self.prepare(date(2026, 12, n))
            self.assertEqual(self.call(), "reserved")
            self.now += timedelta(seconds=1)
            self.assertEqual(self.call(), "accepted" if n != 17 else "blocked")
        self.assertEqual(len(self.posts), 2)

    def test_schedule_existing_never_resubmitted(self):
        self.now = datetime(2026, 12, 16, 7, 31, tzinfo=m.BEIJING)
        self.prepare(date(2026, 12, 15))
        with closing(m.Journal(self.auto)) as j:
            for recorded, wanted in (
                ("queued", "pending"),
                ("unconfirmed", "uncertain"),
                ("failed", "failed"),
                ("accepted", "accepted"),
            ):
                with j.db:
                    j.db.execute(
                        "INSERT OR REPLACE INTO deliveries VALUES(?,?,?,1,1,'abc')",
                        (self.key, self.payload["hash"], recorded),
                    )
                self.assertEqual(self.call(), wanted)
        self.assertIsNone(self.journal.read(self.key))
        self.source.assert_not_called()
        self.assertFalse(self.posts)

    def test_missing_schedule_database(self):
        self.auto.unlink()
        self.assertEqual(self.call(), "blocked")
        self.assertFalse(self.auto.exists())
        self.assertFalse(self.posts)

    def test_racing_manual_claims_submit_only_once(self):
        # Interleave a second independent connection after the first read and before INSERT.
        second = m.ManualHub(self.cfg)
        second._request = self.request
        with closing(m.Journal(self.web)) as ledger:
            other = m.Bridge(second, ledger, self.auto)
            with patch.object(
                self.hub, "check_target", side_effect=lambda: other.confirm(self.line())
            ):
                self.assertEqual(self.call(), "accepted")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.journal.read(self.key)[0], "accepted")

    def test_scheduler_wins_during_manual_target_check(self):
        self.now = datetime(2026, 12, 16, 7, 30, tzinfo=m.BEIJING)
        self.prepare(date(2026, 12, 15))

        def late_commit():
            with closing(m.Journal(self.auto)) as writer, writer.db:
                writer.db.execute(
                    "INSERT INTO deliveries VALUES(?,?,'accepted',1,1,'abc')",
                    (self.key, self.payload["hash"]),
                )

        with patch.object(self.hub, "check_target", side_effect=late_commit):
            self.assertEqual(self.call(), "blocked")
        self.assertEqual(self.call(), "accepted")
        self.assertIsNone(self.journal.read(self.key))
        self.assertFalse(self.posts)

    def test_wrong_room_account_or_membership(self):
        for field, value in (
            ("name", "other"),
            ("roomId", "other@chatroom"),
            ("displayName", "wrong"),
            ("accountId", "wrong"),
            ("isInGroup", False),
        ):
            with patch.dict(self.group, {field: value}):
                self.assertEqual(self.call(), "blocked")
        for field, value in (
            ("ownUsername", "wrong"),
            ("authenticated", False),
            ("connection", "offline"),
        ):
            with patch.dict(self.account, {field: value}):
                self.assertEqual(self.call(), "blocked")
        self.assertFalse(self.posts)
        self.assertIsNone(self.journal.read(self.key))

    def test_locked_binding(self):
        for change in (
            dict(name="other"),
            dict(account="other"),
            dict(expiry=1797556501),
            dict(thread="other@chatroom"),
            dict(target="0" * 64),
        ):
            with self.assertRaises(ValueError):
                m.ManualHub(self.cfg | change)
        with self.assertRaises(m.AgentWechatError):
            self.hub.send_text("【测试】示例", self.key, valid=lambda: True)
        self.assertFalse(self.posts)

    def test_rechecks_body_and_clock(self):
        self.assertEqual(self.call(self.line(hash="a" * 64)), "changed")
        for change in (
            {"asOfMs": self.stamp - 90001},
            {"asOfMs": self.stamp + 90001},
            {"ready": False},
            {"date": "2026-12-12"},
            {"text": "tampered"},
        ):
            with patch.dict(self.report, change):
                self.assertEqual(self.call(), "blocked")
        self.report["stations"][0]["totalFen"] = "200"
        self.assertEqual(self.call(), "blocked")
        self.assertFalse(self.posts)
        self.assertIsNone(self.journal.read(self.key))

    def test_expired_during_target_validation(self):
        def delayed(path, **kw):
            if path == "":
                self.now += timedelta(seconds=1)
            return self.request(path, **kw)

        self.hub._request = delayed
        self.assertEqual(self.call(self.line(expires=self.stamp + 1000)), "blocked")
        self.assertFalse(self.posts)
        self.assertIsNone(self.hub.permit)

    def test_timeout_reconciles_original_only(self):
        self.reply = "lost"
        self.receipt = None
        self.assertEqual(self.call(), "uncertain")
        self.journal.close()
        self.restart()
        self.receipt = "lost"
        self.assertEqual(self.call(), "uncertain")
        self.receipt = "accepted"
        self.bridge.poll()
        self.assertEqual(self.call(), "accepted")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(
            self.lookups, ["/sends/by-idempotency-key?key=" + self.key.replace(":", "%3A")] * 3
        )

    def test_pending_and_final_failure_never_retried(self):
        self.reply = self.receipt = "queued"
        self.assertEqual(self.call(), "pending")
        self.receipt = "failed"
        self.bridge.poll()
        self.assertEqual(self.call(), "failed")
        self.assertEqual(self.call(), "failed")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.lookups), 2)

    def test_late_endpoint_and_external_bind_are_forbidden(self):
        for addr in (("127.0.0.1", 3011), ("127.0.0.1", 6174)):
            m.restrict("socket.connect", (None, addr))
        for addr in (("127.0.0.1", 3000), ("::1", 3011), ("192.0.2.1", 6174)):
            with self.assertRaises(PermissionError):
                m.restrict("socket.connect", (None, addr))
            with self.assertRaises(PermissionError):
                m.restrict("socket.bind", (Mock(family=socket.AF_INET), addr))


@unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux-only socket credentials")
class TestSocket(unittest.TestCase):
    def test_private_socket_and_half_close(self):
        # Only an isolated temporary AF_UNIX socket is opened. No production service is used.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o2750)
            with (
                patch.object(m, "SOCK", root / "fixture.sock"),
                patch.object(m, "UID", os.getuid()),
                patch.object(m, "PEER", os.getgid()),
                socket.socket(socket.AF_UNIX) as server,
            ):
                m.bind(server)
                self.assertEqual(m.SOCK.stat().st_mode & 0o777, 0o660)
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(2)
                    peer.connect(str(m.SOCK))
                    peer.sendall(b"{}\n")
                    peer.shutdown(socket.SHUT_WR)
                    conn, _ = server.accept()
                    with conn:
                        bridge = Mock()
                        bridge.confirm.return_value = "blocked"
                        m.handle(conn, bridge)
                        bridge.confirm.assert_called_once_with(b"{}\n")
                    self.assertEqual(peer.recv(512), b'{"state":"blocked"}\n')


if __name__ == "__main__":
    unittest.main()
