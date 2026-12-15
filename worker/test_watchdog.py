"""No network, credentials or production data. Build a private synthetic journal per test."""
from unittest import TestCase
from unittest.mock import Mock, patch
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_wechat import AgentWechatError
from delivery import Journal, digest
from daily_worker import Worker, WorkerError
from test_daily_sender import DAY, example
from watchdog import inspect_worker
from test_daily_worker import STAMP, CLAIM

JID = "daily-" + DAY.isoformat()
TARGET = "a" * 64
KEY = "evcs:daily:" + DAY.isoformat() + ":" + TARGET


class Tests(TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.db_path = Path(tmp) / "audit.sqlite"
        self.ms = STAMP
        self.agent = Mock(group_name="A")
        self.agent.target_hash.return_value = self.agent.binding_hash.return_value = TARGET
        self.agent.send_text.return_value = {"state":"accepted","id":"accepted_stub"}
        self.agent.lookup.return_value = None
        self.api = Mock()
        self.api.post.side_effect = self.respond
        self.jobs = []
        self.ack = True
        self.start()

    def start(self):
        self.journal = self.enterContext(closing(Journal(self.db_path)))
        self.worker = Worker(self.api, self.agent, self.journal, now_ms=lambda:self.ms)

    def respond(self, payload):
        if payload["action"] == "poll":
            return {"job":self.jobs.pop(0) if self.jobs else None,"nowMs":self.ms}
        if self.ack:
            return {"ok":True}
        raise WorkerError("synthetic outage")

    def task(self, **values):
        r = example() | {"asOfMs":self.ms}
        self.jobs.append(dict(id=JID, claim=CLAIM, mode="live", date=DAY.isoformat(),
                              targetHash=TARGET, groupName="A", requirePv=True,
                              deadlineMs=self.ms + 300000, report=r) | values)

    def status(self, retry=False):
        value = inspect_worker(self.worker, retry)
        self.assertEqual(set(value), {"date","state","action","retry_count","checked_ms"})
        self.assertNotIn(TARGET, repr(value))
        self.assertNotIn("accepted_stub", repr(value))
        return value

    def test_ack_and_bound_receipt_required(self):
        self.task()
        self.worker.run_once()
        self.start()
        self.assertEqual(self.status(True)["state"],"accepted")
        self.agent.send_text.assert_called_once()
        self.journal.db.execute("UPDATE deliveries SET receipt='different'")
        self.assertEqual(self.status(True)["state"],"uncertain")
        self.agent.send_text.assert_called_once()

    def test_manual_and_simulated_are_not_daily_success(self):
        self.journal.submit_once(self.agent,KEY,"synthetic manual test")
        self.assertEqual(self.status(True)["state"],"unlinked")
        self.api.post.assert_not_called()
        self.task(mode="simulate")
        self.worker.run_once()
        self.assertEqual(self.status(True)["state"],"simulated")
        self.agent.send_text.assert_called_once()

    def test_explicit_preview_does_not_count(self):
        self.task(id="test-12345",mode="simulate")
        self.worker.run_once()
        self.assertEqual(self.status()["state"], "no_task")
        self.agent.send_text.assert_not_called()

    def test_live_cannot_be_mislabelled_as_a_manual_preview(self):
        self.task(id="test-999",mode="live")
        self.assertEqual(self.worker.run_once(),"failed")
        self.agent.send_text.assert_not_called()

    def test_one_retry_poll_uses_the_server_claim_and_cannot_repeat(self):
        self.task()
        self.assertEqual(self.status()["state"], "stale")
        self.api.post.assert_not_called()
        res=self.status(True)
        self.assertEqual((res["action"],res["state"],res["retry_count"]),("poll","accepted",1))
        self.assertEqual(self.status(True)["action"],"blocked")
        self.agent.send_text.assert_called_once()

    def test_bounded_rechecks_survive_restarts(self):
        self.assertEqual(self.status(True)["action"], "poll")
        self.start()
        self.assertEqual(self.status(True)["action"], "cooldown")
        self.ms+=300000
        self.assertEqual(self.status(True)["action"], "poll")
        self.ms+=300000
        self.assertEqual(self.status(True)["action"], "limit")
        self.assertEqual(self.api.post.call_count,2)

    def test_cutoff_and_lock(self):
        self.ms-=1
        self.assertEqual(self.status(True)["state"],"before_window")
        self.ms+=1800001
        self.assertEqual(self.status(True)["state"],"overdue")
        self.worker.live=False
        self.assertEqual(self.status(True)["state"],"disabled")
        self.api.post.assert_not_called()

    def test_recover_lost_ack_only(self):
        self.task()
        self.ack=False
        with self.assertRaises(WorkerError):
            self.worker.run_once()
        self.start()
        self.assertEqual(self.status()["state"],"awaiting_ack")
        self.ack=True
        self.ms+=3600000
        result=self.status(True)
        self.assertEqual((result["state"],result["action"]),("accepted","reconcile"))
        self.agent.send_text.assert_called_once()
        self.assertEqual(sum(x.args[0]["action"]=="poll" for x in self.api.post.call_args_list),1)

    def test_unknown_only_checks_same_receipt(self):
        self.task()
        self.agent.send_text.side_effect=AgentWechatError("simulated timeout")
        self.worker.run_once()
        self.assertEqual(self.status(True)["state"],"uncertain")
        self.agent.lookup.assert_called_once_with(KEY)
        self.ms+=300000
        self.agent.lookup.return_value={"id":"accepted_stub","state":"accepted"}
        self.assertEqual(self.status(True)["state"],"accepted")
        self.agent.send_text.assert_called_once()

    @patch("daily_worker.time.sleep")
    def test_preflight_recovers_before_any_reservation(self, sleep):
        self.task()
        self.agent.check_target.side_effect=[None,AgentWechatError("offline"),None]
        self.assertEqual(self.worker.run_once(),"accepted")
        self.agent.send_text.assert_called_once()
        sleep.assert_called_once_with(2)

    @patch("daily_worker.time.sleep")
    def test_expiry_during_preflight_never_submits(self, sleep):
        self.task()
        self.agent.check_target.side_effect=[None,AgentWechatError("offline")]
        sleep.side_effect=lambda delay:setattr(self,"ms",STAMP+600000)
        self.assertEqual(self.worker.run_once(),"failed")
        self.agent.send_text.assert_not_called()

    def test_final_rejection_never_retried(self):
        self.task()
        self.agent.send_text.return_value={"id":"failed_stub","state":"failed"}
        self.worker.run_once()
        res=self.status(True)
        self.assertEqual((res["state"],res["action"]),("failed","blocked"))
        self.agent.send_text.assert_called_once()
