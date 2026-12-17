"""Daily delivery decision. No service, account discovery or scheduled job starts on import."""

import re
from dataclasses import dataclass, field
from datetime import timedelta

from settings import BEIJING, PLAN

STATIONS = PLAN.stations


class ReportError(ValueError):
    pass


@dataclass(frozen=True)
class Candidate:
    day: str
    revision: int
    missing_pv: bool
    text: str = field(repr=False)


def require(condition):
    if not condition:
        raise ReportError("营业日、版本、充电数据或日报正文未通过核对")


def number(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{1,25}", value))
    return int(value)


def note(value):
    # Platform stores trimmed, single-line manual annotations. JS measures UTF-16 units.
    require(
        type(value) is str
        and len(value) <= 100
        and value == value.strip()
        and not re.search(
            r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ud800-\udfff\ufeff]",
            value,
        )
        and len(value.encode("utf-16-le")) <= 200
    )
    return f"（{value}）" if value else ""


def energy(wh):
    # Wh to kWh, without binary floating point or decimal-context rounding.
    whole, remainder = divmod(wh, 1000)
    return f"{whole}.{remainder:03d}".rstrip("0").rstrip(".")


def amount(fen):
    whole, remainder = divmod(fen, 100)
    return f"{whole}.{remainder:02d}"


def pv(value, money=False):
    require(type(value) is str)
    if value == "":
        return ""
    digits = 2 if money else 3
    require(re.fullmatch(rf"[0-9]{{1,9}}(?:\.[0-9]{{1,{digits}}})?", value))
    whole, _, fraction = value.partition(".")
    units = int(whole + fraction.ljust(digits, "0"))
    if money:
        return amount(units) + "元" if units else "0元"
    return energy(units) + "度"


def solar_lines(manual):
    generation = pv(manual.get("generationKwh"))
    sale = pv(manual.get("saleYuan"), True)
    remark = note(manual.get("solarNote"))
    parts = []
    if generation:
        parts.append("光伏发电量" + generation)
    if sale:
        parts.append("售电收入" + sale)
    if parts:
        return ["，".join(parts) + remark]
    return ["光伏" + remark] if remark else []


def review(report, day, *, preview=False):
    """Rebuild the brief report from ledger and manual values, then accept only an exact match."""
    require(
        type(report) is dict
        and report.get("date") == day.isoformat()
        and report.get("ready") is True
        and type(report.get("changed")) is bool
        and (preview is True or report["changed"] is False)
        and type(report.get("revision")) is int
        and type(report.get("asOfMs")) is int
        and report["asOfMs"] > 0
        and (
            (
                report["revision"] > 0
                and type(report.get("updatedMs")) is int
                and 0 < report["updatedMs"] <= report["asOfMs"]
            )
            or (preview is True and report["revision"] == 0 and report.get("updatedMs") is None)
        )
    )
    rows, manual = report.get("stations"), report.get("manual")
    require(
        type(rows) is list and type(manual) is list and len(rows) == len(manual) == len(STATIONS)
    )
    blocks = []
    missing = False
    # Analysis and weather metadata are for the workbench. None may extend or modify this body.
    for (expected, name), s, m in zip(STATIONS, rows, manual):
        require(
            type(s) is dict
            and type(m) is dict
            and s.get("stationId") == m.get("stationId") == expected
            and s.get("name") == name
            and s.get("coverage") == "complete"
            and type(s.get("pendingCount")) is int
            and s["pendingCount"] == 0
            and s.get("amountMismatch") is False
            and type(s.get("orderCount")) is int
            and 0 <= s["orderCount"] <= 2**53 - 1
        )
        wh, total, power, fee = (
            number(s.get(k)) for k in ("energyWh", "totalFen", "electricityFen", "serviceFen")
        )
        require(total == power + fee and (s["orderCount"] > 0 or wh == total == 0))
        charging_note = note(m.get("chargingNote"))
        solar = solar_lines(m)
        # Suppress only an explicitly optional, verified empty site. Missing or invalid rows fail review above.
        if expected in PLAN.optional and not s["orderCount"] and not charging_note and not solar:
            continue
        missing |= m.get("generationKwh") == "" or m.get("saleYuan") == ""
        blocks.append(
            "\n".join(
                [
                    name + "场站",
                    f"1.充电量：{energy(wh)}度" + charging_note,
                    f"2.充电次数：{s['orderCount']}次",
                    f"3.收入：{amount(total)}元",
                    f"4.电费：{amount(power)}元",
                    f"5.服务费：{amount(fee)}元",
                    *solar,
                ]
            )
        )
    require(
        blocks
        and type(report.get("text")) is str
        and len(report["text"]) <= 4096
        and report["text"] == f"{day.month}月{day.day}日运营日报\n" + "\n\n".join(blocks)
    )
    return Candidate(day.isoformat(), report["revision"], missing, report["text"])


def business_day(now):
    if now.utcoffset() is None:
        raise ReportError("需要带时区的时间")
    current = now.astimezone(BEIJING)
    if current.hour == 7 and current.minute < 30:
        return current.date() - timedelta(days=1)
    return None
