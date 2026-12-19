"""Deterministic stale-proposal checks. No model calls, no writes to real projects."""
import argparse
import asyncio
import json
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from contextmesh import connect, grant, initialize
from contextmesh_review.client import call, running, session

from .business import apply, read, seed
from .business_cases import CASES, GROUPS, ROLES
from .delivery import require


async def challenge(db, case, index):
    initialize(db)
    with closing(connect(db)) as conn:
        conn.execute("CREATE TABLE sample_release(id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL)")
    editor = grant(db, "Trial", "second")
    reader = grant(db, "Trial", "reviewer", "reader")
    target = index % 3
    group, name = GROUPS[target], case.rule.audiences[target]
    same_value = index % 2 == 1
    staged = {role: case.answer(role) for role in ROLES}
    old_version, old_value = staged["dev"][group]
    levels = case.rule.levels
    other = levels[(levels.index(old_value) + 1) % len(levels)]
    with running(db) as url:
        ids = await seed(db, url, case)
        async with session(url, reader) as viewer, session(url, editor) as colleague:
            await read(viewer, case, "current", ids)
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
            try:
                apply(db, case, ids, staged)
            except RuntimeError as exc:
                if str(exc) != "version conflict":
                    raise
            else:
                raise RuntimeError("stale case was accepted")
            with closing(connect(db)) as conn:
                require(conn.execute("SELECT count(*) FROM sample_release").fetchone()[0] == 0, "partial write")
            current = await read(viewer, updated, "current", ids)
            fresh = {role: updated.answer(role) for role in ROLES}
            unchanged = all(staged[r][g][1:] == fresh[r][g][1:] for r in ROLES for g in GROUPS)
            require(unchanged == same_value, "unexpected change in effective behavior")
            receipt = apply(db, updated, ids, fresh)
    return {"case": case.key, "target": name, "value_unchanged": unchanged, "previous": staged["dev"][group],
            "current": fresh["dev"][group], "active": current, "stale_rejected": True, "writes_after_stale": 0,
            "fresh_receipt": receipt}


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
