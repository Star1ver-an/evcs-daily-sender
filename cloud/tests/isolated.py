"""Run only via ops/test.sh, in a fresh Docker network namespace and tmpfs."""

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path("/work")
UID = 24362


def protect():
    # Refuse to touch an existing installation, even if called by mistake.
    assert sys.flags.optimize == 0 and os.getuid() == 0 and Path("/.dockerenv").exists()
    assert os.listdir("/sys/class/net") == ["lo"]
    for path in ("/run/secrets", "/work", "/records", "/export", "/bridge", "/input"):
        assert any(
            line.split()[1:3] == [path, "tmpfs"]
            for line in Path("/proc/mounts").read_text().splitlines()
        )
        assert not os.listdir(path)


def request_uid(uid, *cmd, wait=True):
    argv = ["python", "-IBu", *cmd]
    options = dict(user=uid, group=uid, extra_groups=[])
    if wait:
        return subprocess.check_output(argv, timeout=10, **options).decode()
    return subprocess.Popen(argv, **options)


def run():
    protect()
    # Copy only trusted, read-only application sources, so __file__ resolves inside tmpfs.
    import shutil

    shutil.copytree("/app", ROOT / "app")
    sys.path.insert(0, str(ROOT / "app"))
    now = datetime.now(timezone(timedelta(hours=8)))
    day = now.date() - timedelta(days=1)
    earlier = day - timedelta(days=2)
    plan = (
        Path("/plan.toml")
        .read_text()
        .replace("2026-12-15", str(day))
        .replace("2026-12-17", str(now.date() + timedelta(days=1)))
        .replace("manual = false", "manual = true")
    )
    long_run = sys.argv[1:] == ["--continuous"]
    if long_run:
        plan = "\n".join(line for line in plan.splitlines() if not line.startswith("last_day ="))
        plan = plan.replace("continuous = false", "continuous = true")
    (ROOT / "plan.toml").write_text(plan)
    from example import synthetic
    from settings import PLAN

    assert PLAN.manual and not PLAN.scheduled and PLAN.continuous == long_run
    expiry = int(now.timestamp()) + 30 * 86400 if long_run else PLAN.expiry
    for folder in ["/records", "/export", "/bridge", "/input"]:
        os.chown(folder, UID, 1000)
        os.chmod(folder, 0o2750)
    own, thread = "mock-self", "dummy123@chatroom"
    target = sha256((own + "\n" + thread).encode()).hexdigest()
    for role in ("binding", "reader"):
        doc = dict(
            token="mock-" + role,
            account=PLAN.account,
            thread=thread,
            name=PLAN.room,
            target=target,
            own=own,
            expiry=expiry,
        )
        p = Path("/run/secrets") / (role + ".json")
        p.write_text(json.dumps(doc))
        os.chown(p, UID, UID)
        p.chmod(0o400)
    stamp = int(time.time() * 1000)
    report = synthetic(earlier, stamp)
    (Path("/input") / (str(earlier) + ".json")).write_text(json.dumps(report))
    posts = []

    class FakeHub(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def emit(self, data, code=200):
            payload = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            base = "/v1/accounts/" + PLAN.account
            assert self.headers["Authorization"] in ("Bearer mock-reader", "Bearer mock-binding")
            if self.path == base:
                self.emit(
                    dict(
                        id=PLAN.account,
                        ownUsername=own,
                        connection="online",
                        authenticated=True,
                        incomingTransport="native_push",
                        profileRecoveryPending=False,
                    )
                )
            else:
                assert self.path == base + "/groups/dummy123%40chatroom"
                self.emit(
                    dict(
                        id=thread,
                        roomId=thread,
                        name=PLAN.room,
                        displayName=PLAN.room,
                        isInGroup=True,
                    )
                )

        def do_POST(self):
            assert self.path == "/v1/accounts/" + PLAN.account + "/sends"
            assert self.headers["Authorization"] == "Bearer mock-binding"
            attempt = len(posts) + 1
            suffix = f":repeat:{attempt}" if attempt > 1 else ""
            assert self.headers["Idempotency-Key"] == f"evcs:daily:{earlier}:{target}{suffix}"
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert data == dict(text=report["text"], threadId=thread)
            posts.append(attempt)
            self.emit(
                dict(accountId=PLAN.account, destination=thread, state="accepted", id=f"fake-{attempt}"), 202
            )

    def probe(script, *args):
        return json.loads(request_uid(UID, "/work/app/" + script + ".py", *args))

    def observe():
        request_uid(UID, "/work/app/observer.py", "--once")
        return json.loads(Path("/export/status.json").read_bytes())

    def wait_for(path):
        for _ in range(100):
            if Path(path).exists():
                return
            time.sleep(0.05)
        raise AssertionError("missing runtime file " + path)

    jobs = []
    try:
        with HTTPServer(("127.0.0.1", 6174), FakeHub) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            jobs.append(request_uid(UID, "/work/app/run_trial.py", "serve", wait=False))
            wait_for("/records/outbox.sqlite")
            for _ in range(20):
                status = observe()
                if status["lastTickMs"] and not any(
                    a["recoveredMs"] is None for a in status["alerts"]
                ):
                    break
                time.sleep(0.05)
            assert status["group"] == "verified" and status["wechat"] == "online"
            assert probe("run_trial", "check", str(earlier))["trial_send"] is False
            assert not posts
            if long_run:
                assert status["tokenExpiryMs"] == expiry * 1000
                assert status["continuous"] and status["manual"] and not status["scheduled"]
                assert probe("run_trial", "status")["phase"] == "continuous"
            jobs.append(request_uid(UID, "/work/app/manual.py", "serve", wait=False))
            wait_for("/bridge/manual.sock")
            frame = dict(
                date=str(earlier),
                hash=sha256(report["text"].encode()).hexdigest(),
                expires=stamp + 300000,
            )
            code = """import socket,sys
with socket.socket(socket.AF_UNIX) as link:
    link.connect('/bridge/manual.sock')
    link.sendall(sys.argv[1].encode()+b'\\n')
    link.shutdown(socket.SHUT_WR)
    print(link.recv(512).decode())
"""
            def call(payload):
                return json.loads(request_uid(1000, "-c", code, json.dumps(payload)))

            lookup = {"action": "inspect", "date": str(earlier)}
            if long_run:
                assert call(lookup) == {"state": "new", "attempt": 0} and not posts
            for _ in range(2):
                assert call(frame) == {"state": "accepted"}
            assert posts == [1]
            assert observe()["jobs"][0]["state"] == "accepted"
            if long_run:
                for attempt in (2, 3):
                    assert call(lookup) == {"state": "accepted", "attempt": attempt - 1}
                    assert len(posts) == attempt - 1
                    for _ in range(2):
                        assert call(frame | {"attempt": attempt}) == {"state": "accepted"}
                    assert len(posts) == attempt
                assert call(lookup) == {"state": "accepted", "attempt": 3}
                assert call(frame | {"attempt": 5}) == {"state": "blocked"}
                assert posts == [1, 2, 3]
                latest = observe()
                assert sorted(j.get("attempt", 1) for j in latest["jobs"]) == [1, 2, 3]
                assert all(j["state"] == "accepted" for j in latest["jobs"])
            server.shutdown()
        print(
            "PASS: fake loopback Hub, observer, read-only check, manual socket, one POST per confirmed attempt",
            ("continuous" if long_run else "fixed"),
        )
    finally:
        for job in jobs:
            job.terminate()
            job.wait(timeout=5)


if __name__ == "__main__":
    run()
