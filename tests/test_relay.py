"""Check the handoff experiment without credentials or a real LLM."""
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from experiments.relay import (
    PARAMS,
    PILOT,
    PUBLIC,
    QUERY,
    grade,
    live_role,
    run,
    schema,
    summarize,
)


class TestRelay(unittest.IsolatedAsyncioTestCase):
    async def test_scripted_control_observes_post_restart_scope(self):
        report = await run(1)
        self.assertEqual(report["mode"], "scripted")
        checks = report["checks"]
        self.assertEqual(checks["conflict"]["code"], "version_conflict")
        self.assertEqual((checks["cursor_before"], checks["cursor_after"]), (1, 2))
        self.assertEqual(checks["reconnected"], ["dev", "qa"])
        summary = report["summary"]
        self.assertEqual(summary["isolated"]["stale_roles"], 2)
        for arm in ("history", "current"):
            self.assertEqual(summary[arm]["completed_pairs"], 1)
            self.assertEqual(summary[arm]["public_errors"], 0)
            self.assertIsNone(summary[arm]["tokens"])
        for trial in report["trials"]:
            if trial["arm"] == "current":
                for result in trial["outputs"]:
                    self.assertNotIn(f'["{PILOT}", "D1"', result["messages"][0]["content"])

    def test_grader_checks_versions_omissions_and_negative_tests(self):
        public = {"version": "D1", "allow": "sms", "deny": "email"}
        pilot = {"version": "D2", "allow": "email", "deny": "sms"}
        self.assertEqual(grade("qa", {PILOT: pilot, PUBLIC: public}), [])
        self.assertIn("stale", grade("qa", {PILOT: pilot | {"version": "D1"}, PUBLIC: public}))
        self.assertIn(f"missing:{PUBLIC}", grade("qa", {PILOT: pilot}))
        self.assertIn(f"wrong_denial:{PILOT}", grade("qa", {PILOT: pilot | {"deny": "email"}, PUBLIC: public}))

    async def test_schema_applies_only_to_answer_and_does_not_bypass_grading(self):
        requests = []
        action = {"tool": "handoff_context", "audiences": [PILOT, PUBLIC]}
        wrong = {PILOT: {"allow": "email", "deny": "email", "version": "D2"},
                 PUBLIC: {"allow": "sms", "deny": "email", "version": "D1"}}

        def fake(request):
            requests.append(json.loads(request.content))
            reply = action if len(requests) == 1 else wrong
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

        snap = {"cursor": 2, "rules": [{"audience": a, "decision": v, "id": key}
                                      for a, v, key in [(PILOT, "email", "new"), (PUBLIC, "sms", "old")]]}
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake), base_url="http://localhost") as client:
            with patch("experiments.relay.call", return_value=snap):
                trace = await live_role(AsyncMock(), {"member": "qa", "pending": QUERY}, {"new": "D2", "old": "D1"},
                                        client, "fake", structured=True)
        self.assertEqual(requests[0]["response_format"], {"type": "json_object"})
        self.assertEqual(requests[1]["response_format"]["schema"], schema("qa", QUERY["audiences"]))
        self.assertEqual(PARAMS["response_format"], {"type": "json_object"})
        self.assertIn(f"wrong_denial:{PILOT}", trace["failures"])

    async def test_live_model_cannot_request_writes(self):
        def fake(request):
            action = {"tool": "publish_context", "audiences": [PILOT]}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(action)}}]})

        mcp = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake), base_url="http://localhost") as client:
            trace = await live_role(mcp, {"member": "dev", "pending": {}}, {}, client, "fake")
        self.assertEqual(trace["failures"], ["invalid_tool_request"])
        mcp.call_tool.assert_not_called()


class TestRecordedRelay(unittest.TestCase):
    def test_model_results_can_be_rescored_without_a_model(self):
        path = Path(__file__).resolve().parents[1] / "experiments" / "results" / "model.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        for trial in report["trials"]:
            self.assertEqual([out["role"] for out in trial["outputs"]], ["dev", "qa"])
            for out in trial["outputs"]:
                artifact = json.loads(out["raw"])
                self.assertEqual(out["artifact"], artifact)
                self.assertEqual(out["failures"], grade(out["role"], artifact))
        self.assertEqual(report["summary"], summarize(report["trials"]))
