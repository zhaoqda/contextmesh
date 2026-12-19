"""One-shot, QA-only diagnostic on fixed synthetic inputs. No release or second attempt."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path

import httpx

from .business import infer, parse
from .business_cases import ARMS, GROUPS, errors, prompt, render, schedule
from .business_score import score
from .delivery import require

KEYS = ("version", "case1", "case2")
PLAN = Path(__file__).parent / "evidence/business/fields-plan.md"


def contract():
    def obj(properties):
        return {"type": "object", "properties": properties, "required": list(properties),
                "additionalProperties": False}
    group = obj({field: {"type": "integer"} for field in KEYS})
    return {"type": "json_schema", "json_schema": {
        "name": "acceptance", "strict": True, "schema": obj(dict.fromkeys(GROUPS, group))}}


def named_prompt(case, arm):
    original = prompt(case, "qa", render(case, arm))
    fields = "每组必填version（版本号）、case1（第一项结果）、case2（第二项结果）"
    request = original.replace("每组填[版本号,第一项结果,第二项结果]", fields)
    return request.replace("值为上述整数数组", "每组的值为含这三个整数字段的对象")


def normalize(text):
    data = parse(text)
    if not isinstance(data, dict) or set(data) != set(GROUPS):
        return None
    return {g: [row[k] for k in KEYS] if isinstance(row, dict) and set(row) == set(KEYS) else None
            for g, row in data.items()}


def sources(path):
    report = score(path)
    require(report["mode"] == "local" and not report.get("qa_policy"),
            "use the source run from the original model-only QA experiment")
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for (case, arm), row in zip(schedule(), records):
        if case.pattern in ("single", "rollback"):
            original = row["roles"]["qa"]["calls"][0]
            require("failures" in original, "no original response to compare")
            yield case, arm, original["failures"], report["params"] | {"response_format": contract()}


def decode_result(case, reply):
    return errors(case, "qa", normalize(reply["raw"])) if "raw" in reply else None


def grade(source, path):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    inputs = list(sources(source))
    require(len(rows) == len(inputs) == 12, "incomplete diagnostic")
    digest = hashlib.sha256(PLAN.read_bytes()).hexdigest()
    for row, (case, arm, before, params) in zip(rows, inputs):
        require((row["case"], row["arm"], row["before"], row["params"]) == (case.key, arm, before, params),
                "unmatched case or model")
        require(row["plan_sha256"] == digest and row["prompt"] == named_prompt(case, arm), "different prompt")
        reply = row["reply"]
        require("error" in reply or reply["served_model"] == params["model"], "different model")
        require(row["after"] == decode_result(case, reply), "incorrect diagnostic score")
    result = {}
    for arm in ARMS:
        subset = [r for r in rows if r["arm"] == arm and r["after"] is not None]
        result[arm] = {"scored": len(subset), "errors": 6 - len(subset)}
        for phase in ("before", "after"):
            result[arm][phase] = {"correct": sum(not r[phase] for r in subset),
                                  "bad_shape": sum(bool({"scope", "fields"} & set(r[phase])) for r in subset),
                                  "wrong_behavior": sum("behavior" in r[phase] for r in subset),
                                  "stale": sum("stale" in r[phase] for r in subset)}
    return result


async def run(source, out, port):
    base = f"http://127.0.0.1:{port}/v1"
    inputs = list(sources(source))
    digest = hashlib.sha256(PLAN.read_bytes()).hexdigest()
    async with httpx.AsyncClient(trust_env=False, timeout=180) as http:
        models = (await http.get(base + "/models")).raise_for_status().json()["data"]
        require(inputs[0][-1]["model"] in {x["id"] for x in models}, "wrong model")
        with out.open("x", encoding="utf-8") as log:
            for case, arm, before, params in inputs:
                question = named_prompt(case, arm)
                reply = await infer(http, base + "/chat/completions", params, [{"role": "user", "content": question}])
                item = {"case": case.key, "arm": arm, "before": before, "plan_sha256": digest, "params": params,
                        "prompt": question, "reply": reply, "after": decode_result(case, reply)}
                print(json.dumps(item, ensure_ascii=False), file=log, flush=True)
                require(not reply.get("error", "").startswith("http_"), "HTTP error, partial log retained")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    if args.out:
        if args.port is None or not 0 < args.port < 65536:
            parser.error("supply the --port of the local server")
        asyncio.run(run(args.source, args.out, args.port))
    print(json.dumps(grade(args.source, args.out or args.verify), indent=2))
