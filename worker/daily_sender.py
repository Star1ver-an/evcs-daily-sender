"""Daily delivery decision. No service, account discovery or scheduled job starts on import."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re

from report_reader import ReportError

BEIJING = timezone(timedelta(hours=8))
STATIONS = (("0112003", "垚鑫"), ("0112002", "龙泉湖"))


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
    require(isinstance(value, str) and len(value) <= 100 and value == value.strip() and
            not re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]", value))
    return f"（{value}）" if value else ""


def pv(value, money=False):
    require(type(value) is str)
    if value == "":
        return "待更新"
    digits = 2 if money else 3
    require(re.fullmatch(rf"[0-9]{{1,9}}(?:\.[0-9]{{1,{digits}}})?", value))
    v = Decimal(value)
    if money:
        return f"{v:.2f}元" if v else "0元"
    return format(v.normalize(), "f") + "度"


def review(report, day):
    """Check the upstream rendering against all fields. Only the exact original can pass."""
    require(type(report) is dict and report.get("date") == day.isoformat()
            and report.get("ready") is True and report.get("changed") is False
            and type(report.get("revision")) is int and report["revision"] > 0
            and type(report.get("updatedMs")) is int and type(report.get("asOfMs")) is int
            and 0 < report["updatedMs"] <= report["asOfMs"])
    rows, manual = report.get("stations"), report.get("manual")
    require(type(rows) is list and type(manual) is list and len(rows) == len(manual) == len(STATIONS))
    blocks = []
    missing = False
    for (expected, name), s, m in zip(STATIONS, rows, manual):
        require(type(s) is dict and type(m) is dict and s.get("stationId") == m.get("stationId") == expected
                and s.get("name") == name and s.get("coverage") == "complete"
                and type(s.get("pendingCount")) is int and s["pendingCount"] == 0
                and s.get("amountMismatch") is False and type(s.get("orderCount")) is int
                and s["orderCount"] >= 0)
        wh, total, power, fee = (number(s.get(k)) for k in ("energyWh", "totalFen", "electricityFen", "serviceFen"))
        require(total == power + fee)
        missing |= m.get("generationKwh") == "" or m.get("saleYuan") == ""
        blocks.append("\n".join([
            name + "场站",
            f"1.充电量：{Decimal(wh).scaleb(-3).normalize():f}度" + note(m.get("chargingNote")),
            f"2.充电次数：{s['orderCount']}次",
            f"3.收入：{Decimal(total).scaleb(-2):.2f}元",
            f"4.电费：{Decimal(power).scaleb(-2):.2f}元",
            f"5.服务费：{Decimal(fee).scaleb(-2):.2f}元",
            "光伏发电量" + pv(m.get("generationKwh")) + "，售电收入" + pv(m.get("saleYuan"), True)
            + note(m.get("solarNote")),
        ]))
    require(report.get("text") == f"{day.month}月{day.day}日运营日报\n" + "\n\n".join(blocks))
    return Candidate(day.isoformat(), report["revision"], missing, report["text"])


def business_day(now):
    if now.utcoffset() is None:
        raise ReportError("需要带时区的时间")
    current = now.astimezone(BEIJING)
    if current.hour == 8 and current.minute >= 30:
        return current.date() - timedelta(days=1)
    return None


def tick(read, *, clock=lambda: datetime.now(BEIJING), channel=None):
    """One poll. No delivery by default. A live route must be provided separately."""
    day = business_day(clock())
    if day is None:
        return "outside_window"
    if channel is not None:
        client, journal = channel
        key = f"evcs:daily:{day.isoformat()}:{client.target_hash()}"
        # A consumed slot is never submitted again, even if the source later changes.
        if journal.read(key):
            return journal.reconcile(client, key)
    report = read(day)
    candidate = review(report, day)

    def valid():
        now = clock()
        return (business_day(now) == day
                and abs(now.timestamp() * 1000 - report["asOfMs"]) <= 120000)

    if not valid():
        return "expired"
    if channel is None:
        return "dry_run_pending_pv" if candidate.missing_pv else "dry_run_ready"
    # No implicit permission to publish incomplete PV readings.
    if candidate.missing_pv:
        return "pending_pv"
    return journal.submit_once(client, key, candidate.text, valid=valid)
