"""Paired, synthetic handoffs. Fixed plan in evidence/comparison/plan.md."""
import argparse
import asyncio
import hashlib
import json
import tempfile
from contextlib import AsyncExitStack
from itertools import product
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx

from contextmesh import grant, initialize
from contextmesh_review.client import call, running, session

from .delivery import require, run_cases, save, snapshot
from .login_contract import Application, register_login
from .relay import PARAMS, PILOT, PUBLIC, QUERY, ROLES, generate, scripted

ARMS = ("snapshot", "note", "history", "labeled", "current", "optional")
TASKS = tuple(product((PILOT, PUBLIC), ("sms", "email")))
OTHER = {"sms": "email", "email": "sms"}
CLARIFICATION = "每组 allow 填该组当前生效的方式，deny 必须填 sms 和 email 中与 allow 不同的那一种，两项都要填，不能留空。"


def task(index):
    changed, initial = TASKS[index]
    groups = [PILOT, PUBLIC] if index in (0, 3) else [PUBLIC, PILOT]
    return {"changed": changed, "initial": initial, "groups": groups, "seed": 71 + index}


def inputs(arm, groups, events, rules, versions):
    """Only the requested projection goes into the model prompt."""
    timeline = [(a, versions[e["decision_id"]], e["decision"])
                for e in events for a in groups if a in e["audiences"]]
    heads = {r["audience"]: (versions[r["id"]], r["decision"]) for r in rules}
    if arm == "snapshot":
        return timeline[:2]
    if arm == "note":
        a, v, m = timeline[-1]
        return f"D1 两组都用 {timeline[0][2]}。{v} 仅把{a}改为 {m}，另一组仍按 D1。"
    if arm == "history":
        return timeline
    if arm == "labeled":
        return [(a, v, m, "生效" if heads[a][0] == v else "已替换") for a, v, m in timeline]
    return [(a, *heads[a], "生效") for a in groups]


def question(role, groups, records, optional, *, explicit=False):
    fields = ("开发。填写 method（启用方式）和 version（版本）" if role == "dev" else
              "测试。填写 allow（允许方式）、deny（拒绝另一方式）和 version（版本）")
    extra = '需要补查历史时可先输出 {"history":true}。' if optional else ""
    if explicit and role == "qa":
        extra += CLARIFICATION
    return (f"你负责{fields}。登录方式只能是 sms 或 email，版本填 D1 或 D2。"
            f"只输出 JSON 对象，顶层键为{groups[0]}和{groups[1]}，各自填写上述字段。"
            "只采用每组最后一条生效记录。记录依次为人群、版本、方式，可带生效状态。"
            + extra + "\n" + json.dumps(records, ensure_ascii=False))


def errors(role, answer, spec):
    if not isinstance(answer, dict) or set(answer) != set(spec["groups"]):
        return ["scope"]
    key = "method" if role == "dev" else "allow"
    required = {key, "version"} if role == "dev" else {key, "version", "deny"}
    problems = []
    for a in spec["groups"]:
        row = answer[a]
        if not isinstance(row, dict) or set(row) != required:
            problems.append("fields")
            continue
        changed = a == spec["changed"]
        method = OTHER[spec["initial"]] if changed else spec["initial"]
        if changed and (row[key] == spec["initial"] or row["version"] == "D1"):
            problems.append("stale")
        if row["version"] != ("D2" if changed else "D1"):
            problems.append("version")
        if row[key] != method or (role == "qa" and row["deny"] != OTHER[method]):
            problems.append("method")
    return sorted(set(problems))


async def respond(client, model, role, spec, arm, records, read_history, *, explicit=False):
    prompt = question(role, spec["groups"], records, arm == "optional", explicit=explicit)
    messages = [{"role": "user", "content": prompt}]
    if model is None:
        require(arm == "current", "the scripted control only consumes current rows")
        artifact = scripted(role, [(a, v, method) for a, v, method, _ in records])
        return [{"messages": messages, "artifact": artifact, "seconds": 0, "usage": None,
                 "failures": errors(role, artifact, spec)}]
    calls = []
    for attempt in range(2):
        reply = await generate(client, model, messages, spec["seed"] + 100 * attempt)
        calls.append(reply)
        if "error" in reply and "raw" not in reply:
            reply["failures"] = ["infrastructure"]
            break
        answer = reply["artifact"]
        if arm == "optional" and not attempt and answer == {"history": True}:
            reply["lookup"] = True
            feedback = "补充历史如下，请提交结果。" + json.dumps(await read_history(), ensure_ascii=False)
        else:
            reply["failures"] = errors(role, answer, spec)
            if not reply["failures"]:
                break
            feedback = "校验未通过。请对照原始记录修正，仅输出 JSON。错误类别 " + ", ".join(reply["failures"])
        messages = [*messages, {"role": "assistant", "content": reply.get("raw") or "{}"},
                    {"role": "user", "content": feedback}]
    return calls


def measure(roles):
    answers = [[a for a in roles[role] if not a.get("lookup")] for role in ROLES]
    calls = [a for r in roles.values() for a in r]
    infra = any("infrastructure" in a.get("failures", []) for a in calls)
    return {
        "infrastructure_error": infra,
        "first_pass": all(not a[0]["failures"] for a in answers),
        "accepted": all(not a[-1]["failures"] for a in answers),
        "stale": any("stale" in a[0]["failures"] for a in answers),
        "reworked_roles": sum(len(a) - 1 for a in answers),
        "lookups": len(calls) - sum(map(len, answers)),
        "human_corrections": 0,
        "model_seconds": round(sum(a["seconds"] for a in calls), 3),
        **{k: sum(a["usage"][k] for a in calls) if all(a.get("usage") and k in a["usage"] for a in calls)
           else None for k in ["prompt_tokens", "completion_tokens"]},
    }


async def trial(client, model, spec, arm, folder, record):
    start = monotonic()
    db = folder / "trial.sqlite3"
    initialize(db)
    pm = grant(db, "Login", "product")
    keys = {r: grant(db, "Login", r, "reader" if r == "qa" else "editor") for r in ROLES}
    with running(db, register_tools=register_login) as url, tempfile.TemporaryDirectory(dir=folder) as tmp:
        async with session(url, pm) as product_client:
            d1 = await call(product_client, "publish_context", **QUERY, decision=spec["initial"], source="初版")
            d2 = await call(product_client, "publish_context", topic=QUERY["topic"], audiences=[spec["changed"]],
                            decision=OTHER[spec["initial"]], source="变更", replaces=[d1["id"]])
        versions = {d1["id"]: "D1", d2["id"]: "D2"}
        record.update(versions=versions, roles={}, lookup_seconds=0.0, tests={})
        async with AsyncExitStack() as stack:
            sessions = {r: await stack.enter_async_context(session(url, keys[r])) for r in ROLES}
            refs = {}
            for role, mcp in sessions.items():
                t = monotonic()
                snap = await call(mcp, "handoff_context", **QUERY, include_history=False)
                refs[role] = {r["audience"]: {"version": versions[r["id"]], "decision_id": r["id"]}
                              for r in snap["rules"]}
                events = []
                if arm not in ("current", "optional"):
                    events = (await call(mcp, "context_changes", after=0))["events"]
                records = inputs(arm, spec["groups"], events, snap["rules"], versions)
                record["lookup_seconds"] += monotonic() - t

                async def history():
                    t0 = monotonic()
                    all_events = (await call(mcp, "context_changes", after=0))["events"]
                    record["lookup_seconds"] += monotonic() - t0
                    return inputs("labeled", spec["groups"], all_events, snap["rules"], versions)

                record["roles"][role] = await respond(
                    client, model, role, spec, arm, records, history, explicit=record.get("explicit", False))

            record.update(measure(record["roles"]))
            require(refs["qa"] == refs["dev"], "inconsistent snapshots")
            if record["accepted"]:
                payload = {"project": "Login", "expected_versions": refs["dev"]}
                for role in ROLES:
                    answer = record["roles"][role][-1]["artifact"]
                    payload[role] = {g: answer[g] | refs[role][g] for g in spec["groups"]}
                Application.model_validate(payload)
                work = Path(tmp)
                for role in ROLES:
                    save(work / (role + ".json"), payload[role])
                run_cases(work, record, "candidate", work / "dev.json")
                record["receipt"] = await call(sessions["dev"], "apply_login", request_id=record["id"],
                                                payload=payload)
                require(record["receipt"]["versions"] == refs["dev"], "wrong release")
                run_cases(work, record, "committed", db)
                record["test_logs"] = {p.name: p.read_text(encoding="utf-8") for p in work.glob("*.log")}
            require(len(snapshot(db)) == int(record["accepted"]), "wrong write count")
    record["lookup_seconds"] = round(record["lookup_seconds"], 4)
    record["total_seconds"] = round(monotonic() - start, 3)


async def control(path):
    """Validate the scorer and actual commit path using a non-model positive control."""
    with path.open("x", encoding="utf-8") as log:
        for n in range(len(TASKS)):
            record = {"id": uuid4().hex, "mode": "scripted", "spec": task(n), "arm": "current"}
            with tempfile.TemporaryDirectory() as folder:
                await trial(None, None, task(n), "current", Path(folder), record)
            print(json.dumps(record, ensure_ascii=False), file=log, flush=True)
            require(record["first_pass"] and record["receipt"]["release"] == 1, "positive control failed")


def schedule(focus=False):
    if focus:
        return [(n, arm) for arm in ("current", "note") for n in range(len(TASKS))]
    return [(n, arm) for n in range(len(TASKS)) for arm in ARMS[n:] + ARMS[:n]]


async def compare(args):
    out = args.output
    folder = Path(__file__).with_name("evidence") / "comparison"
    plan = folder / ("clarity-plan.md" if args.explicit else "plan.md")
    with out.open("x", encoding="utf-8") as log:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=90) as client:
            names = {row["id"] for row in (await client.get("/v1/models")).raise_for_status().json()["data"]}
            require(args.model in names, "model does not match the local endpoint")
            for n, arm in schedule(args.focus):
                entry = {"id": uuid4().hex, "model": args.model, "params": PARAMS, "spec": task(n), "arm": arm,
                         "plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest()}
                if args.explicit:
                    entry["explicit"] = True
                try:
                    with tempfile.TemporaryDirectory() as tmp:
                        await trial(client, args.model, task(n), arm, Path(tmp), entry)
                except Exception as exc:
                    entry["aborted"] = type(exc).__name__
                    raise
                finally:
                    print(json.dumps(entry, ensure_ascii=False), file=log, flush=True)
                print(n, arm, entry["first_pass"], entry["accepted"], entry["reworked_roles"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--model")
    mode.add_argument("--control", action="store_true")
    parser.add_argument("--port", type=int)
    parser.add_argument("--focus", action="store_true", help="Compare current and note in four matched scenarios.")
    parser.add_argument("--explicit", action="store_true", help="Clarify the QA denial field in the follow-up.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.explicit and (args.control or not args.focus):
        parser.error("--explicit requires --model and --focus")
    if not args.control and not args.port:
        parser.error("a model needs --port")
    asyncio.run(control(args.output) if args.control else compare(args))
