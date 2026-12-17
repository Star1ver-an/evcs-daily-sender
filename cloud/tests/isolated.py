"""Run only via ops/test.sh, in a fresh Docker network namespace and tmpfs."""

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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
        .replace("first_day = 2026-12-15", f"first_day = {day}")
        .replace("last_day = 2026-12-17", f"last_day = {now.date() + timedelta(days=1)}")
        .replace("manual = false", "manual = true")
    )
    assert sys.argv[1:] in (["--fixed"], ["--continuous"], ["--managed"])
    controlled = sys.argv[1:] == ["--managed"]
    long_run = controlled or sys.argv[1:] == ["--continuous"]
    if long_run:
        plan = "\n".join(line for line in plan.splitlines() if not line.startswith("last_day ="))
        plan = plan.replace("continuous = false", "continuous = true")
    if controlled:
        os.environ["EVCS_MANAGED_PLAN"] = "1"
        plan = plan.replace('source = "files"', 'source = "platform"')
    (ROOT / "plan.toml").write_text(plan)
    from example import synthetic
    from settings import PLAN

    assert PLAN.manual and not PLAN.scheduled and PLAN.continuous == long_run
    assert (PLAN.source == "platform") == controlled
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
    posts, destinations, checks, check_lookups = [], [], [], []
    other_thread = "dummy456@chatroom"
    other_room = "模拟新群" + "🚗" * 48
    other_target = sha256((own + "\n" + other_thread).encode()).hexdigest()
    rooms = {thread: PLAN.room, other_thread: other_room}
    expected_thread = thread
    check_id = "ad6e0c5e-b86b-4256-a300-abac34965b1c"
    check_key = f"evcs:cloud-test:{check_id}:3:{other_target}"
    second_id = "72d43fa3-3f6a-4782-ad7c-f17a246db3d9"
    second_key = f"evcs:cloud-test:{second_id}:3:{target}"
    check_destinations = {check_key: other_thread, second_key: thread}

    def group_info(room_id):
        name = rooms[room_id]
        return dict(id=room_id, roomId=room_id, name=name, displayName=name,
                    isInGroup=True, accountId=PLAN.account)

    class FakeHub(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def emit(self, data, code=200):
            payload = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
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
            elif controlled and self.path == base + "/groups?limit=100":
                self.emit(dict(items=[group_info(thread)], nextCursor="next"))
            elif controlled and self.path == base + "/groups?limit=100&cursor=next":
                self.emit(dict(items=[group_info(other_thread)]))
            elif controlled and urlsplit(self.path).path == base + "/sends/by-idempotency-key":
                key = checks[-1]
                assert parse_qs(urlsplit(self.path).query) == {"key": [key]}
                check_lookups.append(key)
                self.emit(dict(accountId=PLAN.account, destination=check_destinations[key],
                               state="accepted", id=f"fake-check-{len(checks)}"))
            elif controlled and self.path == base + "/groups/dummy456%40chatroom":
                self.emit(group_info(other_thread))
            else:
                assert self.path == base + "/groups/dummy123%40chatroom"
                self.emit(group_info(thread))

        def do_POST(self):
            assert self.path == "/v1/accounts/" + PLAN.account + "/sends"
            assert self.headers["Authorization"] == "Bearer mock-binding"
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if controlled and self.headers["Idempotency-Key"].startswith("evcs:cloud-test:"):
                checks.append(self.headers["Idempotency-Key"])
                assert checks == list(check_destinations)[:len(checks)]
                destination = check_destinations[checks[-1]]
                assert data == dict(text="【微信日报自检】这是一条测试消息，用于确认群消息发送正常。",
                                    threadId=destination)
                self.emit(dict(accountId=PLAN.account, destination=destination,
                               state="queued", id=f"fake-check-{len(checks)}"), 202)
                return
            attempt = destinations.count(expected_thread) + 1
            suffix = f":repeat:{attempt}" if attempt > 1 else ""
            proof = target if expected_thread == thread else other_target
            assert self.headers["Idempotency-Key"] == f"evcs:daily:{earlier}:{proof}{suffix}"
            assert data == dict(text=report["text"], threadId=expected_thread)
            posts.append(attempt)
            destinations.append(expected_thread)
            self.emit(
                dict(accountId=PLAN.account, destination=expected_thread, state="accepted", id=f"fake-{len(posts)}"), 202
            )

    class FakePlatform(FakeHub):
        def do_GET(self):
            base = "/production/api/integration/"
            if self.path == base + "daily-push":
                status = json.loads(Path("/export/status.json").read_bytes())
                room = status["plan"]["groupName"]
                self.emit(dict(config={"mode": "off"}, liveAllowed=False, agent={"groupName": room},
                               cloud=dict(status, groupName=room, running=True, fresh=True)))
            else:
                assert self.path in (base + "daily-report?date=" + str(earlier),
                                     base + "daily-report?date=" + str(earlier) + "&preview=1")
                self.emit(report)

        def do_POST(self):
            raise AssertionError("read only")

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
        with ExitStack() as stack:
            def listen(port, handler):
                server = stack.enter_context(HTTPServer(("127.0.0.1", port), handler))
                threading.Thread(target=server.serve_forever, daemon=True).start()
                stack.callback(server.shutdown)

            listen(6174, FakeHub)
            if controlled:
                listen(3011, FakePlatform)
                request_uid(UID, "-c", """import sys
sys.path.insert(0, '/work/app')
from manual import base_config
import managed
assert managed.initialize(base_config()).revision == 1
""")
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
    with link.makefile('rb') as stream:
        print(stream.readline(24576).decode())
"""
            def call(payload):
                return json.loads(request_uid(1000, "-c", code, json.dumps(payload)))

            lookup = {"action": "inspect", "date": str(earlier)}
            if controlled:
                assert call(lookup)["state"] == call(frame)["state"] == "blocked"
                frame["planRevision"] = lookup["planRevision"] = 1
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
            if controlled:
                first = latest["plan"]
                assert first["revision"] == 1 and first["groupName"] == PLAN.room and not first["enabled"]
                assert first["groupNames"] == [PLAN.room]
                proposed = dict(first, enabled=True, groupName=other_room, groupNames=[other_room],
                                time=f"{(now.hour + 12) % 24:02}:15", windowMinutes=15,
                                until=str(now.date() + timedelta(days=3)))
                save = dict(action="saveCloud", plan=proposed)
                assert call(dict(save, plan=dict(proposed, groupName="模拟不存在", groupNames=["模拟不存在"]))) == {
                    "state": "blocked", "code": "not_found"}
                saved = call(save)
                assert saved["state"] == "saved" and saved["plan"] == dict(proposed, revision=2)
                assert saved["nextMs"] > stamp
                assert call(save) == {"state": "blocked", "code": "stale"}
                assert call(frame)["code"] == call(lookup)["code"] == "stale"
                enabled = observe()
                assert enabled["group"] == "verified" and enabled["scheduled"]
                assert enabled["plan"] == saved["plan"] and enabled["nextMs"] == saved["nextMs"]
                assert all(job["groupName"] == PLAN.room for job in enabled["jobs"])
                both = dict(saved["plan"], enabled=False, groupNames=[other_room, PLAN.room])
                disabled = call(dict(action="saveCloud", plan=both))
                assert disabled == dict(state="saved", nextMs=None, plan=dict(both, revision=3))
                state = observe()
                assert not state["scheduled"] and state["nextMs"] is None and state["plan"] == disabled["plan"]
                assert not checks and posts == [1, 2, 3]
                check = dict(action="testCloud", revision=3, requestId=check_id)
                assert call(dict(check, revision=2)) == {"state": "blocked", "code": "stale"}
                assert call(dict(check, text="unsupported"))["state"] == "blocked"
                assert call(dict(check, groupIndex=2))["state"] == "blocked"
                with ThreadPoolExecutor(max_workers=2) as pool:
                    replies = list(pool.map(call, [check, check]))
                assert replies == [{"state": "accepted"}] * 2
                assert call(dict(check, requestId="88318a05-d381-4e6d-ad0e-a8a177749e68")) == {
                    "state": "blocked", "code": "cooldown"}
                assert checks == check_lookups == [check_key]
                for _ in range(2):
                    assert call(dict(check, groupIndex=1, requestId=second_id)) == {"state": "accepted"}
                assert checks == check_lookups == [check_key, second_key]
                assert Path("/records/cloud-tests.sqlite").is_file() and observe()["jobs"] == state["jobs"]
                expected_thread = other_thread
                assert call(dict(lookup, planRevision=3)) == {"state": "new", "attempt": 0}
                assert call(dict(lookup, planRevision=3, groupIndex=1)) == {"state": "accepted", "attempt": 3}
                assert call(dict(frame, planRevision=3)) == {"state": "accepted"}
                history = observe()["jobs"]
                assert len(history) == 4 and sum(j["groupName"] == other_room for j in history) == 1
                expected_thread = thread
                for _ in range(2):
                    assert call(dict(frame, planRevision=3, groupIndex=1, attempt=4)) == {"state": "accepted"}
                assert call(dict(lookup, planRevision=3, groupIndex=0)) == {"state": "accepted", "attempt": 1}
                assert call(dict(lookup, planRevision=3, groupIndex=1)) == {"state": "accepted", "attempt": 4}
                assert posts == [1, 2, 3, 1, 4] and destinations == [thread] * 3 + [other_thread, thread]
                assert checks == [check_key, second_key]
                history = observe()["jobs"]
                assert len(history) == 5 and sum(j["groupName"] == PLAN.room for j in history) == 4
                print("PASS: managed socket with two saved rooms, independent history, one self-check per room")
        print(
            "PASS: fake loopback Hub, observer, read-only check, manual socket, one POST per confirmed attempt",
            sys.argv[1],
        )
    finally:
        for job in jobs:
            job.terminate()
            job.wait(timeout=5)


if __name__ == "__main__":
    run()
