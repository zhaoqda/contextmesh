"""A two-client exercise of the installed execution guard. Only touches a temporary SQLite database."""
import tempfile
from contextlib import closing
from pathlib import Path

from contextmesh_execution import ExecutionHandler, ExecutionRejected

from .client import call, running, session


def create_refund_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS refund_limits (
        project TEXT NOT NULL, audience TEXT NOT NULL, days INTEGER NOT NULL CHECK(days IN (7,14,30)),
        decision_id TEXT NOT NULL REFERENCES decisions(id), revision INTEGER NOT NULL,
        PRIMARY KEY(project,audience))""")


def write_refunds(db, receipt, rules):
    for rule in rules:
        if rule["decision"] not in {"7", "14", "30"}:
            raise ExecutionRejected()
        db.execute("""INSERT INTO refund_limits(project,audience,days,decision_id,revision) VALUES(?,?,?,?,?)
            ON CONFLICT(project,audience) DO UPDATE SET days=excluded.days, decision_id=excluded.decision_id,
            revision=excluded.revision""", (receipt["project"], rule["audience"], int(rule["decision"]),
                                          rule["id"], receipt["revision"]))


REFUNDS = ExecutionHandler(topic="退款时限", audiences={"公众", "试点"}, write=write_refunds)


async def demo():
    from contextmesh import connect, grant, initialize

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "demo.sqlite3"
        initialize(path)
        with closing(connect(path)) as db:
            create_refund_table(db)

        def limits():
            with closing(connect(path)) as db:
                return dict(db.execute("SELECT audience,days FROM refund_limits WHERE project='Shop' ORDER BY audience"))

        alice = grant(path, "Shop", "Alice")
        bob = grant(path, "Shop", "Bob")
        query = dict(target="refunds", topic=REFUNDS.topic, audiences=sorted(REFUNDS.audiences))
        with running(path, execution_handlers={("Shop", "refunds"): REFUNDS}) as url:
            async with session(url, alice) as product, session(url, bob) as developer:
                initial = await call(product, "publish_context", topic=REFUNDS.topic, audiences=query["audiences"],
                                     decision="7", source="初版评审")
                old = await call(developer, "prepare_execution", **query)
                checked = await call(developer, "check_execution", plan=old["plan"])
                await call(product, "publish_context", topic=REFUNDS.topic, audiences=["试点"],
                           decision="14", source="试点调整", replaces=[initial["id"]])
                blocked = await developer.call_tool("commit_execution", {"plan": old["plan"], "request_id": "before"})
                after_conflict = limits()
                if not blocked.isError or after_conflict:
                    raise RuntimeError("An obsolete plan reached the business table")
                error = blocked.structuredContent["error"]
                if error["code"] != "version_conflict":
                    raise RuntimeError("Expected a version conflict")
                # Simulate a new review. Production clients should wait for approval of the changed rules.
                fresh = await call(developer, "prepare_execution", **query)
                reviewed = {r["audience"]: r["decision"] for r in fresh["rules"]}
                if reviewed != {"公众": "7", "试点": "14"}:
                    raise RuntimeError("Unexpected refund limits")
                request = dict(plan=fresh["plan"], request_id="after")
                receipt = await call(developer, "commit_execution", **request)
                retry = await call(developer, "commit_execution", **request)
                snapshot = await call(developer, "get_execution", target=query["target"])
                return {"check": checked["code"], "blocked": error["code"],
                        "changed_audiences": [r["audience"] for r in error["conflicts"]],
                        "rows_after_conflict": len(after_conflict), "mode": receipt["mode"], "refund_days": limits(),
                        "revision": snapshot["revision"], "retry_replayed": retry["replayed"],
                        "is_current": snapshot["is_current"]}
