"""Shared delivery plan shared by the sender, bridge, observer and bootstrap."""

import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

BEIJING = timezone(timedelta(hours=8))


def require(value):
    if not value:
        raise ValueError("请检查 plan.toml 的名称、开关、营业日范围和站点列表")


def label(value):
    require(
        type(value) is str
        and 0 < len(value) <= 100
        and value == value.strip()
        and value.isprintable()
    )
    return value


def cutoff(day):
    return datetime.combine(day + timedelta(days=1), time(7, 30), BEIJING)


@dataclass(frozen=True)
class Plan:
    account: str
    room: str
    first_day: date
    last_day: date | None
    scheduled: bool
    manual: bool
    source: str
    stations: tuple[tuple[str, str], ...]
    optional: frozenset[str]

    @property
    def continuous(self):
        return self.last_day is None

    def covers(self, day):
        return (
            day is not None and self.first_day <= day and (self.continuous or day <= self.last_day)
        )

    def recent(self, today):
        # Bound the status projection, never the lifetime of an active schedule.
        last = today - timedelta(days=1)
        if self.last_day is not None:
            last = min(self.last_day, last)
        count = min(90, (last - self.first_day).days + 1)
        return tuple(last - timedelta(days=i) for i in reversed(range(count)))

    @property
    def days(self):
        # Compatibility for short fixed-plan fixtures. Schedulers use covers() and recent().
        return self.recent(self.last_day + timedelta(days=1)) if self.last_day else ()

    def accepts_expiry(self, expiry, now):
        if type(expiry) is not int:
            return False
        return (
            now.timestamp() < expiry <= now.timestamp() + 31 * 86400
            if self.continuous
            else expiry == self.expiry
        )

    @property
    def start(self):
        return datetime.combine(self.first_day, time.min, BEIJING)

    @property
    def end(self):
        return None if self.continuous else cutoff(self.last_day)

    @property
    def expiry(self):
        # Allow receipt/status checks beyond the last send window. Seconds, not ms.
        return None if self.continuous else int((self.end + timedelta(minutes=105)).timestamp())


def parse(cfg):
    continuous = cfg.get("continuous", False)
    require(type(continuous) is bool)
    fields = {"account", "room", "first_day", "scheduled", "manual", "source", "stations"}
    if not continuous:
        fields.add("last_day")
    require(set(cfg) - {"continuous"} == fields)
    require(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", label(cfg["account"])))
    require(type(cfg["scheduled"]) is bool and type(cfg["manual"]) is bool)
    require(cfg["source"] in ("files", "platform"))
    first, last = cfg["first_day"], cfg.get("last_day")
    require(type(first) is date and first < date.max)
    require(continuous or (type(last) is date and first <= last < date.max))
    rows = cfg["stations"]
    require(type(rows) is list and 1 <= len(rows) <= 32)
    for s in rows:
        require(
            type(s) is dict
            and set(s) == {"id", "name", "omit_if_empty"}
            and type(s["omit_if_empty"]) is bool
        )
    stations = tuple((label(s["id"]), label(s["name"])) for s in rows)
    require(all(len(set(c)) == len(rows) for c in zip(*stations)))
    optional = frozenset(s["id"] for s in rows if s["omit_if_empty"])
    return Plan(
        cfg["account"],
        label(cfg["room"]),
        first,
        last,
        cfg["scheduled"],
        cfg["manual"],
        cfg["source"],
        stations,
        optional,
    )


def load(path):
    with path.open("rb") as src:
        return parse(tomllib.load(src))


PLAN = load(Path(__file__).resolve().parents[1] / "plan.toml")
