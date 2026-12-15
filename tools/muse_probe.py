"""Offline-first preflight for a candidate Linux or Windows sender host.

This tool never calls wx, loads worker settings, starts a service, or submits
a message. A successful check does not establish uninterrupted availability.
"""

import argparse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import stat
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, getproxies


ENDPOINT = "https://evcs-data-console.hztgwm.com/daily-sender/v1"
MARKER = ".evcs-daily-persistence-v1"
BEIJING = timezone(timedelta(hours=8))


def local_info():
    os_name, machine = platform.system(), platform.machine().lower()
    linux = os_name == "Linux"
    libc, version = platform.libc_ver() if linux else ("", "")
    now = datetime.now(timezone.utc)
    problems = []
    if sys.version_info < (3, 11):
        problems.append("python_3_11_required")
    if os_name not in ("Linux", "Windows"):
        problems.append("os_not_checked_for_this_worker")
    if machine not in ("x86_64", "amd64", "aarch64", "arm64"):
        problems.append("unknown_wx_architecture")
    if linux:
        parts = re.match(r"^(\d+)\.(\d+)", version)
        if libc != "glibc" or not parts or tuple(map(int, parts.groups())) < (2, 36):
            problems.append("native_wx_requires_glibc_2_36")
    wx = bool(shutil.which("wx"))
    local = os.environ.get("LOCALAPPDATA")
    desktop_wx = bool(os_name == "Windows" and local and (Path(local) / "AgentWechat" / "wx.exe").is_file())
    if not (wx or desktop_wx):
        problems.append("wx_not_found")
    return {
        "os": os_name, "machine": machine, "python": platform.python_version(),
        "glibc": version if libc == "glibc" else None, "wx_on_path": wx, "wx_found": wx or desktop_wx,
        "scheduler_hints": {
            "systemctl": linux and bool(shutil.which("systemctl")),
            "systemd_runtime": linux and Path("/run/systemd/system").is_dir(),
            "crontab": linux and bool(shutil.which("crontab")),
            "schtasks": os_name == "Windows" and bool(shutil.which("schtasks.exe")),
        },
        "utc": now.isoformat(timespec="seconds"), "beijing": now.astimezone(BEIJING).isoformat(timespec="seconds"),
        "problems": problems,
    }


def is_link(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def check_marker(directory, expected):
    """Create exclusively or verify a previously returned ID. Never replace or remove a file."""
    folder = Path(directory).absolute()
    if ".." in folder.parts:
        return {"status": "unsafe_directory"}
    for part in (*reversed(folder.parents), folder):
        st = part.lstat()
        if is_link(st) or not stat.S_ISDIR(st.st_mode):
            return {"status": "unsafe_directory"}
    path = folder / MARKER
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if expected is None:
        identifier = secrets.token_hex(16)
        try:
            fd = os.open(path, flags | os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return {"status": "already_exists"}
        with os.fdopen(fd, "wb") as f:
            f.write(identifier.encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
        return {"status": "created", "id": identifier}
    st = path.lstat()
    if is_link(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != 32:
        return {"status": "unsafe_marker"}
    fd = os.open(path, flags | os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as f:
        if not os.path.samestat(st, os.fstat(fd)):
            return {"status": "unsafe_marker"}
        equal = secrets.compare_digest(f.read(33), expected.encode("ascii"))
    return {"status": "matched" if equal else "mismatch"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def network_check():
    """Only an anonymous empty POST. No login, cookies, proxy credentials or redirects."""
    try:
        proxy = getproxies().get("https")
        if proxy:
            parsed = urlsplit(proxy if "://" in proxy else "http://" + proxy)
            if (parsed.username is not None or parsed.password is not None or not parsed.hostname
                    or parsed.hostname not in ("localhost", "127.0.0.1", "::1") or not parsed.port
                    or parsed.scheme != "http" or parsed.path not in ("", "/")
                    or parsed.query or parsed.fragment):
                return {"status": "unsupported_proxy"}
        handler = ProxyHandler({"https": proxy} if proxy else {})
        opener = build_opener(handler, NoRedirect())
        req = Request(ENDPOINT, method="POST", data=b"", headers={"Content-Type": "application/json"})
        try:
            res = opener.open(req, timeout=12)
        except HTTPError as error:
            res = error
        with res:
            code = res.getcode()
            status = "expected_401" if code == 401 else "redirect_blocked" if 300 <= code < 400 else "unexpected_http"
            result = {"status": status, "http": code}
            try:
                remote = parsedate_to_datetime(res.headers.get("Date", ""))
                skew = round((datetime.now(timezone.utc) - remote).total_seconds())
                result["http_date_skew_s"] = skew
                if code == 401 and abs(skew) > 120:
                    result["status"] = "clock_skew"
            except (ValueError, TypeError, OverflowError):
                pass
            return result
    except (OSError, ValueError, HTTPException):
        return {"status": "connection_failed"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", action="store_true", help="send one anonymous, empty HTTPS POST to the worker endpoint")
    parser.add_argument("--marker-dir", type=Path, help="existing private directory for an exclusive persistence marker")
    parser.add_argument("--expect-marker", help="read and verify a marker ID instead of creating it")
    args = parser.parse_args(argv)
    if args.expect_marker is not None and (not args.marker_dir or not re.fullmatch("[0-9a-f]{32}", args.expect_marker)):
        parser.error("--expect-marker requires --marker-dir and 32 lowercase hex characters")
    result = local_info()
    marker = {"status": "not_requested"}
    if args.marker_dir:
        try:
            marker = check_marker(args.marker_dir, args.expect_marker)
        except OSError:
            marker = {"status": "missing_or_inaccessible"}
        if marker["status"] not in ("created", "matched"):
            result["problems"].append("marker_check_failed")
    network = network_check() if args.network else {"status": "not_requested"}
    if args.network and network["status"] != "expected_401":
        result["problems"].append("network_check_failed")
    result.update(marker=marker, network=network, uptime_verified=False, ok=not result["problems"])
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
