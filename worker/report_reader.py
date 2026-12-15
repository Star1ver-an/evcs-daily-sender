"""Read one workbench report through a caller-provided, temporary login session."""

from datetime import date
from http.client import HTTPException
import json
from urllib.request import build_opener, HTTPRedirectHandler, HTTPCookieProcessor, Request

URL = "https://evcs-data-console.hztgwm.com/production/api/integration/daily-report?date="
MAX_BYTES = 32 * 1024


class ReportError(ValueError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ReportError("日报返回了重复字段")
    return obj


class WorkbenchReader:
    """No login, persistent credentials, writes, arbitrary URL or redirect."""

    def __init__(self, session_jar):
        self._http = build_opener(_NoRedirect(), HTTPCookieProcessor(session_jar))

    def __call__(self, day: date):
        if type(day) is not date:
            raise ReportError("需要营业日期")
        uri = URL + day.isoformat()
        req = Request(uri, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        try:
            with self._http.open(req, timeout=18) as res:
                if (res.status != 200 or res.url != uri or res.headers.get_content_type() != "application/json"
                        or "no-store" not in res.headers.get("Cache-Control", "").lower()):
                    raise ReportError("工作台响应不符合要求")
                raw = res.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ReportError("日报超长")
            report = json.loads(raw.decode("utf-8"), object_pairs_hook=_fields)
            if type(report) is not dict:
                raise ReportError("日报结构不符")
            return report
        except (OSError, HTTPException, ValueError, RecursionError):
            raise ReportError("读取正式日报失败，请检查会话或服务状态") from None
