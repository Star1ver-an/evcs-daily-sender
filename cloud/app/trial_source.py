"""Read a closed business day's report from the on-host EVCS production service."""

import json
import stat
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from settings import PLAN
import managed

_BASE = "/production/api/integration/"
_BEIJING = timezone(timedelta(hours=8))
_GROUP = PLAN.room


class TrialSourceError(RuntimeError):
    """A safe failure reason that never contains platform response data."""


def _unique_fields(pairs):
    data = {}
    for field, value in pairs:
        if field in data:
            raise TrialSourceError("ambiguous platform response")
        data[field] = value
    return data


def _get(path: str, limit: int) -> dict:
    # HTTPConnection talks directly to loopback, without a proxy, cookies or redirects.
    try:
        with closing(HTTPConnection("127.0.0.1", 3011, timeout=8)) as conn:
            conn.request(
                "GET",
                path,
                headers={
                    "Accept": "application/json",
                    "Cache-Control": "no-cache",
                    "Connection": "close",
                },
            )
            with conn.getresponse() as response:
                if (
                    response.status != 200
                    or response.headers.get_content_type() != "application/json"
                    or "no-store" not in response.headers.get("Cache-Control", "").lower()
                    or (response.length is not None and response.length > limit)
                ):
                    raise TrialSourceError("unexpected platform response")
                raw = response.read(limit + 1)
                if len(raw) > limit or response.length not in (None, 0):
                    raise TrialSourceError("invalid platform response length")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (OSError, HTTPException, ValueError, OverflowError, RecursionError):
        raise TrialSourceError("platform read failed") from None
    if type(value) is not dict:
        raise TrialSourceError("invalid platform response")
    return value


def read_snapshot(day: date, *, preview=False) -> dict:
    """Check the trial's platform interlock, then return the full snapshot for review."""
    if type(day) is not date or day >= datetime.now(_BEIJING).date():
        raise TrialSourceError("expected a closed business day")
    if PLAN.source == "files":
        return local_snapshot(day)
    overview = _get(_BASE + "daily-push", 512 * 1024)
    cloud = overview.get("cloud")
    config, agent = overview.get("config"), overview.get("agent")
    group = _GROUP
    if managed.enabled():
        control = managed.load(private_json(Path('/run/secrets/binding.json'), 16384))
        if type(cloud) is not dict or cloud.get('plan') != control.public():
            raise TrialSourceError('cloud plan not synchronized')
        group = control.group_name
    if (
        type(config) is not dict
        or config.get("mode") != "off"
        or overview.get("liveAllowed") is not False
        or (not managed.enabled() and (config.get("time") != "07:00" or config.get("groupName") != _GROUP))
        or type(agent) is not dict
        or agent.get("groupName") != group
        or type(cloud) is not dict
        or cloud.get("groupName") != group
        or cloud.get("running") is not True
        or cloud.get("fresh") is not True
        or cloud.get("wechat") != "online"
        or cloud.get("group") != "verified"
    ):
        raise TrialSourceError("trial not permitted by current platform settings")
    requested = day.isoformat()
    report = _get(
        _BASE + "daily-report?date=" + requested + ("&preview=1" if preview else ""), 32 * 1024
    )
    if report.get("date") != requested or "example" in report:
        raise TrialSourceError("report business day mismatch")
    return report


def private_json(path, limit):
    meta = path.lstat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_size > limit:
        raise TrialSourceError("invalid local document")
    with path.open("rb") as src:
        data = src.read(limit + 1)
    result = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    if len(data) > limit or type(result) is not dict:
        raise TrialSourceError("invalid local document")
    return result


def local_snapshot(day):
    """For an independent installation without the EVCS REST service."""
    try:
        binding = private_json(Path("/run/secrets/binding.json"), 16384)
        status = private_json(Path("/export/status.json"), 512 * 1024)
        now = int(time.time() * 1000)
        if (
            binding["name"] != PLAN.room
            or binding["account"] != PLAN.account
            or binding["target"] != status["targetHash"]
            or status["schema"] != 1
            or status["wechat"] != "online"
            or status["group"] != "verified"
            or not all(
                type(status[k]) is int and 0 <= now - status[k] <= 150000
                for k in ("sampledMs", "lastTickMs")
            )
            or any(
                a["code"] in ("ledger", "worker", "probe", "collector", "error")
                and a["recoveredMs"] is None
                for a in status["alerts"]
            )
        ):
            raise TrialSourceError("local observer not ready")
        report = private_json(Path("/input") / (day.isoformat() + ".json"), 32 * 1024)
        if report["date"] != day.isoformat() or "example" in report:
            raise TrialSourceError("a verified business snapshot is required")
        return report
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        raise TrialSourceError("local snapshot unavailable") from None
