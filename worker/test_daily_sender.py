"""Synthetic reports only. No login or network."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
from unittest import TestCase
from unittest.mock import Mock, patch
from contextlib import nullcontext
import json
from email.message import Message

from daily_sender import BEIJING, STATIONS, business_day, review, tick
from delivery import Journal
from report_reader import ReportError, WorkbenchReader, URL
from agent_wechat import AgentWechat, AgentWechatError
from test_agent_wechat import ACCOUNT, GROUP, JOINED, ONLINE, RECEIPT, TOKEN, reply

NOW = datetime(2026, 1, 1, 8, 30, tzinfo=BEIJING)
DAY = (NOW - timedelta(days=1)).date()


def example():
    ms = int(NOW.timestamp() * 1000)
    rows = [dict(stationId=i, name=n, coverage="complete", orderCount=2, pendingCount=0,
                 amountMismatch=False, energyWh="1201", totalFen="132", electricityFen="91",
                 serviceFen="41") for i,n in STATIONS]
    manual = [dict(stationId=i, generationKwh="0", saleYuan="0", chargingNote="", solarNote="")
              for i,n in STATIONS]
    block = "场站\n1.充电量：1.201度\n2.充电次数：2次\n3.收入：1.32元\n4.电费：0.91元\n5.服务费：0.41元\n光伏发电量0度，售电收入0元"
    return dict(date="2025-12-31", ready=True, revision=1, updatedMs=ms-10000,
                asOfMs=ms, changed=False, stations=rows, manual=manual,
                text="12月31日运营日报\n垚鑫" + block + "\n\n龙泉湖" + block)


class DeliveryDecision(TestCase):
    def setUp(self):
        self.report = example()
        self.load = Mock(return_value=self.report)
        self.client = Mock()
        self.client.target_hash.return_value = "example"
        self.client.send_text.return_value = {"state": "accepted", "id": "mock-only"}
        self.journal = Journal(":memory:")
        self.addCleanup(self.journal.close)
        self.channel = self.client, self.journal

    def test_clock_boundaries_and_rollover(self):
        for when in (NOW - timedelta(seconds=1), NOW + timedelta(minutes=30)):
            self.assertEqual(tick(self.load, clock=lambda: when, channel=self.channel), "outside_window")
        self.load.assert_not_called()
        self.assertEqual(business_day(NOW.astimezone(timezone.utc)), DAY)
        self.assertEqual(business_day(NOW + timedelta(minutes=29, seconds=59)), DAY)
        with self.assertRaises(ReportError):
            business_day(NOW.replace(tzinfo=None))

    def test_default_never_dispatches(self):
        self.assertEqual(tick(self.load, clock=lambda: NOW), "dry_run_ready")
        self.load.assert_called_once_with(DAY)
        self.client.send_text.assert_not_called()
        self.assertNotIn("垚鑫", repr(review(self.report, DAY)))

    def test_missing_pv_and_explicit_zero_differ(self):
        self.report["manual"][0]["generationKwh"] = ""
        self.report["text"] = self.report["text"].replace("光伏发电量0度", "光伏发电量待更新", 1)
        self.assertEqual(tick(self.load, clock=lambda: NOW), "dry_run_pending_pv")
        self.assertEqual(tick(self.load, clock=lambda: NOW, channel=self.channel), "pending_pv")
        self.client.send_text.assert_not_called()

    def test_fail_closed_on_untrusted_data(self):
        for update in (dict(date="2025-12-30"), dict(ready=False), dict(revision=0), dict(revision=True),
                       dict(changed=True), dict(manual=[]), dict(text=self.report["text"]+"\n其他消息")):
            with self.assertRaises(ReportError):
                review(self.report | update, DAY)
        for update in (dict(stationId="other"), dict(coverage="unknown"), dict(pendingCount=1),
                       dict(energyWh="1200"), dict(serviceFen="42"), dict(amountMismatch=True),
                       dict(orderCount=True), dict(totalFen=None)):
            changed = deepcopy(self.report)
            changed["stations"][0].update(update)
            with self.assertRaises(ReportError):
                review(changed, DAY)
        for update in (dict(solarNote="x\n"), dict(chargingNote="\u202e"), dict(saleYuan="-1"),
                       dict(stationId="other"), dict(generationKwh="3.0001")):
            changed = deepcopy(self.report)
            changed["manual"][1].update(update)
            with self.assertRaises(ReportError):
                review(changed, DAY)

    def test_expired_response(self):
        for delta in (121, 1800):
            clock = Mock(side_effect=[NOW, NOW + timedelta(seconds=delta)])
            self.assertEqual(tick(self.load, clock=clock, channel=self.channel), "expired")
        self.client.send_text.assert_not_called()

    def test_schedule_to_fake_target_only_once(self):
        for attempt in range(3):
            self.assertEqual(tick(self.load, clock=lambda: NOW, channel=self.channel), "accepted")
            self.report["revision"] += 1
        self.load.assert_called_once_with(DAY)
        self.client.send_text.assert_called_once()
        self.assertEqual(self.client.send_text.call_args.args,
                         (self.report["text"], "evcs:daily:2025-12-31:example"))

    def test_no_extra_polls_for_pending_task(self):
        self.client.send_text.return_value = {"state":"queued", "id":"fake-id"}
        self.client.lookup.return_value = {"state":"accepted", "id":"fake-id"}
        self.assertEqual(tick(self.load, clock=lambda: NOW, channel=self.channel), "queued")
        self.assertEqual(tick(self.load, clock=lambda: NOW, channel=self.channel), "accepted")
        self.load.assert_called_once_with(DAY)
        self.client.send_text.assert_called_once()
        self.client.lookup.assert_called_once()

    def test_read_only_binding_stops_before_fetch(self):
        agent = AgentWechat(TOKEN, ACCOUNT, GROUP, own_username="wxid_example", group_name="A")
        with self.assertRaises(AgentWechatError):
            tick(self.load, clock=lambda: NOW, channel=(agent, self.journal))
        self.load.assert_not_called()

    @patch("agent_wechat.HTTPConnection")
    def test_full_offline_workbench_to_hub_with_lost_reply(self, connection):
        reader = WorkbenchReader(CookieJar())
        reader._http = Mock()
        source = reply(self.report)
        source.headers["Cache-Control"] = "no-store"
        source.url = URL + DAY.isoformat()
        reader._http.open.return_value = nullcontext(source)
        agent = AgentWechat(TOKEN, ACCOUNT, GROUP, own_username="wxid_example",
                            group_name="A", allow_daily_reports=True)
        hub = connection.return_value
        hub.getresponse.side_effect = [
            reply(ONLINE), reply(JOINED), reply(ONLINE), reply(JOINED),
            TimeoutError(), reply(RECEIPT | {"state": "accepted"})]
        def poll():
            return tick(reader, clock=lambda: NOW, channel=(agent, self.journal))
        with self.assertRaises(AgentWechatError):
            poll()
        self.assertEqual(poll(), "accepted")
        self.assertEqual(poll(), "accepted")
        reader._http.open.assert_called_once()
        requests = hub.request.call_args_list
        self.assertEqual([r.args[0] for r in requests], ["GET"] * 4 + ["POST", "GET"])
        self.assertEqual(json.loads(requests[4].kwargs["body"]), {"text":self.report["text"], "threadId":GROUP})
        key = requests[4].kwargs["headers"]["Idempotency-Key"]
        self.assertEqual(key, "evcs:daily:2025-12-31:" + agent.target_hash())
        from urllib.parse import parse_qs, urlsplit
        self.assertEqual(parse_qs(urlsplit(requests[5].args[1]).query), {"key":[key]})


class SessionReaderTests(TestCase):
    def test_only_json_from_expected_host_and_date(self):
        reader = WorkbenchReader(CookieJar())
        reader._http = Mock()
        headers = Message()
        headers["Content-Type"] = "application/json"
        headers["Cache-Control"] = "no-store"
        url = URL + DAY.isoformat()
        response = Mock(url=url, headers=headers, status=200)
        response.read.return_value = b'{"ready":false}'
        reader._http.open.return_value = nullcontext(response)
        self.assertEqual(reader(DAY), {"ready":False})
        req = reader._http.open.call_args.args[0]
        self.assertEqual((req.full_url, req.get_method()), (url, "GET"))
        for invalid in (b'{"ready":true,"ready":false}', b'[]', b'[]'+b' '*32768):
            response.read.return_value = invalid
            with self.assertRaises(ReportError):
                reader(DAY)
        response.read.return_value = b'{}'
        response.url = url + "#changed"
        with self.assertRaises(ReportError):
            reader(DAY)
        with self.assertRaises(ReportError):
            reader("2025-12-31&other=1")
