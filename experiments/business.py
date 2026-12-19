"""Paired MCP trials on disposable refund, access and rollout projects."""
import argparse
import asyncio
import hashlib
import json
import os
import tempfile
from contextlib import closing
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import httpx

from contextmesh import connect, grant, initialize
from contextmesh_review.client import call, running, session, validate_endpoint

from .business_cases import GROUPS, ROLES, errors, evaluate, prompt, render, schedule
from .business_qa import derive, policy_format, policy_prompt
from .delivery import require

PLAN = Path(__file__).parent / "evidence/business/plan.md"


def settings(model, remote, *, reasoning=False):
    fmt = {"type": "json_object"}
    if remote:
        sampling = {"reasoning_effort": "low"} if reasoning else {"temperature": 0}
        return {"model": model, "max_completion_tokens": 512, "response_format": fmt, **sampling}
    params = {"model": model, "max_tokens": 512, "temperature": 0, "response_format": fmt}
    if model.startswith("gpt-oss"):
        params["reasoning_effort"] = "low"
    return params


def remote_config():
    url = os.environ.get("CONTEXTMESH_CHAT_URL", "")
    key = os.environ.get("CONTEXTMESH_CHAT_KEY")
    model = os.environ.get("CONTEXTMESH_CHAT_MODEL")
    validate_endpoint(url)
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username is not None or parts.query or parts.fragment or not key or not model:
        raise ValueError("Set CONTEXTMESH_CHAT_URL (HTTPS without credentials/query), CONTEXTMESH_CHAT_MODEL and CONTEXTMESH_CHAT_KEY.")
    return url, model, {"Authorization": "Bearer " + key}


async def seed(db, url, case):
    names = dict(zip(GROUPS, case.rule.audiences))
    ids, heads = [], {}
    async with session(url, grant(db, "Trial", "pm")) as pm:
        for i, (groups, value) in enumerate(case.changes, 1):
            parents = sorted({heads[g] for g in groups if g in heads})
            row = await call(pm, "publish_context", topic=case.rule.name, audiences=[names[g] for g in groups],
                             decision=str(value), source=f"评审 D{i}", replaces=parents)
            ids.append(row["id"])
            heads.update(dict.fromkeys(groups, row["id"]))
    require([ids.index(heads[g]) + 1 for g in GROUPS] == list(case.heads), "incorrect fixture")
    return ids


async def read(client, case, arm, ids):
    names = dict(zip(GROUPS, case.rule.audiences))
    if arm == "note":
        data = await call(client, "context_changes", after=0)
        require(not data["has_more"] and [e["decision_id"] for e in data["events"]] == ids, "incomplete feed")
        lines = []
        for event in data["events"]:
            labels = "、".join(g for g, name in names.items() if name in event["audiences"])
            lines.append(f"D{event['seq']} 将{labels}的参数设为{event['decision']}。")
    else:
        data = await call(client, "handoff_context", topic=case.rule.name, audiences=list(names.values()),
                          include_history=False)
        rules = {r["audience"]: r for r in data["rules"]}
        lines = []
        for g, name in names.items():
            row = rules[name]
            lines.append(f"{g} 采用D{ids.index(row['id']) + 1}，参数为{row['decision']}。")
    records = "".join(lines)
    require(records == render(case, arm), "MCP data and predeclared input differ")
    return records


def verify_behavior(case, answers):
    for role in ROLES:
        require(not errors(case, role, answers[role]), "invalid answer")
    for g in GROUPS:
        require(evaluate(case.domain, answers["dev"][g][1]) == answers["qa"][g][1:], "behavior mismatch")
    return 2 * len(GROUPS)


def apply(db, case, ids, answers):
    """The evaluator alone writes a temporary business table. The two MCP users remain readers."""
    tests = verify_behavior(case, answers)
    refs = {name: ids[answers["dev"][g][0] - 1] for g, name in zip(GROUPS, case.rule.audiences)}
    with closing(connect(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        active = dict(conn.execute("SELECT audience,id FROM active WHERE project=? AND topic=?",
                                   ("Trial", case.rule.name)))
        require(active == refs, "version conflict")
        payload = json.dumps({"refs": refs, "answers": answers}, ensure_ascii=False)
        conn.execute("INSERT INTO sample_release VALUES(1,?)", (payload,))
    with closing(connect(db)) as conn:
        stored, = conn.execute("SELECT payload FROM sample_release").fetchall()
        saved = json.loads(stored[0])
    require(saved["refs"] == refs and saved["answers"] == answers, "release mismatch")
    return {"refs": refs, "candidate": tests, "committed": verify_behavior(case, saved["answers"])}


def parse(raw):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("repeated field")
        return dict(pairs)
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError):
        return None


def correction(failures):
    return "校验失败。核对原文后重新提交完整 JSON。错误类别 " + ", ".join(failures)


async def infer(http, url, params, messages):
    """Keep only the final answer, never headers, private reasoning, or a provider error body."""
    start = monotonic()
    try:
        res = await http.post(url, json=params | {"messages": messages})
        if not res.is_success:
            return {"error": f"http_{res.status_code}"}
        body = res.json()
        choice = body["choices"][0]
        content = choice["message"]["content"]
        log = {"seconds": round(monotonic() - start, 3), "served_model": body.get("model"),
               "usage": {k: (body.get("usage") or {}).get(k) for k in ("prompt_tokens", "completion_tokens")}}
        if choice.get("finish_reason") == "length":
            return log | {"error": "token_limit"}
        if not isinstance(content, str) or not content.strip() or "<|channel|>" in content or "<think>" in content:
            return log | {"error": "no_final_answer"}
        return log | {"raw": content}
    except (httpx.HTTPError, ValueError, IndexError, KeyError, TypeError, AttributeError) as exc:
        return {"error": type(exc).__name__}


async def respond(http, endpoint, params, case, role, records, *, qa_policy=False):
    use_policy = qa_policy and role == "qa"
    if use_policy:
        require(endpoint is not None, "policy QA needs a model")
        params = params | {"response_format": policy_format()}
        question = policy_prompt(case.domain, records)
    else:
        question = prompt(case, role, records)
    messages = [{"role": "user", "content": question}]
    calls = []
    for _ in range(2):
        if endpoint is None:
            result = {"raw": json.dumps(case.answer(role)), "seconds": 0, "usage": {}}
        else:
            result = await infer(http, endpoint, params, messages)
        calls.append(result)
        if "error" in result:
            break
        answer = parse(result["raw"])
        if use_policy:
            answer = result["derived"] = derive(case.domain, answer)
        problems = errors(case, role, answer)
        result["failures"] = problems
        if not problems:
            break
        messages.extend([{"role": "assistant", "content": result["raw"]},
                         {"role": "user", "content": correction(problems)}])
    entry = {"prompt": question, "calls": calls}
    if use_policy:
        entry["params"] = params
    return entry


async def trial(db, http, endpoint, params, case, arm, row):
    initialize(db)
    with closing(connect(db)) as conn:
        conn.execute("CREATE TABLE sample_release(id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL)")
    keys = {role: grant(db, "Trial", role, "reader") for role in ROLES}
    with running(db) as url:
        ids = row["ids"] = await seed(db, url, case)
        row["roles"] = {}
        answers = {}
        for role in ROLES:
            async with session(url, keys[role]) as mcp:
                records = await read(mcp, case, arm, ids)
            entry = await respond(http, endpoint, params, case, role, records, qa_policy=row.get("qa_policy", False))
            row["roles"][role] = entry
            last = entry["calls"][-1]
            if last.get("failures") == []:
                answers[role] = last["derived"] if "derived" in last else parse(last["raw"])
        if set(answers) == set(ROLES):
            row["receipt"] = apply(db, case, ids, answers)
    with closing(connect(db)) as conn:
        row["writes"] = conn.execute("SELECT count(*) FROM sample_release").fetchone()[0]
    require(row["writes"] == int("receipt" in row), "wrong release count")


async def run(out, mode, model=None, port=None, *, reasoning=False, qa_policy=False):
    require(not qa_policy or mode in ("local", "remote"), "policy QA needs a model")
    headers, endpoint = {}, None
    if mode == "remote":
        endpoint, model, headers = remote_config()
    if mode == "local":
        endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"
    params = settings(model, mode == "remote", reasoning=reasoning) if endpoint else {}
    plan_hash = hashlib.sha256(PLAN.read_bytes()).hexdigest()
    async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=180, follow_redirects=False) as http:
        if mode == "local":
            meta = await http.get(f"http://127.0.0.1:{port}/v1/models")
            require(model in {m["id"] for m in meta.raise_for_status().json()["data"]}, "wrong local model")
        with out.open("x", encoding="utf-8") as log:
            for case, arm in schedule():
                row = {"mode": mode, "params": params, "case": case.key, "arm": arm, "plan_sha256": plan_hash}
                if qa_policy:
                    row["qa_policy"] = True
                try:
                    with tempfile.TemporaryDirectory() as folder:
                        await trial(Path(folder) / "case.db", http, endpoint, params, case, arm, row)
                except Exception as exc:
                    row["aborted"] = type(exc).__name__
                    raise
                finally:
                    print(json.dumps(row, ensure_ascii=False), file=log, flush=True)
                problems = [a["error"] for r in row["roles"].values() for a in r["calls"] if "error" in a]
                print(case.key, arm, row["writes"], problems, flush=True)
                if any(e.startswith("http_") for e in problems):
                    raise RuntimeError("provider HTTP error, partial results retained")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--local", metavar="MODEL")
    mode.add_argument("--remote", action="store_true", help="Send synthetic trials to CONTEXTMESH_CHAT_URL.")
    mode.add_argument("--control", action="store_true", help="Scripted positive control with no model.")
    parser.add_argument("--reasoning", action="store_true", help="For hosted reasoning models, use low effort and omit temperature.")
    parser.add_argument("--qa-policy", action="store_true",
                        help="Extract test evidence with a model, then derive probes using reviewed test policies.")
    parser.add_argument("--port", type=int)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.qa_policy and args.control:
        parser.error("--qa-policy requires --local or --remote")
    if args.reasoning and not args.remote:
        parser.error("--reasoning is a hosted API option, use with --remote")
    if args.local and (args.port is None or not 0 < args.port < 65536):
        parser.error("--local requires a valid --port")
    selected = "local" if args.local else "remote" if args.remote else "control"
    asyncio.run(run(args.out, selected, args.local, args.port, reasoning=args.reasoning, qa_policy=args.qa_policy))
