"""Regrade the final text of each response and verify the paired design. No network access."""
import argparse
import hashlib
import json
from collections import Counter
from math import fsum
from pathlib import Path
from statistics import median

from .business import PLAN, parse, settings, verify_behavior
from .business_cases import (
    ARMS,
    CASES,
    DOMAINS,
    GROUPS,
    ROLES,
    errors,
    prompt,
    render,
    schedule,
)
from .business_qa import derive, policy_format, policy_prompt
from .delivery import require


def verify_derived(domain, extracted, logged):
    answer = derive(domain, extracted)
    # Python's True == 1 and 1.0 == 1 would otherwise hide corrupted test assertions.
    require(json.dumps(logged, sort_keys=True) == json.dumps(answer, sort_keys=True),
            "incorrect derived QA answer")
    return answer


def verify(row, case, arm):
    require("aborted" not in row and (case.key, arm) == (row["case"], row["arm"]), "aborted or reordered trial")
    require(len(row["ids"]) == len(case.changes), "incomplete publications")
    require(set(row["roles"]) == set(ROLES), "missing role")
    answers, first, failures, infrastructure = {}, {}, Counter(), []
    calls = []
    for role in ROLES:
        entry = row["roles"][role]
        records = render(case, arm)
        use_policy = role == "qa" and row.get("qa_policy", False)
        if use_policy:
            require(entry.get("params") == (row["params"] | {"response_format": policy_format()}),
                    "QA policy request settings differ")
        question = policy_prompt(case.domain, records) if use_policy else prompt(case, role, records)
        require(entry["prompt"] == question, "changed first prompt")
        attempts = entry["calls"]
        require(1 <= len(attempts) <= 2, "outside retry budget")
        calls.extend(attempts)
        for index, reply in enumerate(attempts):
            last = index == len(attempts) - 1
            if "error" in reply:
                require(last and "raw" not in reply, "retried an infrastructure failure")
                infrastructure.append(reply["error"])
                continue
            answer = parse(reply["raw"])
            if use_policy:
                require("derived" in reply, "missing derived QA answer")
                answer = verify_derived(case.domain, answer, reply["derived"])
            else:
                require("derived" not in reply, "unexpected derived answer")
            problems = errors(case, role, answer)
            require(problems == reply["failures"], "inconsistent saved score")
            require(last == (not problems or index == 1 or row["mode"] == "control"), "invalid retry policy")
            if not index:
                first[role] = problems
                failures.update(problems)
            if not problems:
                answers[role] = answer
    passed = len(answers) == len(ROLES)
    require(passed == ("receipt" in row) and row["writes"] == int(passed), "incorrect write count")
    if passed:
        count = verify_behavior(case, answers)
        refs = {name: row["ids"][answers["dev"][g][0] - 1] for g, name in zip(GROUPS, case.rule.audiences)}
        require(row["receipt"] == {"refs": refs, "candidate": count, "committed": count}, "incorrect receipt")
    return {
        "domain": case.domain, "case": case.key, "arm": arm, "infra": infrastructure,
        "first": len(first) == len(ROLES) and not failures, "final": passed,
        "first_errors": failures, "reworks": len(calls) - len(ROLES), "calls": calls,
        "stale": "stale" in failures,
        "roles": {role: not first[role] for role in first},
    }


def totals(rows):
    valid = [row for row in rows if not row["infra"]]
    calls = [c for row in rows for c in row["calls"]]
    seconds = [fsum(c["seconds"] for c in row["calls"]) for row in valid]
    counts = Counter()
    for row in valid:
        counts.update(row["first_errors"])
    result = {
        "tasks": len(rows), "scored": len(valid),
        "infrastructure_errors": dict(Counter(e for r in rows for e in r["infra"])),
        **{key: sum(r[key] for r in valid) for key in ("first", "final", "reworks", "stale")},
        "roles_first": {role: sum(r["roles"][role] for r in valid) for role in ROLES},
        "first_role_errors": dict(counts), "calls": len(calls),
        "median_model_seconds": round(median(seconds), 2) if seconds else None,
        "total_model_seconds": round(fsum(seconds), 2),
    }
    for name in ("prompt_tokens", "completion_tokens"):
        values = [c.get("usage", {}).get(name) for c in calls]
        result[name] = sum(values) if all(type(v) is int for v in values) else None
    return result


def paired(rows, field):
    tasks = {}
    for r in rows:
        tasks.setdefault(r["case"], {})[r["arm"]] = r
    groups = {k: [] for k in ("both", "current_only", "note_only", "neither", "incomplete")}
    for name, data in tasks.items():
        if any(r["infra"] for r in data.values()):
            key = "incomplete"
        else:
            key = {(True, True): "both", (False, True): "current_only",
                   (True, False): "note_only", (False, False): "neither"}[tuple(data[a][field] for a in ARMS)]
        groups[key].append(name)
    return groups


def score(path):
    raw = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    require(len(raw) == len(schedule()), "incomplete run")
    mode, params = raw[0]["mode"], raw[0]["params"]
    qa_policy = raw[0].get("qa_policy", False)
    require(type(qa_policy) is bool and not (qa_policy and mode == "control"), "invalid QA mode")
    require(mode in ("control", "local", "remote"), "unknown mode")
    expected = {} if mode == "control" else settings(
        params["model"], mode == "remote", reasoning=mode == "remote" and "reasoning_effort" in params)
    plan_hash = hashlib.sha256(PLAN.read_bytes()).hexdigest()
    ids = [i for r in raw for i in r["ids"]]
    require(len(ids) == len(set(ids)), "reused fixture")
    trials = []
    for row, (case, arm) in zip(raw, schedule()):
        require(row["mode"] == mode and row["params"] == expected, "mixed models or budgets")
        require(row.get("qa_policy", False) is qa_policy, "mixed QA modes")
        require(row["plan_sha256"] == plan_hash, "plan hash mismatch")
        trials.append(verify(row, case, arm))
    served = sorted({c.get("served_model") for row in trials for c in row["calls"] if c.get("served_model")})
    require(len(served) <= 1, "multiple served models")
    if mode == "local":
        require(served == [params["model"]], "unexpected local model")
    pairs = {k: paired(trials, k) for k in ("first", "final")}
    require(sum(map(len, pairs["first"].values())) == len(CASES), "missing pair")
    return {
        "mode": mode, "params": params, "served": served, "plan_sha256": plan_hash,
        **({"qa_policy": True} if qa_policy else {}),
        "arms": {a: totals([t for t in trials if t["arm"] == a]) for a in ARMS},
        "by_domain": {domain: {a: totals([t for t in trials if t["arm"] == a and t["domain"] == domain])
                               for a in ARMS} for domain in DOMAINS},
        "pairs": pairs,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    print(json.dumps(score(parser.parse_args().file), ensure_ascii=False, indent=2))
