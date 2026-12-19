"""Reproduce a two-role login handoff using disposable MCP identities and synthetic data."""
import argparse
import asyncio
import json
import tempfile
import time
from pathlib import Path

import httpx

from contextmesh import grant, initialize
from contextmesh_review.client import call, running, session

ARMS = ("isolated", "history", "current")
ROLES = ("dev", "qa")
PILOT, PUBLIC = "企业试点", "公众版"
QUERY = {"topic": "登录验证", "audiences": [PILOT, PUBLIC]}
EXPECTED = {PILOT: ("email", "D2"), PUBLIC: ("sms", "D1")}
PARAMS = {"temperature": 0.2, "max_tokens": 160, "response_format": {"type": "json_object"}}


def rows(snapshot, versions):
    return [[r["audience"], versions[r["id"]], r["decision"]] for r in snapshot["rules"]]


async def prepare(folder, on_resume=None, *, after_resume=None):
    """Pause after D1, change just one scope, then restart the MCP service."""
    db = folder / "relay.sqlite3"
    initialize(db)
    owner = grant(db, "Login", "product")
    keys = {role: grant(db, "Login", role, "reader" if role == "qa" else "editor") for role in ROLES}
    with running(db) as url:
        async with session(url, owner) as pm:
            first = await call(pm, "publish_context", **QUERY, decision="sms", source="初版评审")
            for role in ROLES:
                async with session(url, keys[role]) as client:
                    snap = await call(client, "handoff_context", **QUERY, include_history=False)
                    checkpoint = {"member": role, "cursor": snap["cursor"], "project": snap["project"],
                                  "pending": QUERY, "rules": rows(snap, {first["id"]: "D1"})}
                    (folder / role).write_text(json.dumps(checkpoint), encoding="utf-8")
            second = await call(pm, "publish_context", topic=QUERY["topic"], audiences=[PILOT],
                                decision="email", replaces=[first["id"]], source="试点变更评审")
    versions = {first["id"]: "D1", second["id"]: "D2"}
    with running(db) as url:
        async with session(url, keys["dev"]) as dev:
            reply = await dev.call_tool("publish_context", QUERY | {
                "decision": "email", "replaces": [first["id"]], "source": "基于旧版本的批量写入"})
            error = (reply.structuredContent or {}).get("error", {})
            if not reply.isError or error.get("code") != "version_conflict":
                raise RuntimeError("Stale write was not rejected as a version conflict")
        inputs = {}
        for role in ROLES:
            state = json.loads((folder / role).read_text(encoding="utf-8"))
            async with session(url, keys[role]) as client:
                if on_resume:
                    await on_resume(client, state, versions)
                delta = await call(client, "context_changes", after=state["cursor"])
                history = await call(client, "context_changes", after=0)
                snap = await call(client, "handoff_context", **state["pending"], include_history=False)
            if (snap["member"] != state["member"] or snap["project"] != state["project"]
                    or delta["cursor"] != snap["cursor"] or history["has_more"]
                    or [ev["decision_id"] for ev in delta["events"]] != [second["id"]]):
                raise RuntimeError("Unexpected identity or change feed after restart")
            active = rows(snap, versions)
            if {a: (m, v) for a, v, m in active} != EXPECTED:
                raise RuntimeError("Wrong active scope or version after restart")
            timeline = [[a, versions[e["decision_id"]], e["decision"]]
                        for e in history["events"] for a in e["audiences"]]
            inputs[role] = {"isolated": state["rules"], "history": timeline, "current": active}
    if after_resume:
        await after_resume(db, owner, keys, versions)
    return inputs, {"versions": versions, "conflict": error, "cursor_before": state["cursor"],
                    "cursor_after": snap["cursor"], "reconnected": list(inputs)}


def prompt(role, records):
    task = ("你是开发。生成登录配置。每组填 method（启用方式）和 version（依据版本）。" if role == "dev" else
            "你是测试。生成登录验收预期。每组填 allow（应成功的方式）、deny（应失败的方式）和 version（依据版本）。")
    return (task + "任务中断后继续，企业试点和公众版都待处理。每组只采用该组最后一条记录。"
            "方式只能填 sms 或 email，版本照抄记录中的编号。只输出一个 JSON 对象，"
            "顶层键为企业试点和公众版，值为对应字段组成的对象。"
            "记录按时间排列，每行依次是人群、版本、方式。\n" + json.dumps(records, ensure_ascii=False))


def scripted(role, records):
    result = {}
    for audience, version, method in records:
        fields = ({"method": method} if role == "dev" else
                  {"allow": method, "deny": "email" if method == "sms" else "sms"})
        result[audience] = fields | {"version": version}
    return result


def grade(role, artifact):
    failures = []
    for audience, (method, version) in EXPECTED.items():
        obj = artifact.get(audience) if isinstance(artifact, dict) else None
        key = "method" if role == "dev" else "allow"
        required = {key, "version", "deny"} if role == "qa" else {key, "version"}
        if not isinstance(obj, dict) or not all(obj.get(k) for k in required):
            failures.append(f"missing:{audience}")
        if not isinstance(obj, dict):
            continue
        if obj.get(key) != method or obj.get("version") != version:
            failures.append(f"wrong_rule:{audience}")
        if audience == PILOT and (obj.get("version") == "D1" or obj.get(key) == "sms"):
            failures.append("stale")
        if role == "qa" and obj.get("deny") != ("sms" if method == "email" else "email"):
            failures.append(f"wrong_denial:{audience}")
    if isinstance(artifact, dict) and set(artifact) - set(EXPECTED):
        failures.append("extra_scope")
    return failures


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def schema(role, groups):
    method = {"type": "string", "enum": ["sms", "email"]}
    fields = {"method": method} if role == "dev" else {"allow": method, "deny": method}
    fields["version"] = {"type": "string", "enum": ["D1", "D2"]}
    return object_schema({g: object_schema(fields) for g in groups})


async def generate(client, model, messages, seed, *, output_schema=None):
    payload = PARAMS | {"model": model, "seed": seed, "messages": messages}
    log = {"seed": seed, "messages": messages, "usage": None}
    if output_schema is not None:
        payload["response_format"] = {"type": "json_object", "schema": output_schema}
        log["response_format"] = payload["response_format"]
    started = time.monotonic()
    try:
        response = await client.post("/v1/chat/completions", json=payload)
        response.raise_for_status()
        body = response.json()
        log["usage"] = body.get("usage")
        log["raw"] = body["choices"][0]["message"]["content"]
        log["artifact"] = json.loads(log["raw"])
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        log.update(error=type(exc).__name__, artifact=None)
    log["seconds"] = round(time.monotonic() - started, 3)
    return log


async def attempt(client, model, role, records, seed, history=(), *, structured=False):
    messages = [*history, {"role": "user", "content": prompt(role, records)}]
    if model:
        # The two alternatives are public. Neither branch discloses which one applies to a given audience.
        fmt = schema(role, QUERY["audiences"]) if structured else None
        log = await generate(client, model, messages, seed, output_schema=fmt)
    else:
        log = {"seed": seed, "messages": messages, "usage": None, "seconds": 0,
               "artifact": scripted(role, records)}
    log.update(role=role, failures=grade(role, log["artifact"]))
    return log


async def live_role(mcp, state, versions, client, model, *, structured=False):
    """One bounded read-only tool choice, then one artifact. No access to the other role."""
    role = state["member"]
    task = "开发登录配置" if role == "dev" else "测试登录方式"
    request = (f"你的任务是{task}。中断时版本是 D1，恢复后需核对最新决定。"
               "先选择要查询的人群。只输出 JSON，tool 填 handoff_context，"
               "audiences 填本次任务需要的全部人群名称数组。待办任务：" +
               json.dumps(state["pending"], ensure_ascii=False))
    choice = await generate(client, model, [{"role": "user", "content": request}], 42)
    action = choice["artifact"]
    trace = {"role": role, "choice": choice}
    if (not isinstance(action, dict) or action.get("tool") != "handoff_context"
            or not isinstance(action.get("audiences"), list)
            or not 1 <= len(action["audiences"]) <= len(QUERY["audiences"])
            or not all(a in QUERY["audiences"] for a in action["audiences"])):
        return trace | {"failures": ["invalid_tool_request"]}
    snap = await call(mcp, "handoff_context", topic=QUERY["topic"], audiences=action["audiences"],
                      include_history=False)
    records = rows(snap, versions)
    history = [*choice["messages"], {"role": "assistant", "content": choice["raw"]}]
    output = await attempt(client, model, role, records, 42, history, structured=structured)
    failures = output["failures"].copy()
    if set(action["audiences"]) != set(QUERY["audiences"]):
        failures.append("incomplete_read")
    return trace | {"read": records, "cursor": snap["cursor"], "output": output, "failures": failures}


async def live(model, port):
    traces = []
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=90) as client:
        async def resume(mcp, state, versions):
            traces.append(await live_role(mcp, state, versions, client, model))

        with tempfile.TemporaryDirectory() as tmp:
            _, checks = await prepare(Path(tmp), resume)
    return {"mode": "live", "model": model, "params": PARAMS, "checks": checks, "traces": traces,
            "summary": {t["role"]: t["failures"] for t in traces}}


def summarize(trials):
    summary = {}
    for arm in ARMS:
        pairs = [t["outputs"] for t in trials if t["arm"] == arm]
        roles = [out for pair in pairs for out in pair]
        errors = [out["failures"] for out in roles]
        tokens = [(out["usage"] or {}).get("total_tokens") for out in roles]
        summary[arm] = {
            "pairs": len(pairs), "completed_pairs": sum(all(not o["failures"] for o in pair) for pair in pairs),
            "roles": len(roles), "passed_roles": errors.count([]),
            "stale_roles": sum("stale" in e for e in errors),
            "missing_roles": sum(any(f.startswith("missing:") for f in e) for e in errors),
            "public_errors": sum(any(f.endswith(":" + PUBLIC) for f in e) for e in errors),
            "tokens": sum(tokens) if all(isinstance(t, int) for t in tokens) else None,
            "seconds": round(sum(out["seconds"] for out in roles), 3),
        }
    return summary


async def run(rounds, model=None, port=8080):
    trials = []
    with tempfile.TemporaryDirectory() as tmp:
        inputs, checks = await prepare(Path(tmp))
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=90) as client:
        for n in range(rounds):
            shift = n % len(ARMS)
            for arm in ARMS[shift:] + ARMS[:shift]:
                outputs = [await attempt(client, model, role, inputs[role][arm], 42+n) for role in ROLES]
                trials.append({"arm": arm, "round": n+1, "outputs": outputs})
    return {"mode": "model" if model else "scripted", "model": model, "params": PARAMS if model else None,
            "checks": checks, "summary": summarize(trials), "trials": trials}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", help="Use a local OpenAI-compatible model instead of the scripted control.")
    parser.add_argument("--live", action="store_true", help="Let each model role request its own MCP read once.")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 100 or not 1 <= args.port <= 65535:
        parser.error("Expected 1–100 rounds and a valid port")
    if args.output.exists():
        parser.error("Choose a new output file")
    if args.live and not args.model:
        parser.error("--live requires --model")
    report = asyncio.run(live(args.model, args.port) if args.live else run(args.rounds, args.model, args.port))
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
        file.write("\n")
    print(json.dumps(report["summary"], indent=2))
    if args.live:
        if any(report["summary"].values()):
            raise SystemExit("Live handoff failed. See the trace for details.")
    elif any("error" in out for t in report["trials"] for out in t["outputs"]):
        raise SystemExit("Some model calls failed. See the output file for details.")


if __name__ == "__main__":
    main()
