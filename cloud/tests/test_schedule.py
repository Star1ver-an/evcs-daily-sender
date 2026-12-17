import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import example as trial
import run_trial as t
from agent_wechat import AgentWechatError
from delivery import Journal, digest


class Tests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(t, "PLAN", replace(t.PLAN, scheduled=True)))
        self.now = datetime(2026, 12, 16, 7, 0, tzinfo=t.BEIJING)
        self.at = self.now
        self.day = t.PLAN.days[0]
        self.dep = patch.object(t, "clock", side_effect=lambda: self.at)
        self.dep.start()
        self.addCleanup(self.dep.stop)
        self.report = trial.synthetic(self.day, int(self.now.timestamp() * 1000))
        self.src = patch.object(t, "read_snapshot", side_effect=lambda d: self.report)
        self.src.start()
        self.addCleanup(self.src.stop)
        self.hub = t.TrialHub(
            dict(
                token="fake-scope",
                account="daily-lab",
                thread="fake@chatroom",
                own="trial-bot",
                target=digest("trial-bot\nfake@chatroom"),
                name=t.ROOM,
                expiry=1797556500,
            )
        )
        self.online = True
        self.group = t.ROOM
        self.sent = []
        self.reply = "accepted"
        self.hub._request = self.request
        self.db = Journal(":memory:")
        self.addCleanup(self.db.close)

    def request(self, path, **kw):
        if path == "":
            return dict(
                id="daily-lab",
                authenticated=self.online,
                connection="online",
                ownUsername="trial-bot",
                incomingTransport="native_push",
                profileRecoveryPending=False,
            )
        if path.startswith("/groups/"):
            return dict(
                name=self.group,
                displayName=t.ROOM,
                id="fake@chatroom",
                roomId="fake@chatroom",
                isInGroup=True,
            )
        if path == "/sends":
            self.sent.append(json.loads(kw["data"]))
            if self.reply == "lost":
                raise AgentWechatError()
        return dict(
            accountId="daily-lab", destination="fake@chatroom", state="accepted", id="fake-001"
        )

    def test_dates(self):
        for i in range(-1, 5):
            for s in (-1, 0, 1, 1799, 1800, 1801, 5400):
                at = self.now + timedelta(days=i, seconds=s)
                expected = self.day + timedelta(days=i) if i in range(3) and 0 <= s < 1800 else None
                self.assertEqual(t.slot(at), expected)
                self.assertEqual(t.slot(at.astimezone(timezone.utc)), expected)

    def test_cutoff_during_target_check(self):
        self.at = self.now + timedelta(minutes=29, seconds=59)
        self.report = trial.synthetic(self.day, int(self.at.timestamp() * 1000))

        def late(path, **kw):
            if path.startswith("/groups/"):
                self.at = self.now + timedelta(minutes=30)
            return self.request(path, **kw)

        self.hub._request = late
        with self.assertRaises(AgentWechatError):
            t.transmit(self.day, self.hub, self.db)
        self.assertFalse(self.sent)

    def test_missed_cutoff(self):
        self.db.db.execute("CREATE TABLE ticks(t INTEGER,state TEXT)")
        self.at = self.now + timedelta(minutes=29, seconds=59)
        self.assertEqual(t.summary(self.db.db)["unconfirmed"], [])
        self.at += timedelta(seconds=1)
        self.assertEqual(t.summary(self.db.db)["unconfirmed"], [str(self.day)])
        self.at += timedelta(days=2, minutes=10)
        self.assertEqual(t.summary(self.db.db)["phase"], "finished")
        self.assertEqual(t.summary(self.db.db)["unconfirmed"], list(map(str, t.PLAN.days)))

    def test_once(self):
        for i in range(2):
            self.assertEqual(t.transmit(self.day, self.hub, self.db), "accepted")
        self.assertEqual(self.sent, [dict(threadId="fake@chatroom", text=self.report["text"])])
        self.assertEqual(self.sent[0]["text"].splitlines()[0], "12月15日运营日报")
        self.assertIsNone(self.hub.permit)

    def test_old_prefixed_receipt_consumes_original_slot(self):
        key = t.key_for(self.day, self.hub.binding_hash())
        old = digest("【测试】" + self.report["text"])
        with self.db.db:
            self.db.db.execute(
                "INSERT INTO deliveries VALUES(?,?,'accepted',1,1,'original')", (key, old)
            )
        self.assertEqual(t.transmit(self.day, self.hub, self.db), "accepted")
        self.assertEqual(self.db.read(key), ("accepted", old, "original"))
        t.read_snapshot.assert_not_called()
        self.assertFalse(self.sent)

    def test_permit_locks_date_and_full_body(self):
        key = t.key_for(self.day, self.hub.binding_hash())
        body = self.report["text"]

        def valid():
            return True

        old = "【测试】" + body
        wrong = "12月14日运营日报\n其他"
        for text, approved in ((old, old), (wrong, wrong), (body + "附加内容", body)):
            self.hub.permit = (self.day, digest(approved), valid)
            with self.assertRaises(AgentWechatError):
                self.hub.send_text(text, key, valid=valid)
        self.assertFalse(self.sent)

    def test_wrong_date(self):
        with self.assertRaises(ValueError):
            t.transmit(t.PLAN.days[1], self.hub, self.db)
        self.assertFalse(self.sent)

    def test_missing(self):
        self.report["manual"][0]["generationKwh"] = ""
        self.report["text"] = self.report["text"].replace("光伏发电量0度，", "", 1)
        t.transmit(self.day, self.hub, self.db)
        self.assertIn("\n售电收入0元\n\n西区场站", self.sent[0]["text"])
        self.assertNotIn("待更新", self.sent[0]["text"])

    def test_no_manual_pv(self):
        for row in self.report["manual"]:
            row.update(generationKwh="", saleYuan="")
        self.report["text"] = self.report["text"].replace("\n光伏发电量0度，售电收入0元", "")
        self.assertTrue(t.checked(self.day)[0].missing_pv)
        self.assertEqual(t.transmit(self.day, self.hub, self.db), "accepted")
        self.assertEqual(self.sent[0]["text"], self.report["text"])
        self.assertNotIn("光伏", self.sent[0]["text"])
        self.assertNotIn("待更新", self.sent[0]["text"])

    def test_old_pv_placeholder_rejected(self):
        self.report["manual"][0].update(generationKwh="", saleYuan="")
        self.report["text"] = self.report["text"].replace(
            "光伏发电量0度，售电收入0元", "光伏发电量待更新，售电收入待更新", 1
        )
        with self.assertRaises(ValueError):
            t.transmit(self.day, self.hub, self.db)
        self.assertFalse(self.sent)

    def test_offline(self):
        self.online = False
        with self.assertRaises(AgentWechatError):
            t.transmit(self.day, self.hub, self.db)
        self.assertFalse(self.sent)

    def test_room_changed(self):
        self.group = "other"
        with self.assertRaises(AgentWechatError):
            t.transmit(self.day, self.hub, self.db)
        self.assertFalse(self.sent)

    def test_unbound(self):
        with self.assertRaises(AgentWechatError):
            self.hub.send_text("【测试】其他消息", "k", valid=lambda: True)
        self.assertFalse(self.sent)

    def test_lost(self):
        self.reply = "lost"
        with self.assertRaises(AgentWechatError):
            t.transmit(self.day, self.hub, self.db)
        self.assertEqual(t.transmit(self.day, self.hub, self.db), "accepted")
        self.assertEqual(len(self.sent), 1)

    def test_incomplete(self):
        self.report["ready"] = False
        with self.assertRaises(ValueError):
            t.transmit(self.day, self.hub, self.db)
        self.assertFalse(self.sent)

    def test_stale(self):
        self.at = self.at + timedelta(minutes=3)
        with self.assertRaises(ValueError):
            t.transmit(self.day, self.hub, self.db)
        self.assertFalse(self.sent)

    def test_check_locks(self):
        import trial_source as ts

        self.enterContext(patch.object(ts, "PLAN", replace(ts.PLAN, source="platform")))
        info = dict(
            config=dict(mode="off", time="07:00", groupName=t.ROOM),
            liveAllowed=False,
            agent=dict(groupName=t.ROOM),
            cloud=dict(
                groupName=t.ROOM, running=True, fresh=True, wechat="online", group="verified"
            ),
        )
        with patch.object(ts, "datetime") as dt:
            dt.now.return_value = self.now
            with patch.object(ts, "_get", side_effect=[info, self.report]) as get:
                self.assertEqual(ts.read_snapshot(self.day), self.report)
                self.assertEqual(get.call_count, 2)
            for data in (
                {"mode": "live"},
                {"time": "08:30"},
                {"time": "07:01"},
                {"time": "07:30"},
                {"groupName": "wrong"},
            ):
                with patch.object(
                    ts, "_get", return_value=dict(info, config=dict(info["config"], **data))
                ) as get:
                    with self.assertRaises(ts.TrialSourceError):
                        ts.read_snapshot(self.day)
                    self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
