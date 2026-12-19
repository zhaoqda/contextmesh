"""Kill disposable client/server processes and delay an actual MCP response after commit."""
import argparse
import asyncio
import json
import os
import socket
import sys
import tempfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
import uvicorn
from mcp.shared.exceptions import McpError

from contextmesh import build_app, connect, grant, initialize
from contextmesh_review.client import call, session

from .delivery import require, snapshot
from .login_contract import register_login
from .relay import PILOT, PUBLIC, QUERY, ROLES, scripted


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def persist(path, state):
    staging = path.with_suffix(".new")
    with staging.open("w", encoding="utf-8") as file:
        json.dump(state, file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(staging, path)


async def serve(folder):
    db = folder / "login.sqlite3"
    service = build_app(db, register_tools=register_login)

    async def delay(scope, receive, send):
        async def forward(message):
            if (message["type"] == "http.response.start" and (folder / "armed").exists()
                    and snapshot(db)):
                # First response after the transaction is visible to another connection.
                (folder / "armed").rename(folder / "delayed")
                await asyncio.sleep(8)
            await send(message)
        await service(scope, receive, forward)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(delay, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("MCP startup failed")
            await asyncio.sleep(.025)
        emit({"url": f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"})
        await task


async def read_snapshot(client, state):
    # The reader owns the cursor. Scanning a page never acknowledges it.
    snap = await call(client, "handoff_context", **QUERY, include_history=False)
    require((snap["project"], snap["member"]) == (state["project"], state["role"]), "wrong identity")
    pos = state["cursor"]
    events, sizes = [], []
    while pos < snap["cursor"]:
        page = await call(client, "context_changes", after=pos)
        batch = [e for e in page["events"] if e["seq"] <= snap["cursor"]]
        require(batch and [e["seq"] for e in batch] == list(range(pos + 1, pos + len(batch) + 1)),
                "missing or repeated change")
        events.extend(batch)
        sizes.append(len(batch))
        pos = batch[-1]["seq"]
    versions = state["refs"] | {e["decision_id"]: "D" + str(e["seq"]) for e in events if e["topic"] == QUERY["topic"]}
    refs = {r["audience"]: {"decision_id": r["id"], "version": versions[r["id"]]} for r in snap["rules"]}
    require(set(refs) == set(QUERY["audiences"]), "missing active audience")
    answer = scripted(state["role"], [(r["audience"], versions[r["id"]], r["decision"]) for r in snap["rules"]])
    return {"saved": state["cursor"], "read": pos, "pages": sizes, "refs": refs,
            "artifact": {a: refs[a] | row for a, row in answer.items()}}


async def worker(folder, role):
    path = folder / role
    state = json.loads(path.read_text(encoding="utf-8"))
    init = json.loads(input())
    async with session(init["url"], init["key"]) as client:
        emit({"role": role, "cursor": state["cursor"], "pending": state.get("pending", {}).get("request_id")})
        last = None
        while True:
            cmd = json.loads(await asyncio.to_thread(input))
            if cmd["op"] == "read":
                last = await read_snapshot(client, state)
                emit(last)
            elif cmd["op"] == "stage":
                require(role == "dev" and "pending" not in state and last is not None, "not ready to stage")
                state["pending"] = {"request_id": cmd["request_id"], "payload": {
                    "project": "Login", "expected_versions": last["refs"], "dev": last["artifact"], "qa": cmd["qa"]}}
                state["read"] = last["read"]
                persist(path, state)
                emit({"staged": cmd["request_id"], "cursor": state["cursor"]})
            elif cmd["op"] == "submit":
                req = state["pending"]
                try:
                    response = await client.call_tool("apply_login", req, read_timeout_seconds=timedelta(seconds=1))
                except McpError as exc:
                    if exc.error.code != 408:
                        raise
                    emit({"timeout": 408, "cursor": state["cursor"], "id": req["request_id"]})
                    continue
                data = response.structuredContent
                if not response.isError:
                    require(data["versions"] == req["payload"]["expected_versions"], "wrong receipt")
                    state["cursor"] = state["read"]
                    state["refs"] = {r["decision_id"]: r["version"] for r in data["versions"].values()}
                else:
                    require(data["error"]["code"] == "version_conflict", "unexpected rejection")
                del state["pending"]
                persist(path, state)
                emit({"response": data, "cursor": state["cursor"], "id": req["request_id"]})
            elif cmd["op"] == "ack":
                require(role == "qa" and cmd["versions"] == last["refs"], "inconsistent QA receipt")
                state["cursor"] = last["read"]
                state["refs"] = {r["decision_id"]: r["version"] for r in last["refs"].values()}
                persist(path, state)
                emit({"cursor": state["cursor"]})


async def exchange(proc, message=None):
    if message is not None:
        proc.stdin.write((json.dumps(message) + "\n").encode())
        await proc.stdin.drain()
    data = await asyncio.wait_for(proc.stdout.readline(), 30)
    require(data, "worker exited unexpectedly")
    return json.loads(data)


async def scenario(folder, log):
    db = folder / "login.sqlite3"
    initialize(db)
    pm = grant(db, "Login", "product")
    keys = {r: grant(db, "Login", r, "reader" if r == "qa" else "editor") for r in ROLES}
    procs = {}
    events = log["events"]
    start = monotonic()

    def trace(point, **data):
        events.append({"point": point, "seconds": round(monotonic() - start, 4), **data})

    async def launch(name):
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "experiments.recovery",
                                                    "--child", name, "--dir", str(folder),
                                                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        procs[name] = proc
        data = await exchange(proc, None if name == "server" else {"url": url, "key": keys[name]})
        trace("start", name=name, pid=proc.pid, state=data)
        return data

    async def stop(name, point):
        proc = procs[name]
        if proc.returncode is None:
            proc.kill()
        code = await proc.wait()
        trace(point, name=name, pid=proc.pid, exit=code)
        del procs[name]

    async def read_pair():
        dev, qa = await asyncio.gather(*(exchange(procs[r], {"op": "read"}) for r in ROLES))
        require(dev["refs"] == qa["refs"] and dev["read"] == qa["read"], "scope divergence")
        trace("read", dev=dev, qa=qa)
        return dev, qa

    async def stage(label, qa):
        data = await exchange(procs["dev"], {"op": "stage", "request_id": log["run_id"] + label,
                                             "qa": qa["artifact"]})
        trace("before_write", **data)

    try:
        url = (await launch("server"))["url"]
        async with session(url, pm) as owner:
            first = await call(owner, "publish_context", **QUERY, decision="sms", source="initial")
            for role in ROLES:
                persist(folder / role, {"project": "Login", "role": role, "cursor": 1, "refs": {first["id"]: "D1"}})
            await asyncio.gather(*(launch(r) for r in ROLES))
            await stop("dev", "kill_before_read")
            for n in range(50):
                await call(owner, "publish_context", topic=f"other-{n}", audiences=[PUBLIC], decision="sms", source="noise")
            second = await call(owner, "publish_context", topic=QUERY["topic"], audiences=[PILOT],
                                decision="email", replaces=[first["id"]], source="change")
            await launch("dev")
            dev, qa = await read_pair()
            require(dev["pages"] == qa["pages"] == [50, 1] and dev["refs"][PILOT]["decision_id"] == second["id"],
                    "change on page two was missed")
            await stop("qa", "kill_after_read")
            restarted = await launch("qa")
            require(restarted["cursor"] == 1, "uncommitted read was acknowledged")
            dev2, qa2 = await read_pair()
            require((dev2, qa2) == (dev, qa), "unstable replay")
            await stage("-old", qa)
            await stop("dev", "kill_before_write")
            third = await call(owner, "publish_context", topic=QUERY["topic"], audiences=[PILOT],
                               decision="sms", replaces=[second["id"]], source="changed while offline")
            await launch("dev")
            stale = await exchange(procs["dev"], {"op": "submit"})
            trace("reject_stale", **stale)
            conflict = stale["response"]["error"]["current"]
            require(stale["cursor"] == 1 and set(conflict) == {PILOT}
                    and conflict[PILOT]["decision_id"] == third["id"] and not snapshot(db), "stale write")
            dev, qa = await read_pair()
            require(dev["pages"] == qa["pages"] == [50, 2], "incorrect pending events")
            await stage("-new", qa)
        (folder / "armed").touch()
        lost = await exchange(procs["dev"], {"op": "submit"})
        trace("timeout", **lost)
        require((folder / "delayed").exists() and lost.get("timeout") == 408 and lost["cursor"] == 1
                and len(snapshot(db)) == 1, "timeout did not follow commit")
        await stop("server", "kill_after_commit")
        for name in ROLES:
            await stop(name, "restart_client")
        url = (await launch("server"))["url"]
        old_key = keys["qa"]
        keys["qa"] = grant(db, "Login", "qa", "reader")
        async with httpx.AsyncClient(trust_env=False) as http:
            response = await http.get(url, headers={"Authorization": "Bearer " + old_key})
        require(response.status_code == 401, "revoked credential accepted")
        trace("old_credential", status=response.status_code)
        resuming, _ = await asyncio.gather(*(launch(r) for r in ROLES))
        require(resuming["pending"] == lost["id"], "request identity lost")
        fresh_qa = await exchange(procs["qa"], {"op": "read"})
        require(fresh_qa == qa, "pending changes lost")
        result = await exchange(procs["dev"], {"op": "submit"})
        trace("retry", **result)
        receipt = result["response"]
        require(receipt.get("replayed") and result["id"] == lost["id"] and len(snapshot(db)) == 1, "duplicate write")
        await exchange(procs["qa"], {"op": "ack", "versions": receipt["versions"]})
        readers = await read_pair()
        require(all(r["saved"] == r["read"] == 53 and not r["pages"] for r in readers), "cursor mismatch")
        with closing(connect(db)) as conn:
            log["audit"] = [dict(r) for r in conn.execute("SELECT * FROM login_audit ORDER BY seq")]
        require(len(log["audit"]) == 3, "unexpected number of attempts")
        log["releases"] = snapshot(db)
        log["passed"] = True
    finally:
        for name in list(procs):
            await stop(name, "cleanup")


async def run(out):
    report = {"run_id": uuid4().hex, "events": [], "passed": False}
    with out.open("x", encoding="utf-8") as stream, tempfile.TemporaryDirectory() as folder:
        try:
            await scenario(Path(folder), report)
        finally:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--child", choices=["server", *ROLES], help=argparse.SUPPRESS)
    parser.add_argument("--dir", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child == "server":
        asyncio.run(serve(args.dir))
    elif args.child:
        asyncio.run(worker(args.dir, args.child))
    elif args.out:
        print(asyncio.run(run(args.out))["run_id"], "PASS")
    else:
        parser.error("--out required")
