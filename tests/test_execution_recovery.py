"""Abrupt process loss during an authenticated MCP transaction."""
import asyncio
import multiprocessing
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from contextmesh import connect, grant, initialize
from contextmesh_execution import ExecutionHandler
from contextmesh_review.client import call, running, session


def _write(db, receipt, rules):
    db.execute("INSERT INTO refunds VALUES (?, ?)", (receipt["request_id"], rules[0]["decision"]))


def _server(path, writer=_write):
    handler = ExecutionHandler(topic="退款", audiences={"公众"}, write=writer)
    return running(path, execution_handlers={("Shop", "returns"): handler})


def _crash_worker(path, key, request):
    def crash(db, receipt, rules):
        _write(db, receipt, rules)
        os._exit(73)  # Only in the spawned process. Skip rollback and all Python cleanup.

    async def commit():
        with _server(path, crash) as url:
            async with session(url, key) as client:
                await call(client, "commit_execution", **request)

    asyncio.run(commit())


class TestExecutionRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_process_loss_after_write_before_commit(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "recovery.db"
        initialize(path)
        key = grant(path, "Shop", "Alice")
        with closing(connect(path)) as db, db:
            db.execute("CREATE TABLE refunds (request_id TEXT, decision TEXT)")
        with _server(path) as url:
            async with session(url, key) as client:
                scope = {"topic": "退款", "audiences": ["公众"]}
                await call(client, "publish_context", decision="14", source="approved", **scope)
                prepared = await call(client, "prepare_execution", target="returns", **scope)
                request = {"plan": prepared["plan"], "request_id": "refund1"}

        child = multiprocessing.get_context("spawn").Process(target=_crash_worker, args=(path, key, request))
        child.start()
        try:
            await asyncio.to_thread(child.join, 20)
            self.assertEqual(child.exitcode, 73)
        finally:
            if child.is_alive():
                child.kill()
                child.join()
            child.close()

        with _server(path) as url:
            with closing(connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM refunds").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM execution_requests").fetchone()[0], 0)
            async with session(url, key) as client:
                receipt = await call(client, "commit_execution", **request)
                self.assertEqual((receipt["code"], receipt["revision"], receipt["replayed"]), ("committed", 1, False))
                retry = await call(client, "commit_execution", **request)
                self.assertEqual(retry, receipt | {"replayed": True})
        with closing(connect(path)) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM refunds")], [("refund1", "14")])
            self.assertEqual(db.execute("SELECT count(*) FROM execution_requests").fetchone()[0], 1)
