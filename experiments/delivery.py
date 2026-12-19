"""Executable Login acceptance run. All mutations stay in a fresh disposable project."""
import argparse
import asyncio
import hashlib
import json
import platform
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

import httpx

from contextmesh import connect, grant
from contextmesh_review.client import call, running, session

from .login_contract import Application, register_login
from .relay import (
    PARAMS,
    PILOT,
    PUBLIC,
    QUERY,
    ROLES,
    live_role,
    prepare,
    rows,
    scripted,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/login"
SOURCES = ["contextmesh.py", "contextmesh_review/client.py", "experiments/relay.py",
           "experiments/login_contract.py", "experiments/delivery.py", "examples/login/login.py",
           "examples/login/acceptance.py"]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def snapshot(db):
    with closing(connect(db)) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM login_releases ORDER BY seq")]


def exercise(out, log, config, cases):
    """Generate data, never execute arbitrary Python from a model."""
    save(out / "qa.json", cases)
    save(out / "dev.json", config)
    for name, group, method in [("candidate", None, None), ("public_email", PUBLIC, "email"),
                                ("pilot_sms", PILOT, "sms"), ("restored", None, None)]:
        source = out / "dev.json"
        if group:
            mutated = deepcopy(config)
            mutated[group]["method"] = method
            source = out / (name + ".json")
            save(source, mutated)
        run_cases(out, log, name, source, group)


def run_cases(out, log, name, source, broken=None):
    cmd = [sys.executable, "-E", "-s", "-B", "-X", "utf8", str(EXAMPLE / "acceptance.py"), str(source), str(out / "qa.json")]
    result = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=15)
    raw = result.stdout + result.stderr
    (out / (name + ".log")).write_text(raw, encoding="utf-8")
    log["tests"][name] = {"command": cmd, "exit_code": result.returncode}
    require("Ran 4 tests" in raw, f"{name}: missing cases")
    if broken:
        require(result.returncode == 1 and raw.count("FAIL: test_" + broken) == 2
                and "FAILED (failures=2)" in raw, f"{name}: unexpected mutation result")
    else:
        require(result.returncode == 0, f"{name}: valid config failed")


async def submit(client, db, log, label, payload, expected, *, key=None):
    request_id = log["run_id"] + "_" + (key or label)
    before = snapshot(db)
    reply = await client.call_tool("apply_login", {"request_id": request_id, "payload": payload})
    body = reply.structuredContent or {}
    response = body.get("error", body)
    after = snapshot(db)
    log["attempts"][label] = {"request_id": request_id, "payload": payload, "response": response,
                              "before": len(before), "after": len(after), "unchanged": before == after}
    require(response.get("code") == expected and bool(reply.isError) == (expected != "applied"),
            f"{label}: {reply.content[0].text}")
    if expected == "applied" and not response.get("replayed"):
        require(after[:-1] == before and json.loads(after[-1]["payload"]) == payload, "partial commit")
    else:
        require(before == after, "rejected/replayed request mutated business state")
    return response


async def read_role(url, folder, role, key, versions, client, model, log):
    checkpoint = json.loads((folder / role).read_text(encoding="utf-8"))
    async with session(url, key) as mcp:
        started = time.monotonic()
        delta = await call(mcp, "context_changes", after=checkpoint["cursor"])
        snap = await call(mcp, "handoff_context", **QUERY, include_history=False)
        info = {"checkpoint": checkpoint, "delta": delta, "snapshot": snap,
                "lookup_seconds": round(time.monotonic() - started, 4)}
        log["roles"][role] = info
        require(snap["project"] == checkpoint["project"] and snap["member"] == checkpoint["member"]
                and not delta["has_more"] and delta["cursor"] == snap["cursor"] == 2,
                "identity or cursor changed")
        records = rows(snap, versions)
        if model:
            trace = await live_role(mcp, checkpoint, versions, client, model, structured=log["structured"])
            info["model_trace"] = trace
            require(trace.get("read") == records and trace["cursor"] == snap["cursor"],
                    "missing scope or changed snapshot")
            answer = trace["output"]["artifact"]
        else:
            answer = scripted(role, records)
        info["answer"] = answer
        # Bind the short version labels to UUIDs from this role's own read.
        refs = {r["audience"]: {"decision_id": r["id"], "version": versions[r["id"]]} for r in snap["rules"]}
        require(isinstance(answer, dict) and set(answer) == set(refs), "missing or unexpected group")
        bundle = {}
        for group, ref in refs.items():
            item = answer[group]
            require(isinstance(item, dict) and "decision_id" not in item and item.get("version") == ref["version"],
                    "unrecognized model reference")
            bundle[group] = item | ref
        return refs, bundle


async def verify(out, log, db, owner, keys, versions, model, port):
    outsider = grant(db, "Other", "dev")
    payload = {"project": "Login"}
    with running(db, register_tools=register_login) as url:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=90) as client:
            for role in ROLES:
                refs, payload[role] = await read_role(url, db.parent, role, keys[role], versions, client, model, log)
                require(payload.setdefault("expected_versions", refs) == refs, "inconsistent role snapshots")
        Application.model_validate(payload)
        exercise(out, log, payload["dev"], payload["qa"])
        async with session(url, outsider) as other:
            cross = await call(other, "handoff_context", **QUERY)
            log["other_project"] = cross
            require(cross["rules"] == [], "cross-project read")
            await submit(other, db, log, "other_project", payload, "forbidden")
        async with session(url, keys["qa"]) as reader:
            await submit(reader, db, log, "reader_write", payload, "forbidden")
        async with session(url, keys["dev"]) as dev:
            for label, field, group, change in [
                ("invalid_method", "dev", PILOT, {"method": "2.0"}),
                ("missing_scope", "dev", PUBLIC, None),
                ("missing_reference", "expected_versions", PUBLIC, None),
                ("missing_id", "dev", PILOT, {"decision_id": None}),
                ("wrong_id", "qa", PILOT, {"decision_id": refs[PUBLIC]["decision_id"]}),
                ("wrong_public", "dev", PUBLIC, {"method": "email"}),
                ("wrong_pilot", "dev", PILOT, {"method": "sms"}),
                ("bad_denial", "qa", PUBLIC, {"deny": "sms"}),
                ("stale", "expected_versions", PILOT, refs[PUBLIC]),
            ]:
                bad = deepcopy(payload)
                if change is None:
                    del bad[field][group]
                else:
                    for attr, value in change.items():
                        if value is None:
                            del bad[field][group][attr]
                        else:
                            bad[field][group][attr] = value
                code = {"missing_id": "invalid_output", "invalid_method": "invalid_output", "missing_scope": "invalid_output",
                        "missing_reference": "invalid_output", "stale": "version_conflict"}
                await submit(dev, db, log, label, bad, code.get(label, "inconsistent_artifacts"))
            # Simulate a dropped acknowledgement. Do not advance either checkpoint yet.
            await submit(dev, db, log, "commit", payload, "applied")
    with running(db, register_tools=register_login) as url:
        async with session(url, keys["dev"]) as dev, session(url, owner) as pm:
            receipt = await submit(dev, db, log, "lost_ack_retry", payload, "applied", key="commit")
            require(receipt.get("replayed") and len(snapshot(db)) == 1, "duplicate release")
            await submit(dev, db, log, "reuse_key", log["attempts"]["stale"]["payload"], "request_mismatch", key="commit")
            run_cases(out, log, "committed", db)
            for role in ROLES:
                path = db.parent / role
                state = json.loads(path.read_text(encoding="utf-8"))
                require(state["cursor"] == 1, "advanced before receipt")
                state["cursor"] = log["roles"][role]["snapshot"]["cursor"]
                save(path, state)
            # The signer sees D2/D1. A distinct editor supersedes D2 before the final write.
            log["at_confirmation"] = await call(dev, "handoff_context", **QUERY, include_history=False)
            require(rows(log["at_confirmation"], versions) == rows(log["roles"]["dev"]["snapshot"], versions),
                    "fixture changed before confirmation")
            update = {"topic": QUERY["topic"], "audiences": [PILOT], "decision": "sms",
                      "source": "确认后变更", "replaces": [refs[PILOT]["decision_id"]]}
            third = await call(pm, "publish_context", **update)
            retry = await call(pm, "publish_context", **update)
            require(third["id"] == retry["id"], "duplicate publication")
            log["after_confirmation"] = await call(dev, "handoff_context", **QUERY, include_history=False)
            conflict = await submit(dev, db, log, "after_confirmation", payload, "version_conflict")
            require(set(conflict["current"]) == {PILOT} and conflict["current"][PILOT]["decision_id"] == third["id"],
                    "wrong conflict scope")
        for role in ROLES:
            async with session(url, keys[role]) as client:
                state = json.loads((db.parent / role).read_text(encoding="utf-8"))
                delta = await call(client, "context_changes", after=state["cursor"])
                require([e["decision_id"] for e in delta["events"]] == [third["id"]], "lost/duplicate event")
                log["roles"][role]["pending_after_conflict"] = delta
                log["roles"][role]["saved_cursor"] = state["cursor"]
    log["releases"] = snapshot(db)
    require(len(log["releases"]) == 1, "unexpected final release count")


async def run(out, model=None, port=8080, *, structured=False):
    if structured and not model:
        raise ValueError("structured output requires a model")
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    log = {"run_id": uuid4().hex, "utc": datetime.now(timezone.utc).isoformat(),
           "structured": structured, "mode": "model" if model else "scripted", "model": model, "params": PARAMS if model else None,
           "python": platform.python_version(), "sqlite": sqlite3.sqlite_version, "mcp": version("mcp"),
           "roles": {}, "tests": {}, "attempts": {}, "human_confirmations": 0, "passed": False}
    save(out / "schema.json", Application.model_json_schema())
    try:
        async def resume(db, owner, keys, versions):
            try:
                await verify(out, log, db, owner, keys, versions, model, port)
            finally:
                with closing(connect(db)) as conn:
                    log["audit"] = [dict(r) for r in conn.execute("SELECT * FROM login_audit ORDER BY seq")]

        with tempfile.TemporaryDirectory() as temp:
            _, log["preflight"] = await prepare(Path(temp), after_resume=resume)
        require(len(log["audit"]) == len(log["attempts"]), "missing audit entry")
        log["passed"] = True
    finally:
        log["total_seconds"] = round(time.monotonic() - started, 3)
        log["source_sha256"] = {f: hashlib.sha256((ROOT / f).read_bytes()).hexdigest() for f in SOURCES}
        log["output_sha256"] = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(out.iterdir())}
        save(out / "run.json", log)
    return log


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--structured", action="store_true",
                        help="Constrain final role answers to the login JSON schema. Requires a compatible model.")
    args = parser.parse_args()
    if args.structured and not args.model:
        parser.error("--structured requires --model")
    report = asyncio.run(run(args.out, args.model, args.port, structured=args.structured))
    print(report["run_id"], report["mode"], "PASS")
