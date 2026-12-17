"""Import exactly one independently verified snapshot from stdin, without changing its timestamp."""

import json
import os
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

CLOUD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLOUD / "app"))
from daily_sender import review
from settings import BEIJING, PLAN
from trial_source import _unique_fields


def publish(raw, day, now, directory):
    if PLAN.source != "files" or len(raw) > 32768 or day >= now.date():
        raise ValueError("invalid file, date or mode")
    report = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    review(report, day)
    if "example" in report or abs(now.timestamp() * 1000 - report["asOfMs"]) > 90000:
        raise ValueError("stale or sample")
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".publish-", delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(raw)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.fchown(tmp.fileno(), 24362, 1000)
            os.fchmod(tmp.fileno(), 0o640)
            tmp.close()
            os.replace(temp, directory / (day.isoformat() + ".json"))
        finally:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    if len(sys.argv) != 2 or os.geteuid() != 0:
        sys.exit("请用 root 执行 python3 -B ops/publish.py YYYY-MM-DD < 已核验快照")
    try:
        publish(
            sys.stdin.buffer.read(32769),
            date.fromisoformat(sys.argv[1]),
            datetime.now(BEIJING),
            CLOUD / "runtime/input",
        )
        print("已发布到本机输入目录。如已授权定时发送，窗口内会自动读取。")
    except Exception as exc:
        sys.exit(f"拒绝导入（{type(exc).__name__}）。请核对日期、时效、字段、正文、模式和目录。")
