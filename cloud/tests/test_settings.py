import time
import tomllib
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import manual
import run_trial
import trial_source as source
from daily_sender import ReportError, review
from example import synthetic
from settings import PLAN, cutoff, parse


class Portable(unittest.TestCase):
    def setUp(self):
        self.cfg = tomllib.loads(
            (Path(__file__).resolve().parents[1] / "plan.toml").read_text("utf-8")
        )

    def test_closed_by_default(self):
        self.assertFalse(PLAN.scheduled or PLAN.manual)
        self.assertIsNone(run_trial.slot(cutoff(PLAN.days[0]) - timedelta(minutes=2)))
        self.assertFalse(
            manual.allowed(
                PLAN.start,
                PLAN.days[0] - timedelta(days=1),
                int(PLAN.start.timestamp() * 1000) + 5000,
            )
        )

    def test_calendar_boundaries(self):
        for last in [date(2028, 2, 29), date(2028, 12, 31), date(2029, 4, 30)]:
            p = parse(dict(self.cfg, first_day=last - timedelta(days=1), last_day=last))
            self.assertEqual(p.end.date(), last + timedelta(days=1))
            self.assertEqual(p.end.strftime("%H:%M"), "07:30")
            self.assertEqual(len(p.days), 2)
            self.assertEqual(p.expiry, int(p.end.timestamp()) + 6300)

    def test_strict_config(self):
        for fields in (
            dict(room=""),
            dict(manual=1),
            dict(scheduled="true"),
            dict(source="url"),
            dict(extra=True),
            dict(stations=[]),
            dict(account="foo bar"),
            dict(first_day=date(2020, 1, 1)),
            dict(first_day=date(2040, 1, 1)),
            dict(stations=self.cfg["stations"] * 2),
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                parse(self.cfg | fields)

    def test_empty_body_rejected(self):
        day = PLAN.days[0]
        data = synthetic(day, 2)
        for row in data["stations"]:
            row.update(energyWh="0", totalFen="0", electricityFen="0", serviceFen="0", orderCount=0)
        for row in data["manual"]:
            row.update(generationKwh="", saleYuan="", chargingNote="")
        data.update(text="12月15日运营日报\n")
        with patch(
            "daily_sender.PLAN", replace(PLAN, optional=frozenset(i for i, n in PLAN.stations))
        ):
            with self.assertRaises(ReportError):
                review(data, day)

    def test_file_requires_fresh_monitor_and_exact_binding(self):
        stamp = int(time.time() * 1000)
        day = PLAN.days[0]
        binding = dict(name=PLAN.room, account=PLAN.account, target="same")
        status = dict(
            schema=1,
            sampledMs=stamp,
            lastTickMs=stamp,
            alerts=[],
            targetHash="same",
            wechat="online",
            group="verified",
        )
        doc = synthetic(day, stamp)
        with patch.object(source, "private_json", side_effect=[binding, status, doc]):
            self.assertEqual(source.local_snapshot(day), doc)
        for change in (
            dict(schema=2),
            dict(targetHash="other"),
            dict(wechat="unknown"),
            dict(group="mismatch"),
            dict(lastTickMs=stamp - 150001),
            dict(lastTickMs=None),
            dict(sampledMs=stamp - 150001),
            dict(alerts=[dict(code="ledger", recoveredMs=None)]),
        ):
            with patch.object(source, "private_json", side_effect=[binding, status | change, doc]):
                with self.assertRaises(source.TrialSourceError):
                    source.local_snapshot(day)
        for change in (dict(example=True), dict(date="2099-12-31")):
            with patch.object(source, "private_json", side_effect=[binding, status, doc | change]):
                with self.assertRaises(source.TrialSourceError):
                    source.local_snapshot(day)
