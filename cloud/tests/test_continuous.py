import json
import tempfile
import tomllib
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import manual
import notify
import run_trial as t
from delivery import Journal, digest
from example import synthetic
from settings import BEIJING, cutoff, parse


class LongSchedule(unittest.TestCase):
    def setUp(self):
        cfg = tomllib.loads((Path(__file__).resolve().parents[1] / "plan.toml").read_text())
        cfg.pop("last_day")
        self.plan = parse(dict(cfg, continuous=True, scheduled=True, manual=True))
        self.assertIsNone(self.plan.expiry)
        self.assertIsNone(self.plan.end)
        self.enterContext(patch.object(t, "PLAN", self.plan))
        self.enterContext(patch.object(t, "END", None))
        self.enterContext(patch.object(manual, "PLAN", self.plan))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(t, "HOME", self.root))
        self.now = datetime(2032, 3, 1, 7, 0, tzinfo=BEIJING)
        self.enterContext(patch.object(t, "clock", side_effect=lambda: self.now))
        self.enterContext(patch.object(manual, "clock", side_effect=lambda: self.now))
        self.day = self.now.date() - timedelta(days=1)
        self.cfg = dict(
            name=self.plan.room,
            account=self.plan.account,
            own="sample",
            thread="abc@chatroom",
            expiry=int(self.now.timestamp()) + 30 * 86400,
            token="mock",
            target=digest("sample\nabc@chatroom"),
        )

    def test_fixed_plan_longer_than_90_days(self):
        cfg = tomllib.loads((Path(__file__).resolve().parents[1] / "plan.toml").read_text())
        plan = parse(dict(cfg, first_day=date(2020, 1, 1), last_day=date(2030, 1, 1)))
        self.assertTrue(plan.covers(date(2027, 1, 1)))
        self.assertFalse(plan.covers(date(2030, 1, 2)))
        self.assertEqual(plan.end.date(), date(2030, 1, 2))

    def test_years_later_and_closed_windows(self):
        self.assertEqual(t.slot(self.now), date(2032, 2, 29))
        self.assertFalse(t.slot(cutoff(self.day)))
        self.assertFalse(
            t.slot(cutoff(self.plan.first_day - timedelta(days=1)) - timedelta(minutes=1))
        )
        self.assertTrue(manual.reserved(self.now, self.day))
        self.assertFalse(manual.reserved(cutoff(self.day), self.day))
        self.assertTrue(manual.allowed(self.now, self.day, int(self.now.timestamp() * 1000) + 5000))
        self.assertEqual(len(self.plan.recent(self.now.date())), 90)
        self.assertEqual(self.plan.recent(self.now.date())[-1], self.day)

    def test_expired_tokens_and_wrong_target_blocked(self):
        for cls in [t.TrialHub, manual.ManualHub]:
            cls(self.cfg)
            for edit in (
                dict(expiry=1),
                dict(expiry=int(self.now.timestamp()) + 32 * 86400),
                dict(name="wrong"),
                dict(own="other"),
            ):
                with self.assertRaises(ValueError):
                    cls(self.cfg | edit)
        t.publish_expiry(self.cfg["expiry"])
        self.assertEqual((self.root / "sender-expiry").read_text(), str(self.cfg["expiry"]))

    def test_restart_and_new_credential_share_receipt(self):
        path = self.root / "outbox.sqlite"
        posts = []

        def fake(path, **kwargs):
            if path == "":
                return dict(
                    id=self.plan.account,
                    authenticated=True,
                    connection="online",
                    ownUsername="sample",
                    profileRecoveryPending=False,
                    incomingTransport="native_push",
                )
            if path.startswith("/groups/"):
                return dict(
                    name=self.plan.room,
                    displayName=self.plan.room,
                    roomId=self.cfg["thread"],
                    isInGroup=True,
                    id=self.cfg["thread"],
                )
            self.assertEqual(path, "/sends")
            posts.append(json.loads(kwargs["data"]))
            return dict(
                id="a",
                accountId=self.plan.account,
                destination=self.cfg["thread"],
                state="accepted",
            )

        for token in ("old", "new"):
            hub = t.TrialHub(self.cfg | dict(token=token))
            hub._request = fake
            db = Journal(path)
            try:
                doc = synthetic(self.day, int(self.now.timestamp() * 1000))
                with patch.object(t, "read_snapshot", return_value=doc):
                    self.assertEqual(t.step(self.now, hub, db, True), "accepted")
            finally:
                db.close()
        self.assertEqual(posts, [dict(threadId=self.cfg["thread"], text=doc["text"])])

    def test_previous_manual_blocks_new_schedule(self):
        hub = t.TrialHub(self.cfg)
        db = Journal(self.root / "manual-web.sqlite")
        key = t.key_for(self.day, self.cfg["target"])
        with db.db:
            db.db.execute("INSERT INTO deliveries VALUES(?,?,'unconfirmed',1,1,NULL)", (key, "x"))
        db.close()
        db = Journal(self.root / "outbox.sqlite")
        self.addCleanup(db.close)
        self.assertEqual(t.transmit(self.day, hub, db), "manual_exists")
        self.assertIsNone(db.read(key))


class Incidents(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("notify.print", create=True))
        self.db = notify.open_log(":memory:")
        self.addCleanup(self.db.close)
        self.send = self.enterContext(patch.object(notify, "send"))

    def tick(self, t, status, live=False, renewal=False):
        sample = dict(
            wechat=status,
            sampledMs=t * 1000,
            alerts=[dict(code="renewal", recoveredMs=None)] if renewal else [],
        )
        notify.update(self.db, sample, t, live)
        notify.dispatch(self.db, t, live)

    def events(self):
        return self.db.execute("SELECT code,phase,state FROM events ORDER BY stamp").fetchall()

    def test_local_only_debounce_and_no_replay(self):
        for at, status in [
            (0, "offline"),
            (30, "online"),
            (90, "offline"),
            (150, "offline"),
            (200, "offline"),
            (225, "unknown"),
            (260, "online"),
            (320, "online"),
        ]:
            self.tick(at, status)
        self.assertEqual(
            self.events(), [("wechat", "raised", "local"), ("wechat", "recovered", "local")]
        )
        self.tick(400, "online", True)
        self.send.assert_not_called()

    def test_probe_is_not_logout(self):
        self.tick(10, "unknown")
        self.tick(100, "unknown")
        self.assertEqual(self.events(), [("probe", "raised", "local")])
        self.assertIsNone(
            notify.observe(dict(wechat="online", sampledMs=1, alerts=[]), 200)["wechat"]
        )

    def test_retry_reuses_event_id_no_credentials(self):
        self.send.side_effect = [TimeoutError(), None]
        for at in [0, 60, 120]:
            self.tick(at, "online", True, True)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        self.assertEqual(set(self.send.call_args.args[0]), {"id", "at", "code", "phase", "message"})
        self.assertEqual(self.events(), [("renewal", "raised", "accepted")])
