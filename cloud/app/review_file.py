"""Interactive confirmation for a file source. This client has no WeChat token."""

import json
import socket
import sys
import time
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from daily_sender import review
from settings import BEIJING, PLAN
from trial_source import private_json


def main(day):
    if PLAN.source != "files" or day >= datetime.now(BEIJING).date():
        sys.exit("仅支持本地文件和已结束的营业日")
    report = private_json(Path("/input") / (day.isoformat() + ".json"), 32768)
    candidate = review(report, day, preview=True)
    expires = int(time.time() * 1000) + 300000
    print(f"营业日 {day}   接收群「{PLAN.room}」\n\n{candidate.text}\n")
    if not PLAN.manual or "example" in report:
        print("预览结束，当前禁止实发。")
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("仅允许交互式确认")
    if input("群内所有人可见。确定实发请输入 发送 并回车，其他输入取消 > ") != "发送":
        print("已取消")
        return
    frame = dict(date=str(day), hash=sha256(candidate.text.encode()).hexdigest(), expires=expires)
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(80)
        conn.connect("/bridge/manual.sock")
        conn.sendall(json.dumps(frame).encode() + b"\n")
        conn.shutdown(socket.SHUT_WR)
        with conn.makefile("rb") as f:
            state = json.loads(f.readline(256))["state"]
    if state not in (
        "accepted",
        "failed",
        "blocked",
        "changed",
        "uncertain",
        "reserved",
        "pending",
    ):
        sys.exit("未知状态，请核对原记录")
    print(state)
    return int(state != "accepted")


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            sys.exit("请指定 YYYY-MM-DD")
        raise SystemExit(main(date.fromisoformat(sys.argv[1])))
    except Exception as exc:
        sys.exit(f"操作未确认（{type(exc).__name__}），请先检查输入、监控和原有回执。")
