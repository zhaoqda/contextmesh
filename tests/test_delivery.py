"""Exercise the disposable Login service and inspect the retained evidence."""
import asyncio
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from contextmesh import grant, initialize
from contextmesh_review.client import call, running, session
from experiments.delivery import run, snapshot
from experiments.login_contract import register_login
from experiments.relay import PILOT, PUBLIC, QUERY


class TestLoginDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_executable_delivery(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "out"
            log = await run(out)
            self.assertTrue(log["passed"])
            self.assertEqual(log["mode"], "scripted")
            self.assertEqual({k: r["exit_code"] for k, r in log["tests"].items()},
                             {"candidate": 0, "pilot_sms": 1, "public_email": 1, "restored": 0, "committed": 0})
            for name, entry in log["attempts"].items():
                self.assertEqual(entry["unchanged"], name != "commit", name)
            self.assertEqual(len(log["releases"]), 1)
            self.assertTrue(log["attempts"]["lost_ack_retry"]["response"]["replayed"])
            self.assertEqual(log["attempts"]["after_confirmation"]["response"]["current"][PILOT]["version"], "D3")
            self.assertEqual(log["attempts"]["missing_id"]["response"]["issues"][0]["field"],
                             ["dev", PILOT, "decision_id"])
            for info in log["roles"].values():
                self.assertEqual(info["saved_cursor"], 2)
                self.assertEqual(info["pending_after_conflict"]["cursor"], 3)

    async def test_opt_in_only_and_concurrent_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "login.sqlite3"
            initialize(db)
            key = grant(db, "Login", "pm")
            with running(db) as url:
                async with session(url, key) as normal:
                    self.assertNotIn("apply_login", [tool.name for tool in (await normal.list_tools()).tools])
                    first = await call(normal, "publish_context", **QUERY, decision="sms", source="评审")
            references = {a: {"decision_id": first["id"], "version": "D1"} for a in QUERY["audiences"]}
            payload = {"project": "Login", "expected_versions": references,
                       "dev": {a: r | {"method": "sms"} for a, r in references.items()},
                       "qa": {a: r | {"allow": "sms", "deny": "email"} for a, r in references.items()}}
            with running(db, register_tools=register_login) as url:
                async with session(url, key) as a, session(url, key) as b:
                    results = await asyncio.gather(*(call(c, "apply_login", request_id="same", payload=payload)
                                                     for c in (a, b)))
                    self.assertEqual(sum(bool(r.get("replayed")) for r in results), 1)
                    self.assertEqual({r["release"] for r in results}, {1})
                    before = snapshot(db)
                    await call(a, "withdraw_context", id=first["id"])
                    reply = await b.call_tool("apply_login", {"request_id": "new", "payload": payload})
                    self.assertTrue(reply.isError)
                    self.assertEqual(reply.structuredContent["error"]["current"], {PILOT: None, PUBLIC: None})
                    self.assertEqual(snapshot(db), before)
                grant(db, "Login", "pm", "reader")
                async with httpx.AsyncClient(trust_env=False) as http:
                    response = await http.get(url, headers={"Authorization": "Bearer " + key})
                self.assertEqual(response.status_code, 401)

    def test_saved_outputs_match_run(self):
        folder = Path(__file__).resolve().parents[1] / "experiments/evidence/login"
        log = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(log["passed"])
        self.assertEqual(log["mode"], "model")
        for name, expected in log["output_sha256"].items():
            self.assertEqual(hashlib.sha256((folder / name).read_bytes()).hexdigest(), expected, name)
        for role in ("dev", "qa"):
            info = log["roles"][role]
            output = json.loads((folder / (role + ".json")).read_text(encoding="utf-8"))
            answer = json.loads(info["model_trace"]["output"]["raw"])
            for group, item in output.items():
                self.assertIn(item.pop("decision_id"), log["preflight"]["versions"])
                self.assertEqual(item, answer[group])
