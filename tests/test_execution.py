"""Exercise the installed execution tools over authenticated HTTP and independent SQLite connections."""
import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx

from contextmesh import connect, grant, initialize, set_alias
from contextmesh_execution import ExecutionHandler, ExecutionPlan, ExecutionRejected
from contextmesh_review.client import call, running, session


class TestExecution(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "trial.db"
        initialize(self.db)
        self.alice = grant(self.db, "Shop", "Alice")
        self.bob = grant(self.db, "Shop", "Bob")
        self.query = {"target": "returns", "topic": "退款", "audiences": ["试点", "公众"]}

    @asynccontextmanager
    async def clients(self, writer=None):
        handlers = {("Shop", "returns"): ExecutionHandler(
            topic="退款", audiences={"公众", "试点"}, write=writer)} if writer else None
        with running(self.db, execution_handlers=handlers) as self.url:
            async with session(self.url, self.alice) as self.a, session(self.url, self.bob) as self.b:
                yield

    async def publish(self, value="7", groups=None, parents=(), topic="退款"):
        return (await call(self.a, "publish_context", topic=topic, audiences=groups or ["试点", "公众"],
                           decision=value, source="approved", replaces=list(parents)))["id"]

    async def plan(self):
        return (await call(self.b, "prepare_execution", **self.query))["plan"]

    async def error(self, client, tool, code, **kwargs):
        reply = await client.call_tool(tool, kwargs)
        self.assertTrue(reply.isError)
        problem = reply.structuredContent["error"]
        self.assertEqual(problem["code"], code)
        return problem

    def count(self, table="execution_requests"):
        with closing(connect(self.db)) as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    async def test_review_does_not_reserve_and_rule_reversion_is_stale(self):
        async with self.clients():
            first = await self.publish()
            plan = await self.plan()
            self.assertEqual(plan["expected_heads"], {"公众": first, "试点": first})
            self.assertEqual((await call(self.b, "check_execution", plan=plan))["code"], "ready")
            self.assertEqual(self.count(), 0)
            second = await self.publish("14", ["试点"], [first])
            third = await self.publish("7", ["试点"], [second])
            args = dict(plan=plan, request_id="refund1")
            err = await self.error(self.b, "commit_execution", "version_conflict", **args)
            self.assertEqual(err["conflicts"], [{"audience": "试点", "author": "Alice",
                                                  "expected_id": first, "current_id": third}])
            await self.error(self.b, "get_execution", "not_found", target="returns")
            again = await self.error(self.b, "commit_execution", "version_conflict", **args)
            self.assertTrue(again["replayed"])
            fresh = await self.plan()
            self.assertEqual(fresh["expected_revision"], 0)
            await self.error(self.b, "commit_execution", "request_mismatch", plan=fresh, request_id="refund1")
            await call(self.b, "commit_execution", plan=fresh, request_id="refund2")
            self.assertEqual(self.count(), 2)  # one rejection, one committed revision
            result = await call(self.a, "get_execution", target="returns")
            self.assertEqual({r["audience"]: r["id"] for r in result["rules"]}, fresh["expected_heads"])
            self.assertTrue(result["is_current"])

    async def test_preview_shows_only_changes_from_last_applied_revision(self):
        async with self.clients():
            initial = await self.publish()
            first = await call(self.b, "prepare_execution", **self.query)
            self.assertEqual([c["audience"] for c in first["changes"]], ["公众", "试点"])
            self.assertTrue(all(c["previous_id"] is None for c in first["changes"]))
            await call(self.b, "commit_execution", plan=first["plan"], request_id="first")
            self.assertEqual((await call(self.a, "prepare_execution", **self.query))["changes"], [])
            changed = await self.publish("14", ["试点"], [initial])
            for value in ("14", "7"):
                if value == "7":
                    changed = await self.publish("7", ["试点"], [changed])
                preview = await call(self.b, "prepare_execution", **self.query)
                self.assertEqual(preview["changes"], [{"audience": "试点", "previous_id": initial,
                                                       "previous_decision": "7", "next_id": changed,
                                                       "next_decision": value}])
                checked = await call(self.a, "check_execution", plan=preview["plan"])
                self.assertEqual(checked["changes"], preview["changes"])
            self.assertEqual(self.count(), 1)

    async def test_changed_scope_and_wrong_binding_are_never_silently_accepted(self):
        async with self.clients():
            await self.error(self.b, "prepare_execution", "missing_rules", **self.query)
            first = await self.publish()
            second = await self.publish("14", ["试点"], [first])
            plan = await self.plan()
            swapped = plan | {"expected_heads": {"公众": second, "试点": first}}
            error = await self.error(self.b, "commit_execution", "version_conflict", plan=swapped, request_id="a")
            self.assertEqual(len(error["conflicts"]), 2)
            await self.publish("other", topic="其他")
            await call(self.b, "commit_execution", plan=plan, request_id="b")
            changed = (await self.plan()) | {"expected_heads": {"公众": first}}
            await self.error(self.b, "commit_execution", "scope_mismatch", request_id="c", plan=changed)
            for patch in ({"topic": "其他"}, {"audiences": ["试点"]}):
                await self.error(self.a, "prepare_execution", "scope_mismatch", **(self.query | patch))
            snapshot = await call(self.b, "get_execution", target="returns")
            self.assertEqual(snapshot["revision"], 1)

    async def test_withdrawal_alias_and_immutable_history(self):
        async with self.clients():
            first = await self.publish()
            set_alias(self.db, "Shop", "最早客户", "试点")
            args = self.query | {"audiences": ["最早客户", "试点", "公众"]}
            plan = (await call(self.a, "prepare_execution", **args))["plan"]
            self.assertEqual(set(plan["expected_heads"]), {"试点", "公众"})
            await call(self.a, "commit_execution", plan=plan, request_id="a")
            pending = await self.plan()
            await call(self.a, "withdraw_context", id=first)
            await self.error(self.a, "check_execution", "version_conflict", plan=pending)
            err = await self.error(self.a, "commit_execution", "version_conflict", plan=pending, request_id="b")
            self.assertTrue(all(c["current_id"] is None for c in err["conflicts"]))
            await self.error(self.b, "prepare_execution", "missing_rules", **self.query)
            await self.publish("30")
            await call(self.a, "commit_execution", plan=await self.plan(), request_id="c")
            old = await call(self.b, "get_execution", target="returns", revision=1)
            self.assertFalse(old["is_current"])
            self.assertEqual(old["latest_revision"], 2)
            self.assertEqual({r["decision"] for r in old["rules"]}, {"7"})
            self.assertEqual(len(old["conflicts"]), 2)
            new = await call(self.b, "get_execution", target="returns")
            self.assertTrue(new["is_current"])
            await self.error(self.b, "get_execution", "not_found", target="returns", revision=3)

    async def test_concurrent_target_revision_and_duplicate_requests(self):
        # Two servers with independent event loops must serialize through SQLite.
        with running(self.db) as peer:
            async with self.clients(), session(peer, self.bob) as another:
                await self.publish()
                plan = await self.plan()
                replies = await asyncio.gather(*(c.call_tool("commit_execution", {"plan": plan, "request_id": "same"})
                                                 for c in (self.a, another)))
                self.assertEqual(sum(r.isError for r in replies), 1)
                loser = next(r.structuredContent["error"] for r in replies if r.isError)
                self.assertEqual(loser["code"], "revision_conflict")
                self.assertEqual(loser["current_revision"], 1)
                fresh = await self.plan()
                results = await asyncio.gather(*(call(c, "commit_execution", plan=fresh, request_id="same-key")
                                                 for c in (self.b, another)))
                self.assertEqual({r["revision"] for r in results}, {2})
                self.assertEqual({r["replayed"] for r in results}, {True, False})
                older = await call(self.a, "get_execution", target="returns", revision=1)
                self.assertEqual(older["conflicts"], [])
                self.assertFalse(older["is_current"])

    async def test_project_scope_reader_and_revocation_on_retry(self):
        outside = grant(self.db, "Other", "Bob")
        async with self.clients():
            await self.publish()
            plan = await self.plan()
            args = dict(plan=plan, request_id="once")
            await call(self.b, "commit_execution", **args)
            async with session(self.url, outside) as client:
                await self.error(client, "get_execution", "not_found", target="returns")
                for tool, payload in (("check_execution", {"plan": plan}), ("commit_execution", args)):
                    self.assertEqual(await self.error(client, tool, "forbidden", **payload), {"code": "forbidden"})
            reader = grant(self.db, "Shop", "Bob", "reader")
            async with httpx.AsyncClient(trust_env=False) as http:
                response = await http.get(self.url, headers={"Authorization": "Bearer " + self.bob})
                self.assertEqual(response.status_code, 401)
            async with session(self.url, reader) as client:
                fresh = (await call(client, "prepare_execution", **self.query))["plan"]
                self.assertFalse((await call(client, "check_execution", plan=fresh))["can_commit"])
                await self.error(client, "commit_execution", "forbidden", **args)
                self.assertEqual((await call(client, "get_execution", target="returns"))["revision"], 1)
            self.assertEqual(self.count(), 1)

    async def test_transaction_writer_same_request_survives_restart_and_new_decisions(self):
        with closing(connect(self.db)) as db:
            db.execute("CREATE TABLE business(audience TEXT PRIMARY KEY, value TEXT)")

        def writer(db, receipt, rules):
            self.assertTrue(db.in_transaction)
            self.assertEqual(receipt["actor"], "Bob")
            db.executemany("INSERT INTO business VALUES (?,?)", [(r["audience"], r["decision"]) for r in rules])

        async with self.clients(writer):
            first = await self.publish()
            plan = await self.plan()
            self.assertEqual(plan["mode"], "transaction")
            args = dict(plan=plan, request_id="durable")
            receipt = await call(self.b, "commit_execution", **args)
            await self.publish("30", ["试点"], [first])
        async with self.clients(writer):
            retry = await call(self.b, "commit_execution", **args)
            self.assertEqual(retry, receipt | {"replayed": True})
            self.assertEqual(self.count("business"), 2)
            self.assertFalse((await call(self.b, "get_execution", target="returns"))["is_current"])
        async with self.clients():
            await self.error(self.b, "prepare_execution", "mode_mismatch", **self.query)
            await self.error(self.b, "commit_execution", "mode_mismatch", plan=plan, request_id="new")

    async def test_writer_rejection_rolls_back_every_row(self):
        with closing(connect(self.db)) as db:
            db.execute("CREATE TABLE business(value TEXT)")

        def reject(db, receipt, rules):
            db.execute("INSERT INTO business VALUES ('partial')")
            raise ExecutionRejected()

        async with self.clients(reject):
            await self.publish()
            plan = await self.plan()
            await self.error(self.a, "commit_execution", "mode_mismatch", plan=plan | {"mode": "snapshot"},
                             request_id="wrong")
            await self.error(self.a, "commit_execution", "execution_rejected", plan=plan, request_id="once")
            self.assertEqual(self.count("business"), 0)
            self.assertEqual((await self.plan())["expected_revision"], 0)

    async def test_first_commit_cannot_narrow_registered_scope_or_change_topic(self):
        calls = []

        def writer(db, receipt, rules):
            calls.append(receipt)

        async with self.clients(writer):
            tools = {t.name: t.annotations for t in (await self.a.list_tools()).tools}
            self.assertTrue(tools["check_execution"].readOnlyHint)
            self.assertFalse(tools["commit_execution"].readOnlyHint)
            self.assertTrue(tools["commit_execution"].idempotentHint)
            first = await self.publish()
            other = await self.publish(topic="其他")
            plan = await self.plan()
            await self.error(self.a, "prepare_execution", "scope_mismatch",
                             **(self.query | {"audiences": ["公众"]}))
            for name, patch in (("partial", {"expected_heads": {"公众": first}}),
                                ("topic", {"topic": "其他", "expected_heads": {"公众": other, "试点": other}})):
                await self.error(self.a, "check_execution", "scope_mismatch", plan=plan | patch)
                await self.error(self.a, "commit_execution", "scope_mismatch", plan=plan | patch, request_id=name)
            await self.publish("14", ["试点"], [first])
            await self.error(self.a, "commit_execution", "version_conflict", plan=plan, request_id="old")
            self.assertEqual(calls, [])
            self.assertEqual((await self.plan())["expected_revision"], 0)

    async def test_writer_cannot_commit_early_and_transient_failure_is_retryable(self):
        with closing(connect(self.db)) as db:
            db.execute("CREATE TABLE business(value TEXT)")

        def writer(db, receipt, rules):
            db.execute("INSERT INTO business VALUES ('applied')")
            if attempt == "premature":
                db.commit()
            if attempt == "error":
                raise RuntimeError("sensitive business details")

        async with self.clients(writer):
            await self.publish()
            args = dict(plan=await self.plan(), request_id="recover")
            for attempt in ("premature", "error"):
                problem = await self.error(self.a, "commit_execution", "execution_failed", **args)
                self.assertEqual(problem, {"code": "execution_failed", "retryable": True})
                self.assertEqual(self.count("business"), 0)
                self.assertEqual(self.count(), 0)
            attempt = "fixed"
            receipt = await call(self.a, "commit_execution", **args)
            self.assertFalse(receipt["replayed"])
            self.assertEqual(self.count("business"), 1)
            self.assertEqual(self.count(), 1)

    def test_writer_must_run_synchronously(self):
        async def async_writer(*args):
            pass

        def generator(*args):
            yield

        for wrong in (async_writer, generator):
            with self.assertRaisesRegex(ValueError, "synchronous"):
                ExecutionHandler(topic="退款", audiences={"公众"}, write=wrong)

    def test_invalid_plans_and_existing_database(self):
        with closing(connect(self.db)) as db:
            db.execute("DROP TABLE execution_requests")
        initialize(self.db)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.count("members"), 2)
        good = dict(project="Shop", target="ship", topic="退款", expected_revision=1,
                    expected_heads={"公众": "id"}, mode="snapshot")
        self.assertEqual(ExecutionPlan.model_validate(good).model_dump(), good)
        for invalid in ({"expected_revision": False}, {"expected_heads": {}}, {"expected_heads": {" ": "id"}},
                        {"expected_heads": {"公众": ""}}, {"expected_heads": {"g" + str(n): "x" for n in range(101)}},
                        {"topic": " "}, {"script": "never run"}):
            with self.assertRaises(ValueError):
                ExecutionPlan.model_validate(good | invalid)
