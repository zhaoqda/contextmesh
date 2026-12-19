"""Exercise the execution CLI against the shipped HTTP service and untrusted input files."""
import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from contextmesh import connect, grant, initialize
from contextmesh_execution import ExecutionHandler
from contextmesh_review.client import call, running, session
from contextmesh_review.execution_cli import add_parser, run


class TestExecutionCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "pool.sqlite3"
        self.file = Path(tmp.name) / "plan.json"
        initialize(self.db)
        self.key = grant(self.db, "Shop", "editor")
        self.parser = argparse.ArgumentParser()
        add_parser(self.parser.add_subparsers(dest="command", required=True))

    def invoke(self, url, *args, error=None):
        parsed = self.parser.parse_args(["execution", *map(str, args), "--url", url])
        out = io.StringIO()
        with patch.dict(os.environ, {"CONTEXTMESH_TOKEN": self.key}), redirect_stdout(out):
            if error:
                with self.assertRaises(SystemExit) as exc:
                    asyncio.run(run(parsed))
                self.assertNotEqual(exc.exception.code, 0)
            else:
                asyncio.run(run(parsed))
        self.assertNotIn(self.key, out.getvalue())
        data = json.loads(out.getvalue())
        if error:
            self.assertEqual(data["error"]["code"], error)
        return data

    def publish(self, url, old=None):
        async def create():
            async with session(url, self.key) as client:
                return await call(client, "publish_context", topic="退款", decision="7" if old else "14",
                                  audiences=["公众"] if old else ["公众", "试点"], source="批准",
                                  replaces=[old] if old else [])
        return asyncio.run(create())["id"]

    def prepare(self, url, **kwargs):
        return self.invoke(url, "prepare", "--topic", "退款", "--target", "refund",
                           "--audience", "公众", "--audience", "试点", "--out", self.file, **kwargs)

    def test_review_commit_retry_and_read(self):
        with running(self.db) as url:
            first = self.publish(url)
            preview = self.prepare(url)
            original = self.file.read_bytes()
            saved = json.loads(original)
            self.assertEqual(saved, {"plan": preview["plan"], "request_id": preview["request_id"]})
            self.assertEqual(saved["plan"]["mode"], "snapshot")
            self.assertEqual(saved["plan"]["expected_heads"], {"公众": first, "试点": first})
            self.assertNotIn(self.key.encode(), original)
            self.assertNotIn(url.encode(), original)
            if os.name == "posix":
                self.assertEqual(self.file.stat().st_mode & 0o077, 0)
            self.prepare(url, error="file_exists")
            self.invoke(url, "commit", self.file, error="confirmation_required")
            check = self.invoke(url, "check", self.file)
            self.assertEqual(check["code"], "ready")
            self.assertEqual(check["plan"], saved["plan"])
            self.assertEqual(len(check["rules"]), 2)
            self.assertTrue(check["can_commit"])
            result = self.invoke(url, "commit", self.file, "--confirm")
            self.assertEqual(result["request_id"], saved["request_id"])
            self.assertEqual(result["target"], "refund")
            self.assertEqual(result["revision"], 1)
            again = self.invoke(url, "commit", self.file, "--confirm")
            self.assertEqual(again, result | {"replayed": True})
            self.assertEqual(self.file.read_bytes(), original)
            current = self.invoke(url, "get", "--target", "refund")
            self.assertEqual(current["latest_revision"], 1)
            self.assertTrue(current["is_current"])
            self.assertEqual(current, self.invoke(url, "get", "--target", "refund", "--revision", 1))

    def test_installed_demo_uses_temporary_business_database(self):
        out = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
            asyncio.run(run(self.parser.parse_args(["execution", "demo"])))
        self.assertEqual(json.loads(out.getvalue()), {
            "check": "ready", "blocked": "version_conflict", "changed_audiences": ["试点"],
            "rows_after_conflict": 0, "mode": "transaction", "refund_days": {"公众": 7, "试点": 14},
            "revision": 1, "retry_replayed": True, "is_current": True,
        })

    def test_lost_reply_reuses_request_and_does_not_execute_writer_twice(self):
        @asynccontextmanager
        async def lose_reply(url, token):
            async with session(url, token) as client:
                yield client
            raise OSError(f"private transport details {token}")

        def write(db, receipt, rules):
            db.execute("CREATE TABLE IF NOT EXISTS written(request_id TEXT)")
            db.execute("INSERT INTO written VALUES(?)", (receipt["request_id"],))

        handler = ExecutionHandler(topic="退款", audiences={"公众", "试点"}, write=write)
        with running(self.db, execution_handlers={("Shop", "refund"): handler}) as url:
            self.publish(url)
            plan = self.prepare(url)
            self.assertEqual(plan["plan"]["mode"], "transaction")
            saved = self.file.read_bytes()
            with patch("contextmesh_review.execution_cli.session", lose_reply):
                self.invoke(url, "commit", self.file, "--confirm", error="connection_error")
            self.assertEqual(self.file.read_bytes(), saved)
            result = self.invoke(url, "commit", self.file, "--confirm")
            self.assertTrue(result["replayed"])
            self.assertEqual(result["request_id"], plan["request_id"])
            with closing(connect(self.db)) as db:
                rows = [row[0] for row in db.execute("SELECT request_id FROM written")]
                self.assertEqual(rows, [plan["request_id"]])

    def test_changed_after_review_prints_structured_conflict_without_replanning(self):
        with running(self.db) as url:
            old = self.publish(url)
            self.prepare(url)
            original = self.file.read_bytes()
            self.invoke(url, "check", self.file)
            new = self.publish(url, old)
            error = self.invoke(url, "commit", self.file, "--confirm", error="version_conflict")
            self.assertIn(new, json.dumps(error))
            self.assertEqual(original, self.file.read_bytes())

    def test_confirmation_and_file_validation_precede_network(self):
        url = "http://localhost:8787/mcp"
        with patch("contextmesh_review.execution_cli.session") as connect:
            self.invoke(url, "commit", self.file, error="confirmation_required")
            plan = {"project": "Shop", "target": "refund", "topic": "退款", "mode": "snapshot",
                    "expected_revision": 0, "expected_heads": {"公众": "d1"}}
            saved = {"request_id": "r", "plan": plan}
            duplicate = json.dumps(saved).replace('"r"', '"r","request_id":"other"')
            for text in ("{}", "null", duplicate, json.dumps(saved | {"url": "https://other.example"}),
                         json.dumps(saved | {"token": "other"}), json.dumps({"plan": plan}),
                         json.dumps(saved | {"plan": plan | {"url": "https://other.example"}})):
                self.file.write_text(text, encoding="utf-8")
                self.invoke(url, "commit", self.file, "--confirm", error="invalid_request")
            self.invoke("http://example.org", "get", "--target", "refund", error="invalid_connection")
            connect.assert_not_called()

    def test_console_entry_requires_full_confirmation_flag(self):
        for flags in ([], ["--conf"]):
            result = subprocess.run([sys.executable, "-m", "contextmesh", "execution", "commit", str(self.file), *flags],
                                    text=True, capture_output=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            if not flags:
                self.assertEqual(json.loads(result.stdout)["error"]["code"], "confirmation_required")
            else:
                self.assertIn("--conf", result.stderr)
