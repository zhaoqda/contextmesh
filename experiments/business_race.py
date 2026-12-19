"""Exercise the shipped execution tools with stale proposals. No model calls or live projects."""
import argparse
import asyncio
import json
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from contextmesh import connect, grant, initialize
from contextmesh_execution import ExecutionHandler, ExecutionRejected
from contextmesh_review.client import call, running, session

from .business import read, seed, verify_behavior
from .business_cases import CASES, GROUPS, ROLES
from .delivery import require


def guarded_target(case):
    def write(db, receipt, rules):
        for r in rules:
            if r["decision"] not in {str(n) for n in case.rule.levels}:
                raise ExecutionRejected()
            db.execute("INSERT INTO sample_release VALUES(?,?,?)", (r["audience"], r["id"], int(r["decision"])))

    return ExecutionHandler(topic=case.rule.name, audiences=case.rule.audiences, write=write)


async def challenge(db, case, index):
    initialize(db)
    with closing(connect(db)) as conn:
        conn.execute("CREATE TABLE sample_release(audience TEXT PRIMARY KEY, ref TEXT NOT NULL, value INTEGER NOT NULL)")
    editor = grant(db, "Trial", "second")
    reader = grant(db, "Trial", "reviewer", "reader")
    approver = grant(db, "Trial", "release")
    target = index % 3
    group, name = GROUPS[target], case.rule.audiences[target]
    same_value = index % 2 == 1
    staged = {role: case.answer(role) for role in ROLES}
    old_version, old_value = staged["dev"][group]
    levels = case.rule.levels
    other = levels[(levels.index(old_value) + 1) % len(levels)]
    query = {"target": "release", "topic": case.rule.name, "audiences": list(case.rule.audiences)}
    with running(db, execution_handlers={("Trial", "release"): guarded_target(case)}) as url:
        ids = await seed(db, url, case)
        async with (session(url, reader) as viewer, session(url, editor) as colleague,
                    session(url, approver) as release):
            await read(viewer, case, "current", ids)
            old = (await call(viewer, "prepare_execution", **query))["plan"]
            checked = await call(release, "check_execution", plan=old)
            require(checked["can_commit"] and checked["code"] == "ready", "initial plan rejected")
            parent = ids[old_version - 1]
            updated = case
            for new_value in ([other, old_value] if same_value else [other]):
                event = await call(colleague, "publish_context", topic=case.rule.name, audiences=[name],
                                   decision=str(new_value), source="确认后修订", replaces=[parent])
                parent = event["id"]
                ids.append(parent)
                versions = list(updated.heads)
                versions[target] = len(ids)
                updated = replace(updated, changes=updated.changes + ((group, new_value),), heads=tuple(versions))
            reply = await release.call_tool("commit_execution", {"plan": old, "request_id": "obsolete"})
            require(reply.isError, "stale case was accepted")
            error = reply.structuredContent["error"]
            require(error["code"] == "version_conflict" and error["conflicts"] == [
                {"audience": name, "expected_id": ids[old_version - 1], "current_id": parent, "author": "second"}
            ], "incorrect conflict details")
            with closing(connect(db)) as conn:
                count = conn.execute("SELECT count(*) FROM sample_release").fetchone()[0]
                require(count == 0, "partial write")
            current = await read(viewer, updated, "current", ids)
            fresh = {role: updated.answer(role) for role in ROLES}
            unchanged = all(staged[r][g][1:] == fresh[r][g][1:] for r in ROLES for g in GROUPS)
            require(unchanged == same_value, "unexpected change in effective behavior")
            tests = verify_behavior(updated, fresh)
            plan = (await call(viewer, "prepare_execution", **query))["plan"]
            refs = {n: ids[fresh["dev"][g][0] - 1] for g, n in zip(GROUPS, updated.rule.audiences)}
            require(plan["expected_heads"] == refs, "fresh plan has wrong references")
            request = {"plan": plan, "request_id": "approved"}
            result = await call(release, "commit_execution", **request)
            retry = await call(release, "commit_execution", **request)
            snapshot = await call(viewer, "get_execution", target="release")
            require(retry == result | {"replayed": True} and snapshot["revision"] == 1 and snapshot["is_current"],
                    "unexpected retry or drift")
            with closing(connect(db)) as conn:
                saved = {r["audience"]: [ids.index(r["ref"]) + 1, r["value"]]
                         for r in conn.execute("SELECT * FROM sample_release")}
            require(set(saved) == set(refs), "incomplete release")
            actual = {g: saved[n] for g, n in zip(GROUPS, updated.rule.audiences)}
            committed = verify_behavior(updated, {"dev": actual, "qa": fresh["qa"]})
    return {"case": case.key, "target": name, "value_unchanged": unchanged, "previous": staged["dev"][group],
            "current": fresh["dev"][group], "active": current, "stale_rejected": True, "writes_after_stale": count,
            "conflict": error, "receipt": result, "retry_replayed": retry["replayed"],
            "fresh_receipt": {"refs": refs, "candidate": tests, "committed": committed}}


async def run(output):
    with output.open("x", encoding="utf-8") as log:
        for i, case in enumerate(CASES):
            with tempfile.TemporaryDirectory() as folder:
                row = await challenge(Path(folder) / "test.db", case, i)
                print(json.dumps(row, ensure_ascii=False), file=log, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    asyncio.run(run(parser.parse_args().out))
