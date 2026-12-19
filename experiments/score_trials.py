"""Verify saved answers and report first-pass and revision counts, without inference."""
import argparse
import hashlib
import json
from collections import Counter
from math import fsum
from pathlib import Path
from statistics import median

from .comparison import ARMS, CLARIFICATION, errors, measure, schedule, task
from .delivery import require
from .relay import PARAMS, ROLES, schema


def decode(raw):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def verify_trials(path, plan_hash, *, focus=False):
    rows = read(path)
    expected = [(task(n), arm) for n, arm in schedule(focus)]
    require([(r["spec"], r["arm"]) for r in rows] == expected, "incomplete or reordered run")
    require(len({d for r in rows for d in r["versions"]}) == 2 * len(rows), "reused project fixture")
    require(len({r["id"] for r in rows}) == len(rows), "reused task id")
    require(len({r["model"] for r in rows}) == 1, "mixed models in a single run")
    for row in rows:
        require("aborted" not in row, "aborted task")
        require(row["plan_sha256"] == plan_hash and row["params"] == PARAMS, "different plan or budget")
        for role in ROLES:
            calls = row["roles"][role]
            require(1 <= len(calls) <= 2, "invalid retry count")
            for i, item in enumerate(calls):
                require(item["seed"] == row["spec"]["seed"] + 100 * i, "seed mismatch")
                if item.get("lookup"):
                    require(i == 0 and row["arm"] == "optional" and len(calls) == 2
                            and item["artifact"] == {"history": True}, "unexpected history request")
                elif "raw" in item:
                    answer = decode(item["raw"])
                    require(answer == item["artifact"] and errors(role, answer, row["spec"]) == item["failures"],
                            "raw response and scores differ")
                else:
                    require(item["failures"] == ["infrastructure"], "missing raw response")
        require(all(row[k] == v for k, v in measure(row["roles"]).items()), "task scoring mismatch")
        require(row["accepted"] == ("receipt" in row), "incorrect application")
        if row["accepted"]:
            receipt = row["receipt"]
            require(receipt["release"] == 1 and not receipt.get("replayed") and receipt["code"] == "applied",
                    "unexpected receipt")
            for group in row["spec"]["groups"]:
                ref = receipt["versions"][group]
                version = "D2" if group == row["spec"]["changed"] else "D1"
                require(ref["version"] == version == row["versions"][ref["decision_id"]], "wrong receipt version")
            for name in ("candidate", "committed"):
                require(row["tests"][name]["exit_code"] == 0 and "Ran 4 tests" in row["test_logs"][name + ".log"],
                        "missing acceptance tests")
    return rows


def summarize(rows):
    answers = [next(a for a in r["roles"][role] if not a.get("lookup")) for r in rows for role in ROLES]
    cause = Counter(f for a in answers for f in a["failures"])
    return {
        "tasks": len(rows),
        **{field: sum(r[field] for r in rows) for field in
           ("first_pass", "accepted", "stale", "reworked_roles", "lookups", "infrastructure_error")},
        "roles_passed_first": sum(not a["failures"] for a in answers),
        "invalid_shape_first": sum(bool({"fields", "scope"} & set(a["failures"])) for a in answers),
        "first_errors": dict(cause),
        "calls": sum(len(ans) for r in rows for ans in r["roles"].values()),
        **{field: sum(r[field] for r in rows) if all(r[field] is not None for r in rows) else None
           for field in ("prompt_tokens", "completion_tokens")},
        "total_seconds": round(fsum(r["total_seconds"] for r in rows), 2),
        "median_seconds": round(median(r["total_seconds"] for r in rows), 2),
    }


def score_probe(path, rows):
    raw = read(path)
    sources = {r["id"]: r for r in rows if r["arm"] in ("current", "note")}
    require(len(raw) == 2 * len(sources) and
            {(x["source_id"], x["role"]) for x in raw} == {(k, r) for k in sources for r in ROLES},
            "unpaired schema test")
    for x in raw:
        source, role = sources[x["source_id"]], x["role"]
        original = source["roles"][role][0]
        fmt = {"type": "json_object", "schema": schema(role, source["spec"]["groups"])}
        require(x["arm"] == source["arm"] and x["request"] == (PARAMS | {"model": source["model"],
                "messages": original["messages"], "response_format": fmt, "seed": original["seed"]}),
                "prompt or sampling settings differ")
        require(x["before"] == original["failures"] and
                x["after"] == errors(role, decode(x["raw"]), source["spec"]), "probe scoring mismatch")
    result = {}
    for arm in ("note", "current"):
        group = [r for r in raw if r["arm"] == arm]
        result[arm] = {}
        for step in ("before", "after"):
            result[arm][step] = {
                "both_correct": sum(all(not item[step] for item in group if item["source_id"] == k)
                                    for k in {g["source_id"] for g in group}),
                "role_correct": sum(not item[step] for item in group),
                "shape_errors": sum(bool({"scope", "fields"} & set(item[step])) for item in group),
            }
    return result


def report(rows, arms):
    return {
        "total": summarize(rows),
        "arms": {a: summarize([row for row in rows if row["arm"] == a]) for a in arms},
    }


def score(folder):
    plan_hash = hashlib.sha256((folder / "plan.md").read_bytes()).hexdigest()
    result = {}
    for prefix in ("qwen15", "qwen05"):
        rows = verify_trials(folder / f"{prefix}.jsonl", plan_hash)
        require(rows[0]["model"] not in result, "invalid model pair")
        result[rows[0]["model"]] = {
            **report(rows, ARMS),
            "diagnostic": score_probe(folder / f"{prefix}-schema.jsonl", rows),
        }
    return result


def score_upgrade(folder):
    """Compare only the two conditions repeated in the follow-up, with identical first prompts."""
    plan_hash = hashlib.sha256((folder / "plan.md").read_bytes()).hexdigest()
    reference = None
    result = {}
    for prefix in ("qwen15", "qwen05", "qwen4"):
        rows = verify_trials(folder / f"{prefix}.jsonl", plan_hash, focus=prefix == "qwen4")
        rows = [r for r in rows if r["arm"] in ("current", "note")]
        prompts = {(r["arm"], r["spec"]["seed"], role): r["roles"][role][0]["messages"]
                   for r in rows for role in ROLES}
        if reference is None:
            reference = prompts
        require(reference == prompts, "unmatched first prompts")
        name = rows[0]["model"]
        require(name not in result, "repeated model")
        result[name] = {
            **report(rows, ("current", "note")),
            "diagnostic": score_probe(folder / f"{prefix}-schema.jsonl", rows),
        }
    return result


def score_clarity(folder):
    """The QA instruction alone changes. Check both prompts against the original 4B run."""
    def load(name, plan):
        plan_hash = hashlib.sha256((folder / plan).read_bytes()).hexdigest()
        return verify_trials(folder / name, plan_hash, focus=True)

    original = load("qwen4.jsonl", "plan.md")
    revised = load("qwen4-explicit.jsonl", "clarity-plan.md")
    for before, after in zip(original, revised):
        require(before["model"] == after["model"] and after["explicit"], "different model or instruction")
        for role in ROLES:
            expected = before["roles"][role][0]["messages"][0]["content"]
            if role == "qa":
                expected = expected.replace("\n", CLARIFICATION + "\n", 1)
            require(after["roles"][role][0]["messages"] == [{"role": "user", "content": expected}],
                    "unexpected changes to first prompt")
    return {"model": revised[0]["model"], "before": report(original, ("current", "note")),
            "after": report(revised, ("current", "note"))}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", nargs="?", type=Path, default=Path(__file__).parent / "evidence/comparison")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--upgrade", dest="score", action="store_const", const=score_upgrade,
                      help="Compare three models on the same eight tasks.")
    mode.add_argument("--clarity", dest="score", action="store_const", const=score_clarity,
                      help="Compare original and explicit QA instructions.")
    args = parser.parse_args()
    run = args.score or score
    print(json.dumps(run(args.folder), indent=2, ensure_ascii=False))
