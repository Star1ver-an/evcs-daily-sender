"""All I/O here is mocked or in a private test directory. No DPAPI or network calls."""

from contextlib import nullcontext, redirect_stdout
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from agent_wechat import AgentWechat
from daily_worker import HOST, PATH, PushAPI, Worker, WorkerError, main
from delivery import Journal
from test_agent_wechat import ACCOUNT, GROUP, JOINED, ONLINE, RECEIPT, TOKEN, reply
from test_daily_sender import NOW, DAY, example

STAMP = int(NOW.timestamp()*1000)
SECRET = "a" * 64
ID = "daily-2025-12-31"
CLAIM = "f" * 32


class WorkerTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.hub = self.enterContext(patch("agent_wechat.HTTPConnection")).return_value
        self.platform = Mock()
        self.platform.post.side_effect = self.post
        self.hub.getresponse.side_effect = self.respond
        self.ms = STAMP
        self.setup_worker()
        self.job = dict(id=ID, claim=CLAIM, mode="simulate", date=DAY.isoformat(),
                        targetHash=self.agent.binding_hash(), groupName="A", requirePv=True,
                        deadlineMs=STAMP+300000, report=example())
        self.calls = []
        self.results = []
        self.polls = []
        self.receipt = RECEIPT | {"state":"accepted"}
        self.ack = {"ok":True}
        self.online = True

    def setup_worker(self, live=False):
        if hasattr(self, "journal"):
            self.journal.close()
        self.journal = Journal(self.root / "synthetic.sqlite")
        self.addCleanup(self.journal.close)
        self.agent = AgentWechat(TOKEN, ACCOUNT, GROUP, own_username=ONLINE["ownUsername"],
                                 group_name="A", allow_daily_reports=live)
        self.worker = Worker(self.platform, self.agent, self.journal, now_ms=lambda:self.ms)

    def respond(self):
        method, path = self.hub.request.call_args.args
        self.calls.append((method, path))
        if method == "POST":
            if isinstance(self.receipt, Exception):
                raise self.receipt
            return reply(self.receipt, 202)
        if "/groups/" in path:
            return reply(JOINED)
        if "/sends/" in path:
            return reply(self.receipt) if self.receipt else reply({"error":{"code":"not_found"}}, 404)
        return reply(ONLINE | {"authenticated":self.online})

    def post(self, data):
        if data["action"] == "poll":
            self.polls.append(data)
            job, self.job = self.job, None
            return {"nowMs":STAMP, "job":job}
        self.assertEqual(data["action"], "result")
        self.results.append(data)
        if isinstance(self.ack, Exception):
            raise self.ack
        return self.ack

    def pending(self):
        return self.journal.db.execute("SELECT COUNT(*) FROM worker_results").fetchone()[0]

    def sends(self):
        return [item for item in self.calls if item[0]=="POST"]

    def test_simulation_reports_only_metadata_even_if_both_sides_allow_live(self):
        self.setup_worker(True)
        self.assertEqual(self.worker.run_once(), "simulated")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.polls, [dict(action="poll", groupName="A", targetHash=self.agent.binding_hash(),
                                           wechatReady=True, live=True)])
        self.assertEqual(self.results, [dict(action="result", id=ID, claim=CLAIM, state="simulated",
                                            code="ok", receipt="")])
        self.assertEqual(self.pending(), 0)
        self.assertIsNone(self.journal.db.execute("SELECT * FROM deliveries").fetchone())

    def test_known_read_only_group_is_never_promoted_by_server(self):
        self.job["mode"] = "live"
        self.assertEqual(self.worker.run_once(), "failed")
        self.assertEqual(self.results[0]["code"], "locked")
        self.assertFalse(self.polls[0]["live"])
        self.assertFalse(self.sends())

    def test_invalid_and_mismatched_jobs_cannot_submit(self):
        self.setup_worker(True)
        job = self.job | {"mode":"live"}
        for update, expected in [
            ({"targetHash":"x"*64}, "mismatch"), ({"groupName":"other"}, "mismatch"),
            ({"report":example()|{"changed":True}}, "invalid"),
            ({"report":example()|{"text":"untrusted"}}, "invalid"),
            ({"mode":"LIVE"}, "invalid"), ({"deadlineMs":STAMP}, "expired"),
            ({"requirePv":"false"}, "invalid"), ({"date":"2025-12-30"}, "expired"),
            ({"date":"2026-01-01"}, "invalid"), ({"date":None}, "invalid"),
        ]:
            with self.subTest(expected=expected):
                self.job = job | update
                self.assertEqual(self.worker.run_once(), "failed")
                self.assertEqual(self.results[-1]["code"], expected)
        self.assertFalse(self.sends())

    def test_untrusted_identifier_cannot_reach_result_api(self):
        job = self.job
        for update in ({"claim":"bad"}, {"id":"\n"}, {"id":42}):
            self.job = job | update
            with self.assertRaises(WorkerError):
                self.worker.run_once()
        self.assertFalse(self.results)
        self.assertFalse(self.sends())

    def test_offline_heartbeat_does_not_submit_incoming_task(self):
        self.setup_worker(True)
        self.online = False
        self.job["mode"] = "live"
        self.assertEqual(self.worker.run_once(), "failed")
        self.assertFalse(self.polls[0]["wechatReady"])
        self.assertEqual(self.results[0]["code"], "offline")
        self.assertEqual(self.worker.run_once(), "offline")
        self.assertFalse(self.sends())

    def test_asymmetric_pv_rule(self):
        report = self.job["report"]
        report["manual"][0]["saleYuan"] = ""
        report["text"] = report["text"].replace("售电收入0元", "售电收入待更新", 1)
        optional = self.job | {"requirePv":False}
        self.assertEqual(self.worker.run_once(), "failed")
        self.assertEqual(self.results[-1]["code"], "invalid")
        self.job = optional
        self.assertEqual(self.worker.run_once(), "simulated")
        self.assertFalse(self.sends())

    def test_simulate_historical_day_with_server_selected_schedule(self):
        self.ms = int((NOW + timedelta(days=45, hours=7)).timestamp()*1000)
        job = self.job | {"deadlineMs":self.ms+2000}
        self.assertEqual(self.worker.handle(job, self.ms, True), "simulated")
        self.assertEqual(self.worker.handle(job | {"id":"late"}, self.ms-120001, True), "failed")
        self.assertEqual(self.results[-1]["code"], "expired")
        self.assertFalse(self.sends())

    def test_first_live_submit_and_duplicate_claim_share_one_local_receipt(self):
        self.setup_worker(True)
        self.job["mode"] = "live"
        again = self.job | {"claim":"e"*32}
        self.assertEqual(self.worker.run_once(), "accepted")
        self.assertEqual(self.results[-1]["receipt"], RECEIPT["id"])
        self.setup_worker(True)
        self.job = again
        self.assertEqual(self.worker.run_once(), "accepted")
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(self.results[-1]["receipt"], RECEIPT["id"])

    def test_changed_body_can_never_inherit_a_previous_accepted_receipt(self):
        self.setup_worker(True)
        self.job["mode"] = "live"
        self.assertEqual(self.worker.run_once(), "accepted")
        changed = example()
        changed["manual"][0]["solarNote"] = "模拟说明"
        changed["text"] = changed["text"].replace("售电收入0元", "售电收入0元（模拟说明）", 1)
        self.job = dict(id=ID, claim=CLAIM, mode="live", date=DAY.isoformat(),
                        targetHash=self.agent.binding_hash(), groupName="A", requirePv=True,
                        deadlineMs=STAMP+300000, report=changed)
        self.assertEqual(self.worker.run_once(), "failed")
        self.assertEqual(self.results[-1]["code"], "mismatch")
        self.assertEqual(self.results[-1]["receipt"], "")
        self.assertEqual(len(self.sends()), 1)

    def test_live_report_staleness_and_midnight_guard(self):
        self.setup_worker(True)
        self.job["mode"] = "live"
        job = self.job
        self.ms = STAMP + 121000
        self.assertEqual(self.worker.handle(job, self.ms, True), "failed")
        self.assertEqual(self.results[-1]["code"], "expired")
        self.ms = int(NOW.replace(hour=0, minute=0).timestamp()*1000) - 1000
        job["report"].update(asOfMs=self.ms+1000, updatedMs=self.ms)
        self.assertEqual(self.worker.handle(job, self.ms+1000, True), "failed")
        self.assertEqual(self.results[-1]["code"], "expired")
        self.assertFalse(self.sends())

    def test_lost_result_is_replayed_by_id_after_restart_without_posting_to_wechat(self):
        self.setup_worker(True)
        self.job["mode"] = "live"
        self.ack = WorkerError("dropped result")
        with self.assertRaises(WorkerError):
            self.worker.run_once()
        self.assertEqual(self.pending(), 1)
        self.setup_worker()
        self.ack = {"ok":True}
        self.assertEqual(self.worker.run_once(), "accepted")
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.results[0], self.results[1])
        self.assertEqual(len(self.sends()), 1)

    def test_missing_ack_remains_durable_but_does_not_block_poll(self):
        self.ack = {"ok":1}
        with self.assertRaises(WorkerError):
            self.worker.run_once()
        self.assertEqual(self.worker.run_once(), "retry")
        self.assertEqual(self.pending(), 1)
        self.assertEqual(len(self.polls), 2)
        self.assertEqual(self.sends(), [])

    def test_lost_wechat_reply_reconciles_after_restart_and_no_retry_on_absence(self):
        self.setup_worker(True)
        self.job["mode"] = "live"
        self.receipt = TimeoutError("lost")
        self.assertEqual(self.worker.run_once(), "uncertain")
        self.assertEqual(self.results[-1]["state"], "uncertain")
        self.setup_worker()
        self.receipt = None
        self.assertEqual(self.worker.run_once(), "uncertain")
        self.assertEqual(len(self.results), 1)
        self.receipt = RECEIPT | {"state":"accepted"}
        self.assertEqual(self.worker.run_once(), "accepted")
        self.assertEqual(self.results[-1]["receipt"], RECEIPT["id"])
        self.assertEqual(self.pending(), 0)
        self.assertEqual(len(self.sends()), 1)

    def test_queued_to_rejected(self):
        self.setup_worker(True)
        self.job["mode"] = "live"
        self.receipt = RECEIPT
        self.assertEqual(self.worker.run_once(), "uncertain")
        self.receipt = RECEIPT | {"state":"failed"}
        self.assertEqual(self.worker.run_once(), "failed")
        self.assertEqual(self.results[-1]["code"], "rejected")
        self.assertEqual(self.pending(), 0)
        self.assertEqual(len(self.sends()), 1)

    def test_interruption_between_submission_and_result_write(self):
        self.setup_worker(True)
        self.job["mode"] = "live"
        with patch.object(self.worker, "_record", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.worker.run_once()
        self.setup_worker()
        self.assertEqual(self.worker.run_once(), "accepted")
        self.assertEqual(len(self.sends()), 1)

    def test_interruption_before_local_reservation_fails_closed(self):
        self.setup_worker(True)
        self.job["mode"] = "live"
        with patch.object(self.journal, "submit_once", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.worker.run_once()
        self.setup_worker()
        self.assertEqual(self.worker.run_once(), "failed")
        self.assertEqual(self.results[-1]["code"], "transport")
        self.assertEqual(self.sends(), [])


class EndpointTests(TestCase):
    def test_office_proxy_tunnels_tls_to_fixed_host_only(self):
        with patch("daily_worker.proxy_bypass", return_value=False), patch("daily_worker.HTTPSConnection") as tls:
            with patch("daily_worker.getproxies", return_value={"https":"http://127.0.0.1:9999"}):
                tls.return_value.getresponse.return_value = reply({"ok":True})
                self.assertEqual(PushAPI(SECRET).post({"action":"poll"}), {"ok":True})
                tls.assert_called_once_with("127.0.0.1",9999,timeout=18)
                tls.return_value.set_tunnel.assert_called_once_with(HOST,443)
            with patch("daily_worker.getproxies",return_value={"https":"http://other.example.com:9999"}):
                with self.assertRaises(WorkerError):
                    PushAPI(SECRET).post({"action":"poll"})
            self.assertEqual(tls.call_count,1)

    @patch("daily_worker.getproxies",return_value={})
    @patch("daily_worker.HTTPSConnection")
    def test_fixed_https_post_and_no_redirects_or_ambiguous_responses(self, conn, proxies):
        api = PushAPI(SECRET)
        c = conn.return_value
        c.getresponse.return_value = reply({"ok":True})
        self.assertEqual(api.post({"action":"poll"}), {"ok":True})
        conn.assert_called_once_with(HOST, timeout=18)
        self.assertEqual(c.request.call_args.args, ("POST", PATH))
        self.assertEqual(c.request.call_args.kwargs["headers"]["Authorization"], "Bearer " + SECRET)
        self.assertEqual(json.loads(c.request.call_args.kwargs["body"]), {"action":"poll"})
        for response in (reply({"data":SECRET}, 302), reply({"data":SECRET}, 401), reply(b'null'),
                         reply(b'{"a":1,"a":2}'), reply({}, mime="text/html"), reply(b' '*65537)):
            c.getresponse.return_value = response
            with self.assertRaises(WorkerError) as issue:
                api.post({"action":"poll"})
            self.assertNotIn(SECRET, str(issue.exception))
        c.getresponse.side_effect = TimeoutError(SECRET)
        with self.assertRaises(WorkerError) as issue:
            api.post({"action":"poll"})
        self.assertNotIn(SECRET, str(issue.exception))
        self.assertEqual(c.request.call_count, 8)

    def test_cli_gates_and_no_credentials_in_output(self):
        fake = {"account":ACCOUNT, "thread":GROUP, "token":TOKEN, "own":ONLINE["ownUsername"], "name":"A"}
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("local_settings.directory", return_value=root))
        self.enterContext(patch("daily_worker._single_process", return_value=nullcontext()))
        unseal = self.enterContext(patch("local_settings.unseal"))
        run = self.enterContext(patch("daily_worker.Worker.run_once", autospec=True, return_value="idle"))
        for local, binding, expected in ((False,True,False), (True,False,False), (True,True,True),
                                          ("true",True,False), (True,1,False)):
            unseal.side_effect = [{"token":SECRET,"live":local}, fake | {"allow_daily_reports":binding}]
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(main(), 0)
            self.assertIs(run.call_args.args[0].live, expected)
            self.assertEqual(out.getvalue(), "idle\n")
        unseal.side_effect = ValueError(SECRET)
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(), 1)
        self.assertEqual(out.getvalue(), "worker_error\n")
