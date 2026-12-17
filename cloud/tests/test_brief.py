"""Offline contract tests. The synthetic example is a fixed fixture, never an input to the sender."""

import unittest
from datetime import date
from decimal import localcontext

from daily_sender import ReportError, review

DAY = date(2026, 12, 13)
TEXT = """12月13日运营日报
东区场站
1.充电量：10.75度
2.充电次数：3次
3.收入：8.19元
4.电费：6.54元
5.服务费：1.65元
光伏发电量5.6度，售电收入2.21元（样例备注甲）

西区场站
1.充电量：9.291度（模拟检修）
2.充电次数：4次
3.收入：5.49元
4.电费：4.02元
5.服务费：1.47元
光伏发电量0度，售电收入0元（样例备注乙）"""


def fixture():
    complete = dict(coverage="complete", pendingCount=0, amountMismatch=False)
    stations = [
        dict(
            stationId="A01",
            name="东区",
            orderCount=3,
            energyWh="10750",
            totalFen="819",
            electricityFen="654",
            serviceFen="165",
            **complete,
        ),
        dict(
            stationId="B02",
            name="西区",
            orderCount=4,
            energyWh="9291",
            totalFen="549",
            electricityFen="402",
            serviceFen="147",
            **complete,
        ),
    ]
    manual = [
        dict(
            stationId="A01",
            generationKwh="5.6",
            saleYuan="2.21",
            chargingNote="",
            solarNote="样例备注甲",
        ),
        dict(
            stationId="B02",
            generationKwh="0",
            saleYuan="0",
            chargingNote="模拟检修",
            solarNote="样例备注乙",
        ),
    ]
    stations.append(
        dict(
            stationId="C03",
            name="南区",
            orderCount=0,
            energyWh="0",
            totalFen="0",
            electricityFen="0",
            serviceFen="0",
            **complete,
        )
    )
    manual.append(
        dict(stationId="C03", generationKwh="", saleYuan="", chargingNote="", solarNote="")
    )
    details = [
        dict(
            stationId=s["stationId"],
            name=s["name"],
            weather="小雪，-4～0℃",
            trend="较前日充电量-35.0%，收入-45.0%",
            offline="11:10至11:30",
            advice=["分析区建议"],
            solarAdvice="工作台提示",
            prevGenerationKwh="800",
        )
        for s in stations
    ]
    return dict(
        date="2026-12-13",
        ready=True,
        changed=False,
        revision=3,
        updatedMs=1797200100000,
        asOfMs=1797202800000,
        stations=stations,
        manual=manual,
        text=TEXT,
        insights=dict(stations=details, attributions=["和风天气"]),
    )


class BriefReport(unittest.TestCase):
    def reject(self, report):
        for preview in (False, True):
            with self.subTest(preview=preview), self.assertRaises(ReportError):
                review(report, DAY, preview=preview)

    def test_exact_synthetic_fixture_and_operator_notes(self):
        report = fixture()
        for preview in (False, True):
            result = review(report, DAY, preview=preview)
            self.assertEqual(result.text, TEXT)
            self.assertIs(result.text, report["text"])
            self.assertFalse(result.missing_pv)
        del report["insights"]
        self.assertEqual(review(report, DAY).text, TEXT)

    def test_workbench_fields_never_extend_message(self):
        report = fixture()
        report.update(
            comparison={"orders": [{"id": "arbitrary"}]}, weatherHistory={"secret": "hidden"}
        )
        self.assertEqual(review(report, DAY).text, TEXT)
        for extra in (
            "天气：小雪，-4～0℃",
            "环比：较前日充电量-35.0%，收入-45.0%",
            "设备观测：11:10至11:30",
            "异常提示：分析区建议",
            "光伏发电量为零。工作台提示",
            "天气来源：和风天气",
            "天气：待更新",
        ):
            with self.subTest(extra=extra):
                self.reject(report | {"text": TEXT.replace("东区场站", "东区场站\n" + extra)})
                self.reject(report | {"text": TEXT + "\n\n" + extra})

    def test_exact_punctuation_and_note_positions(self):
        for changed in (
            TEXT + "\n",
            TEXT.replace("\n", "\r\n"),
            TEXT.replace("\n\n", "\n"),
            TEXT.replace("（样例备注甲）", ""),
            TEXT.replace("售电收入0元", "售电收入0.00元"),
            "【测试】" + TEXT,
            TEXT.replace("（", "("),
            TEXT.replace("度", "千瓦时", 1),
        ):
            with self.subTest(changed=changed):
                self.reject(fixture() | {"text": changed})

    def test_every_numeric_token_is_checked(self):
        for token in (
            "10.75",
            "3",
            "8.19",
            "6.54",
            "1.65",
            "5.6",
            "2.21",
            "9.291",
            "4",
            "5.49",
            "4.02",
            "1.47",
            "0度",
            "0元",
        ):
            with self.subTest(token=token):
                self.assertIn(token, TEXT)
                self.reject(fixture() | {"text": TEXT.replace(token, "1" + token, 1)})

    def test_integrity_even_if_text_matches_invalid_total(self):
        report = fixture()
        report["stations"][0]["totalFen"] = "820"
        report["text"] = TEXT.replace("8.19", "8.20")
        self.reject(report)
        report = fixture()
        report["stations"][0]["orderCount"] = 0
        report["text"] = TEXT.replace("3次", "0次")
        self.reject(report)

    def test_provisional_or_invalid_data_never_passes(self):
        for change in (
            dict(coverage="unknown"),
            dict(coverage="partial"),
            dict(pendingCount=1),
            dict(pendingCount=False),
            dict(amountMismatch=True),
            dict(amountMismatch=0),
            dict(energyWh="10751"),
            dict(energyWh=10750),
            dict(orderCount=3.0),
            dict(orderCount=-1),
            dict(totalFen="819.0"),
            dict(serviceFen="166"),
            dict(electricityFen="-654"),
            dict(name="其他"),
            dict(stationId="B02"),
        ):
            report = fixture()
            report["stations"][0].update(change)
            with self.subTest(change=change):
                self.reject(report)
        for change in (
            dict(ready=False),
            dict(text=TEXT.replace("日报", "日报（暂计，待核对）")),
            dict(manual=[]),
            dict(stations=[]),
            dict(date="2026-12-14"),
            dict(updatedMs=1797202800001),
            dict(revision=True),
            dict(asOfMs=0),
        ):
            self.reject(fixture() | change)

    def test_saved_and_manual_preview_revision_rules(self):
        for change in (dict(changed=True), dict(changed=True, revision=0, updatedMs=None)):
            report = fixture() | change
            with self.assertRaises(ReportError):
                review(report, DAY)
            self.assertEqual(review(report, DAY, preview=True).text, TEXT)
            self.reject(report | {"ready": False})

    def test_pending_solar_is_independent_of_measured_zero(self):
        for generation, sale, expected, missing in (
            ("", "", "光伏", True),
            ("", "0.00", "售电收入0元", True),
            ("0.000", "", "光伏发电量0度", True),
            ("", "1.1", "售电收入1.10元", True),
            ("3.040", "", "光伏发电量3.04度", True),
            ("000.000", "000.00", "光伏发电量0度，售电收入0元", False),
            ("000.001", "000.01", "光伏发电量0.001度，售电收入0.01元", False),
            ("015.100", "005.1", "光伏发电量15.1度，售电收入5.10元", False),
            (
                "999999999.999",
                "999999999.99",
                "光伏发电量999999999.999度，售电收入999999999.99元",
                False,
            ),
        ):
            with self.subTest(generation=generation, sale=sale):
                report = fixture()
                report["manual"][1].update(generationKwh=generation, saleYuan=sale)
                report["text"] = TEXT.replace("光伏发电量0度，售电收入0元", expected)
                result = review(report, DAY)
                self.assertEqual(result.text, report["text"])
                self.assertIs(result.missing_pv, missing)
                if missing:
                    self.reject(report | {"text": TEXT})

    def test_empty_solar_no_extra_newline(self):
        for omit in ((0,), (1,), (0, 1)):
            with self.subTest(stations=omit):
                report = fixture()
                lines = TEXT.split("\n")
                for index in omit:
                    report["manual"][index].update(generationKwh="", saleYuan="", solarNote="")
                    lines[7 if index == 0 else 15] = None
                report["text"] = "\n".join(line for line in lines if line is not None)
                for preview in (False, True):
                    result = review(report, DAY, preview=preview)
                    self.assertTrue(result.missing_pv)
                    self.assertNotIn("待更新", result.text)
                    self.assertNotIn("\n\n\n", result.text)
                    self.assertFalse(result.text.endswith("\n"))
                    self.assertEqual(result.text.count("\n\n"), 1)
                for stale in (
                    "",
                    "光伏",
                    "光伏发电量待更新，售电收入待更新",
                    "光伏发电量0度，售电收入0元",
                ):
                    self.reject(
                        report
                        | {"text": "\n".join(stale if line is None else line for line in lines)}
                    )

    def test_single_field_without_remarks_and_no_placeholders(self):
        for generation, sale, expected in (
            ("23.002", "", "光伏发电量23.002度"),
            ("", "0", "售电收入0元"),
        ):
            report = fixture()
            report["manual"][1].update(generationKwh=generation, saleYuan=sale, solarNote="")
            report["text"] = TEXT.rsplit("\n", 1)[0] + "\n" + expected
            result = review(report, DAY)
            self.assertTrue(result.missing_pv)
            self.assertEqual(result.text.splitlines()[-1], expected)
            self.reject(report | {"text": report["text"] + "，售电收入待更新"})
            self.reject(
                report | {"text": report["text"].replace(expected, "光伏发电量待更新，" + expected)}
            )

    def test_suppressed_fields_still_require_valid_types(self):
        for invalid in (
            dict(generationKwh=None),
            dict(saleYuan=False),
            dict(solarNote=None),
            dict(generationKwh=" "),
            dict(saleYuan=" "),
            dict(solarNote="\n"),
        ):
            report = fixture()
            report["manual"][1].update(generationKwh="", saleYuan="", solarNote="")
            report["manual"][1].update(invalid)
            report["text"] = TEXT.rsplit("\n", 1)[0]
            self.reject(report)

    def test_invalid_manual_fields(self):
        for change in (
            dict(generationKwh="0.0001"),
            dict(generationKwh="1000000000"),
            dict(generationKwh="-0"),
            dict(saleYuan="0.000"),
            dict(generationKwh=0),
            dict(saleYuan="0e4"),
            dict(saleYuan=None),
            dict(stationId="A01"),
            dict(chargingNote="另起一行\n"),
            dict(solarNote="隐形\u202e"),
            dict(solarNote="毛" * 101),
        ):
            report = fixture()
            report["manual"][1].update(change)
            with self.subTest(change=change):
                self.reject(report)

    def test_optional_hidden_only_after_verification(self):
        source = fixture()
        self.assertEqual(review(source, DAY).text, TEXT)
        for change in (
            dict(coverage="unknown"),
            dict(coverage="partial"),
            dict(pendingCount=1),
            dict(orderCount=1),
            dict(energyWh="1"),
            dict(stationId="B02"),
        ):
            report = fixture()
            report["stations"][2].update(change)
            self.reject(report)
        self.reject(source | {"stations": source["stations"][:2], "manual": source["manual"][:2]})
        for invalid in (None, False, " "):
            report = fixture()
            report["manual"][2]["chargingNote"] = invalid
            self.reject(report)

    def test_optional_zero_order_energy_and_nonzero_energy(self):
        for n, wh, fee, energy, yuan in (
            (1, "0", "0", "0", "0.00"),
            (1, "18687", "2907", "18.687", "29.07"),
        ):
            report = fixture()
            report["stations"][2].update(
                orderCount=n, energyWh=wh, totalFen=fee, electricityFen=fee
            )
            report["text"] += (
                f"\n\n南区场站\n1.充电量：{energy}度\n2.充电次数：{n}次\n"
                f"3.收入：{yuan}元\n4.电费：{yuan}元\n5.服务费：0.00元"
            )
            self.assertEqual(review(report, DAY).text, report["text"])
            self.reject(report | {"text": TEXT})

    def test_manual_entry_preserved_at_zero_orders(self):
        report = fixture()
        report["manual"][2]["saleYuan"] = "0"
        self.reject(report)
        report["text"] += (
            "\n\n南区场站\n1.充电量：0度\n2.充电次数：0次\n"
            "3.收入：0.00元\n4.电费：0.00元\n5.服务费：0.00元\n售电收入0元"
        )
        self.assertEqual(review(report, DAY).text, report["text"])

    def test_integer_precision_independent_of_decimal_context(self):
        for wh, kwh, total, yuan, count in (
            ("0", "0", "0", "0.00", 0),
            ("1", "0.001", "1", "0.01", 1),
            ("10", "0.01", "10", "0.10", 1),
            ("1000000", "1000", "100000", "1000.00", 1),
            ("9007199254740993", "9007199254740.993", "9007199254740993", "90071992547409.93", 1),
            (
                "9999999999999999999999999",
                "9999999999999999999999.999",
                "9999999999999999999999999",
                "99999999999999999999999.99",
                1,
            ),
        ):
            with self.subTest(wh=wh, total=total), localcontext() as context:
                context.prec = 3
                report = fixture()
                report["stations"][0].update(
                    energyWh=wh,
                    totalFen=total,
                    electricityFen=total,
                    serviceFen="0",
                    orderCount=count,
                )
                report["text"] = (
                    TEXT.replace("10.75", kwh)
                    .replace("3次", f"{count}次")
                    .replace("8.19", yuan)
                    .replace("6.54", yuan)
                    .replace("1.65", "0.00")
                )
                self.assertEqual(review(report, DAY).text, report["text"])


if __name__ == "__main__":
    unittest.main()
