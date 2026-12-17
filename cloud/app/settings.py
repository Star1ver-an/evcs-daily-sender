"""One finite plan shared by the sender, bridge, observer and bootstrap."""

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
    days: tuple[date, ...]
    scheduled: bool
    manual: bool
    source: str
    stations: tuple[tuple[str, str], ...]
    optional: frozenset[str]

    @property
    def start(self):
        return datetime.combine(self.days[0], time.min, BEIJING)

    @property
    def end(self):
        return cutoff(self.days[-1])

    @property
    def expiry(self):
        # Allow receipt/status checks beyond the last send window. Seconds, not ms.
        return int((self.end + timedelta(minutes=105)).timestamp())


def parse(cfg):
    require(
        set(cfg)
        == {"account", "room", "first_day", "last_day", "scheduled", "manual", "source", "stations"}
    )
    require(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", label(cfg["account"])))
    require(type(cfg["scheduled"]) is bool and type(cfg["manual"]) is bool)
    require(cfg["source"] in ("files", "platform"))
    first, last = cfg["first_day"], cfg["last_day"]
    require(type(first) is type(last) is date and first <= last < date.max)
    count = (last - first).days + 1
    require(count <= 90)  # bounded by the 100-row status projection
    days = tuple(first + timedelta(days=i) for i in range(count))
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
        days,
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
