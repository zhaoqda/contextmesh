"""Reproduce the independent QA diagnostic from fresh, read-only MCP inputs. No release or repair."""
import argparse
import asyncio
import json
import tempfile
from pathlib import Path

import httpx

from contextmesh import grant, initialize
from contextmesh_review.client import running, session

from .business import infer, parse, read, seed, settings
from .business_cases import ARMS, CASES, errors, render
from .business_qa import derive, policy_format, policy_prompt
from .business_score import score, verify_derived
from .delivery import require

MODEL = "qwen3-4b-instruct-2507-q4_k_m"
SOURCE = Path(__file__).parent / "evidence/business/qwen4.jsonl"


def targets():
    # Keep the actual chronology: initial six, expanded coverage, then the note control.
    for patterns in (("single", "rollback"), ("split", "merge")):
        for case in CASES:
            if case.pattern in patterns:
                yield case, "current"
    for case in CASES:
        yield case, "note"


def parameters():
    return settings(MODEL, False) | {"response_format": policy_format()}


async def run(out, port):
    params = parameters()
    base = f"http://127.0.0.1:{port}/v1"
    async with httpx.AsyncClient(trust_env=False, timeout=120) as http:
        models = (await http.get(base + "/models")).raise_for_status().json()["data"]
        require(params["model"] in {row["id"] for row in models}, "wrong local model")
        with out.open("x", encoding="utf-8") as stream:
            for case, arm in targets():
                with tempfile.TemporaryDirectory() as folder:
                    db = Path(folder) / "trial.db"
                    initialize(db)
                    with running(db) as url:
                        ids = await seed(db, url, case)
                        async with session(url, grant(db, "Trial", "qa", "reader")) as client:
                            records = await read(client, case, arm, ids)
                question = policy_prompt(case.domain, records)
                reply = await infer(http, base + "/chat/completions", params, [{"role": "user", "content": question}])
                row = {"case": case.key, "arm": arm, "params": params, "prompt": question, "reply": reply}
                if "raw" in reply:
                    answer = derive(case.domain, parse(reply["raw"]))
                    row.update(derived=answer, failures=errors(case, "qa", answer))
                print(json.dumps(row, ensure_ascii=False), file=stream, flush=True)
                require("error" not in reply, "model request failed, partial log retained")


def verify_probe(path):
    params = parameters()
    require(score(SOURCE)["params"] == settings(MODEL, False), "different baseline")
    baseline = [json.loads(line) for line in SOURCE.read_text(encoding="utf-8").splitlines()]
    original = {(r["case"], r["arm"]): r["roles"]["qa"]["calls"][0]["failures"] for r in baseline}
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    require(len(rows) == len(original), "incomplete QA diagnostic")
    result = {a: {"tasks": 0, "model_only": 0, "policy": 0, "stale": 0} for a in ARMS}
    for row, (case, arm) in zip(rows, targets()):
        reply = row["reply"]
        require((row["case"], row["arm"]) == (case.key, arm), "unexpected case or arm")
        require(row["params"] == params and reply.get("served_model") == params["model"], "different model or budget")
        require(row["prompt"] == policy_prompt(case.domain, render(case, arm)), "different input")
        require("error" not in reply and "raw" in reply, "missing final response")
        answer = verify_derived(case.domain, parse(reply["raw"]), row["derived"])
        problems = errors(case, "qa", answer)
        require(row["failures"] == problems, "inconsistent QA score")
        result[arm]["tasks"] += 1
        result[arm]["model_only"] += int(not original[case.key, arm])
        result[arm]["policy"] += int(not problems)
        result[arm]["stale"] += int("stale" in problems)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    if args.out:
        if args.port is None or not 0 < args.port < 65536:
            parser.error("supply a valid local --port")
        asyncio.run(run(args.out, args.port))
    print(json.dumps(verify_probe(args.out or args.verify), indent=2))
