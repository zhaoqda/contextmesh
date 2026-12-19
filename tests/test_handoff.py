"""Contract tests over Streamable HTTP with distinct project identities."""
import asyncio
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx

from contextmesh import connect, grant, initialize, initialize_search, set_alias
from contextmesh_review.client import call, running, session

ROOT = Path(__file__).resolve().parents[1]


class TestHandoff(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "pool.sqlite3"
        initialize(self.db)
        self.alice_key = grant(self.db, "Login", "Alice")
        self.bob_key = grant(self.db, "Login", "Bob")
        self.base = dict(topic="登录", audiences=["试点", "公众"], decision="短信", source="评审 #1")

    @asynccontextmanager
    async def clients(self):
        with running(self.db) as self.url:
            async with session(self.url, self.alice_key) as self.a, session(self.url, self.bob_key) as self.b:
                yield

    async def publish(self, **changes):
        return await call(self.a, "publish_context", **(self.base | changes))

    async def fork(self):
        first = await self.publish()
        second = await self.publish(audiences=["试点"], decision="邮箱", replaces=first["id"])
        return first, second

    async def test_fork_merge_and_retry(self):
        async with self.clients():
            first, second = await self.fork()
            parents = [second["id"], first["id"]]
            groups = ["公众", "试点", "新成员", "试点"]
            merged = await self.publish(audiences=groups, decision="统一邮箱", replaces=parents)
            self.assertEqual(merged["replaces"], sorted(parents))
            self.assertEqual(merged["audiences"], sorted(set(groups)))
            retry = await self.publish(audiences=groups[::-1], decision="统一邮箱", replaces=parents[::-1])
            self.assertEqual(retry["id"], merged["id"])
            hits = await call(self.b, "search_context", audience="试点")
            self.assertEqual([r["id"] for r in hits], [merged["id"]])
            self.assertEqual(hits[0]["active_audiences"], merged["audiences"])
            self.assertEqual((await call(self.b, "recent_context"))[0], hits[0])
            for parent, audience in ((first, "公众"), (second, "试点")):
                result = await call(self.b, "check_reference", id=parent["id"], audience=audience)
                self.assertEqual(result["current"]["id"], merged["id"])

    async def test_structured_merge_conflict(self):
        async with self.clients():
            first, second = await self.fork()
            reply = await self.b.call_tool("publish_context", self.base | {"replaces": [first["id"]]})
            self.assertTrue(reply.isError)
            error = reply.structuredContent["error"]
            self.assertEqual(error["code"], "version_conflict")
            self.assertEqual(error["unexpected_ids"], [second["id"]])
            self.assertIn({"audience": "试点", "current_id": second["id"], "author": "Alice"}, error["current_heads"])
            reply = await self.b.call_tool("publish_context", self.base | {
                "audiences": ["新成员"], "replaces": [first["id"]]})
            self.assertTrue(reply.isError)
            self.assertEqual(reply.structuredContent["error"]["unused_replaces"], [first["id"]])
            self.assertEqual(len(await call(self.b, "recent_context")), 2)
            self.assertEqual(await call(self.b, "search_context", audience="新成员"), [])

    async def test_concurrent_revision(self):
        async with self.clients():
            first = await self.publish()
            self.assertEqual((await self.publish())["id"], first["id"])
            update = self.base | {"audiences": ["试点"], "decision": "邮箱", "replaces": first["id"]}
            replies = await asyncio.gather(*(c.call_tool("publish_context", update) for c in (self.a, self.b)))
            self.assertEqual(sum(reply.isError for reply in replies), 1)
            winner = next(r.structuredContent for r in replies if not r.isError)
            conflict = next(r.structuredContent["error"] for r in replies if r.isError)
            self.assertEqual(conflict["current_heads"], [
                {"audience": "试点", "current_id": winner["id"], "author": winner["author"]}])

    async def test_restart_recovery(self):
        async with self.clients():
            first, second = await self.fork()
        async with self.clients():
            history = await call(self.b, "recent_context")
            self.assertEqual([r["id"] for r in history], [second["id"], first["id"]])
            self.assertEqual(history[0]["replaces"], [first["id"]])
            self.assertEqual(history[1]["active_audiences"], ["公众"])

    async def test_handoff_uses_scoped_ancestry_after_merge(self):
        async with self.clients():
            first, second = await self.fork()
            merged = await self.publish(audiences=["公众", "试点", "访客"], decision="统一用扫码登录",
                                        replaces=[second["id"], first["id"]], phrase="扫码登录")
            result = await call(self.b, "handoff_context", audiences=["公众", "试点", "访客"])
            lineage = {r["audience"]: [v["id"] for v in r["previous"]] for r in result["rules"]}
            self.assertEqual(lineage, {"公众": [first["id"]], "试点": [second["id"], first["id"]], "访客": []})
            self.assertEqual({r["id"] for r in result["rules"]}, {merged["id"]})
            self.assertEqual((await call(self.b, "handoff_context", audiences=["公众"], topic="支付"))["rules"], [])
            with self.assertRaises(ValueError):
                await self.publish(topic="新主题", decision="短信", phrase="密码")

    async def test_current_only_handoff_preserves_scope_and_cursor(self):
        async with self.clients():
            first, second = await self.fork()
            query = {"audiences": ["试点", "公众"], "topic": "登录"}
            full = await call(self.b, "handoff_context", **query)
            compact = await call(self.b, "handoff_context", **query, include_history=False)
            self.assertTrue(any(rule["previous"] for rule in full["rules"]))
            self.assertEqual(compact, full | {"rules": [r | {"previous": []} for r in full["rules"]]})
            self.assertEqual({r["audience"]: r["id"] for r in compact["rules"]},
                             {"试点": second["id"], "公众": first["id"]})

    async def test_alias_across_reads_and_writes(self):
        async with self.clients():
            first = await self.publish()
            set_alias(self.db, "Login", "首批客户", "试点")
            event = await call(self.b, "handoff_context", audiences=["首批客户"])
            self.assertEqual(event["audiences"], {"首批客户": "试点"})
            self.assertEqual((await call(self.b, "search_context", audience="首批客户"))[0]["id"], first["id"])
            self.assertEqual((await call(self.b, "check_reference", id=first["id"],
                                         audience="首批客户"))["status"], "current")
            second = await self.publish(audiences=["首批客户"], decision="邮箱", replaces=first["id"])
            self.assertEqual(second["audiences"], ["试点"])
            report = await call(self.b, "review_checklist", items=[
                {"item_id": "X", "audience": "首批客户", "reference_id": first["id"]}])
            self.assertEqual(report["items"][0]["current_id"], second["id"])
            with self.assertRaises(ValueError):
                set_alias(self.db, "Login", "公众", "试点")
            with self.assertRaises(ValueError):
                set_alias(self.db, "Login", "首批客户", "公众")
            set_alias(self.db, "Login", "首批客户", None)
            self.assertEqual(await call(self.b, "search_context", audience="首批客户"), [])

    async def test_reader_cannot_write_even_after_token_rotation(self):
        async with self.clients():
            first = await self.publish()
            grant(self.db, "Login", "Alice", "reader")
            key = grant(self.db, "Login", "Alice")
            async with session(self.url, key) as reader:
                self.assertEqual((await call(reader, "handoff_context", audiences=["试点"]))["role"], "reader")
                with self.assertRaisesRegex(ValueError, "Editor token required"):
                    await call(reader, "withdraw_context", id=first["id"])
                with self.assertRaisesRegex(ValueError, "Editor token required"):
                    await call(reader, "publish_context", **(self.base | {"topic": "支付"}))
                self.assertEqual(len(await call(reader, "recent_context")), 1)

    async def test_change_cursor_and_idempotent_withdrawal(self):
        async with self.clients():
            first, second = await self.fork()
            snapshot = await call(self.b, "handoff_context", audiences=["公众"])
            await self.publish(audiences=["试点"], decision="邮箱", replaces=first["id"])
            for _ in range(2):
                await call(self.a, "withdraw_context", id=first["id"])
            feed = await call(self.b, "context_changes", after=snapshot["cursor"])
            self.assertEqual([r["kind"] for r in feed["events"]], ["withdrawn"])
            self.assertEqual(feed["events"][0]["audiences"], ["公众"])
            self.assertEqual((await call(self.b, "context_changes", after=feed["cursor"]))["events"], [])
            self.assertEqual((await call(self.b, "context_changes"))["events"][1]["decision_id"], second["id"])
            with self.assertRaises(ValueError):
                await call(self.b, "context_changes", after=feed["cursor"] + 1)

    async def test_project_isolation(self):
        async with self.clients():
            first = await self.publish(decision="短信验证码")
            outsider = grant(self.db, "Other", "Alice")
            async with session(self.url, outsider) as x:
                for query in ("", "短信", "验证码"):
                    self.assertEqual(await call(x, "search_context", query=query), [])
                self.assertEqual(await call(x, "recent_context"), [])
                self.assertEqual((await call(x, "context_changes"))["events"], [])
                self.assertEqual((await call(x, "handoff_context", audiences=["公众"]))["rules"], [])
                args = dict(id=first["id"], audience="公众")
                self.assertEqual((await call(x, "check_reference", **args))["status"], "unknown_reference")
                report = await call(x, "review_checklist", items=[
                    {"item_id": "X", "reference_id": first["id"], "audience": "公众"}])
                self.assertEqual(report["items"][0]["status"], "unknown_reference")
                self.assertEqual(report["decisions"], {})
                reply = await x.call_tool("publish_context", self.base | {"replaces": [first["id"]]})
                self.assertTrue(reply.isError)
                self.assertTrue(all(r["author"] is None for r in reply.structuredContent["error"]["current_heads"]))

    async def test_withdraw(self):
        async with self.clients():
            first, second = await self.fork()
            with self.assertRaises(ValueError):
                await call(self.b, "withdraw_context", id=second["id"])
            await call(self.a, "withdraw_context", id=second["id"])
            self.assertEqual(await call(self.b, "search_context", audience="试点"), [])
            report = await call(self.b, "review_checklist", items=[
                {"item_id": "case", "reference_id": first["id"], "audience": "试点"}])
            self.assertEqual(report["items"][0]["status"], "no_current_rule")
            self.assertEqual(report["decisions"], {})
            self.assertTrue((await call(self.b, "recent_context"))[0]["withdrawn"])

    async def test_revoke(self):
        async with self.clients():
            subprocess.run([sys.executable, str(ROOT / "contextmesh.py"), "--db", str(self.db),
                            "revoke", "Login", "Alice"], check=True)
            with httpx.Client(trust_env=False) as client:
                self.assertEqual(client.get(self.url, headers={"Authorization": "Bearer " + self.alice_key}).status_code, 401)
            self.assertEqual(await call(self.b, "recent_context"), [])

    async def test_review_checklist(self):
        async with self.clients():
            first, second = await self.fork()
            items = [{"item_id": str(i), "reference_id": key, "audience": audience}
                     for i, (key, audience) in enumerate([
                         (first["id"], "试点"), (first["id"], "公众"), (None, None),
                         (first["id"], "其他"), (second["id"], "试点")])]
            report = await call(self.b, "review_checklist", items=items)
            self.assertEqual(report["counts"], {"needs_review": 1, "current": 2, "unresolved": 2})
            self.assertEqual([r["item_id"] for r in report["items"]], [r["item_id"] for r in items])
            self.assertEqual([r["status"] for r in report["items"]],
                             ["needs_review", "current", "missing_evidence", "scope_mismatch", "current"])
            self.assertEqual(report["items"][2]["missing"], ["audience", "reference_id"])
            self.assertEqual(set(report["decisions"]), {first["id"], second["id"]})
            self.assertEqual(report["decisions"][report["items"][0]["current_id"]], second)
            for invalid in ([], [items[0]] * 101, [{"item_id": " "}], [{"item_id": "T1", "body": "..."}]):
                with self.assertRaises(ValueError):
                    await call(self.b, "review_checklist", items=invalid)

    async def test_pagination_at_equal_timestamps(self):
        async with self.clients():
            ids = []
            for i in range(52):
                row = await self.publish(topic=f"验收规则{i}", audiences=[" B ", "A", "B"])
                ids.append(row["id"])
            feed = await call(self.b, "context_changes")
            self.assertTrue(feed["has_more"])
            self.assertEqual(feed["cursor"], 50)
            tail = await call(self.b, "context_changes", after=feed["cursor"])
            self.assertEqual([e["seq"] for e in tail["events"]], [51, 52])
            self.assertFalse(tail["has_more"])
            with closing(connect(self.db)) as db, db:
                db.execute("UPDATE decisions SET created='2026-01-01'")
            for query in ("", "验收规则"):
                first = await call(self.b, "search_context", query=query)
                next_page = await call(self.b, "search_context", query=query, offset=50)
                self.assertEqual([len(first), len(next_page)], [50, 2])
                self.assertEqual([r["id"] for r in first + next_page], sorted(ids))
                self.assertTrue(all(r["active_audiences"] == ["A", "B"] for r in first + next_page))
                self.assertEqual(await call(self.b, "search_context", query=query, offset=52), [])

    async def test_literal_search_and_active_scopes(self):
        async with self.clients():
            first = await self.publish(topic="登录验证", audiences=["企业试点", "公众注册"],
                                       decision='短信验证码 OR "ABC" 100%_!', source="评审记录")
            for query in ("短信", "验证码", ' "abc" ', "OR ", "100%_", "录 企业", "公众注册"):
                self.assertEqual([r["id"] for r in await call(self.b, "search_context", query=query)], [first["id"]])
            second = await self.publish(topic="登录验证", audiences=["企业试点"], decision="邮箱",
                                        replaces=[first["id"]])
            self.assertEqual(await call(self.b, "search_context", query="验证码", audience="企业试点"), [])
            self.assertEqual([r["id"] for r in await call(self.b, "search_context", query="企业试点")], [second["id"]])
            await call(self.a, "withdraw_context", id=second["id"])
            self.assertEqual(await call(self.b, "search_context", query="企业试点"), [])



class TestStorage(unittest.TestCase):
    def test_upgrade_existing_history_and_search_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            with closing(connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE decisions(id TEXT PRIMARY KEY, project TEXT, author TEXT, topic TEXT,
                      audiences TEXT, decision TEXT, source TEXT, replaces TEXT REFERENCES decisions(id),
                      created TEXT, withdrawn INTEGER);
                    CREATE TABLE active(project TEXT, topic TEXT, audience TEXT, id TEXT, PRIMARY KEY(project,topic,audience));
                    INSERT INTO decisions VALUES ('d1','P','a','登录','["公众"]','短信','初版',NULL,'1',0),
                      ('d2','P','b','登录','["公众"]','邮箱验证码','新版','d1','2',0);
                    INSERT INTO active VALUES ('P','登录','公众','d2');
                """)
            indexed = initialize(path)
            initialize(path)
            with closing(connect(path)) as db:
                self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM scope_parents")], [("d2", "公众", "d1")])
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM revision_parents")], [("d2", "d1")])
                if indexed:
                    self.assertEqual([r[0] for r in db.execute(
                        "SELECT decision_id FROM scope_search WHERE body MATCH ?", ('"验证码"',))], ["d2"])

    def test_wal_reader_keeps_snapshot_during_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wal.sqlite3"
            initialize(path)
            with closing(connect(path)) as reader:
                reader.execute("BEGIN")
                self.assertEqual(reader.execute("SELECT count(*) FROM members").fetchone()[0], 0)
                grant(path, "P", "Ada")
                self.assertEqual(reader.execute("SELECT count(*) FROM members").fetchone()[0], 0)
                reader.rollback()
                self.assertEqual(reader.execute("SELECT count(*) FROM members").fetchone()[0], 1)

    def test_fresh_database_without_trigram(self):
        class NoTrigram(sqlite3.Connection):
            def execute(self, sql, *params):
                if "CREATE VIRTUAL TABLE" in sql:
                    raise sqlite3.OperationalError("no such tokenizer: trigram")
                return super().execute(sql, *params)

        with closing(sqlite3.connect(":memory:", factory=NoTrigram)) as db:
            self.assertFalse(initialize_search(db))
