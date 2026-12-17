"""Render a synthetic platform contract for local inspection only."""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from daily_sender import BEIJING, STATIONS, review


def synthetic(day, stamp):
    rows = [
        dict(
            stationId=i,
            name=n,
            coverage="complete",
            pendingCount=0,
            orderCount=1,
            amountMismatch=False,
            energyWh="1000",
            totalFen="100",
            electricityFen="80",
            serviceFen="20",
        )
        for i, n in STATIONS
    ]
    manual = [
        dict(stationId=i, generationKwh="0", saleYuan="0", chargingNote="模拟数据", solarNote="")
        for i, _ in STATIONS
    ]
    block = "场站\n1.充电量：1度（模拟数据）\n2.充电次数：1次\n3.收入：1.00元\n4.电费：0.80元\n5.服务费：0.20元\n光伏发电量0度，售电收入0元"
    text = f"{day.month}月{day.day}日运营日报\n" + "\n\n".join(n + block for _, n in STATIONS)
    return dict(
        date=day.isoformat(),
        ready=True,
        changed=False,
        revision=1,
        updatedMs=stamp,
        asOfMs=stamp,
        stations=rows,
        manual=manual,
        text=text,
    )


if __name__ == "__main__":
    now = datetime.now(BEIJING)
    day = now.date() - timedelta(days=1)
    doc = synthetic(day, int(now.timestamp() * 1000))
    review(doc, day)
    print(json.dumps(dict(doc, example=True), ensure_ascii=False, indent=2))
