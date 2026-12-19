"""Regression checks for the model-grounded, policy-derived business QA path."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from experiments.business import parse, settings, trial, verify_behavior
from experiments.business_cases import CASES, GROUPS, Case, errors, schedule
from experiments.business_qa import assertions, derive, policy_format, policy_prompt
from experiments.business_qa_probe import verify_probe
from experiments.business_report import build
from experiments.business_score import score, verify

EVIDENCE = Path(__file__).resolve().parents[1] / "experiments/evidence/business"


class TestDerivedQA(unittest.TestCase):
    def test_refund_includes_last_day_rollout_excludes_threshold_and_raw_access_is_denied(self):
        self.assertEqual(assertions("refund", 7), [0, 0])
        self.assertEqual(assertions("refund", 14), [1, 0])
        self.assertEqual(assertions("refund", 30), [1, 1])
        self.assertEqual(assertions("rollout", 5), [0, 0])
        self.assertEqual(assertions("rollout", 25), [1, 0])
        self.assertEqual(assertions("rollout", 50), [1, 1])
        self.assertEqual(assertions("access", 0), [0, 0])
        self.assertEqual(assertions("access", 1), [1, 0])
        self.assertEqual(assertions("access", 2), [1, 1])

    def test_bad_evidence_never_gets_replaced_by_expected_answers(self):
        case = next(c for c in CASES if c.key == "refund-rollback")
        evidence = {"A": {"version": 2, "value": 7}, "B": {"version": 1, "value": 30},
                    "C": {"version": 1, "value": 30}}
        with patch.object(Case, "answer", side_effect=AssertionError("grading data must not be used")):
            actual = derive("refund", evidence)
        self.assertEqual(errors(case, "qa", actual), ["stale", "version"])
        evidence["B"] = {"version": 3, "value": 14}
        self.assertEqual(errors(case, "qa", derive("refund", evidence)), ["behavior"])
        for row in (None, {"version": True, "value": 30}, {"version": 3}, {"version": 3, "value": 8},
                    {"version": 3, "value": 30, "extra": 0}, {"version": 3, "value": 30.0}):
            bad = derive("refund", evidence | {"B": row})
            self.assertEqual(errors(case, "qa", bad), ["fields"])
        self.assertIsNone(derive("refund", {}))
        self.assertIsNone(derive("refund", parse('{"A":1,"A":2}')))

    def test_paired_model_run_and_rejection_of_mixed_modes(self):
        path = EVIDENCE / "qa-paired.jsonl"
        result = score(path)
        self.assertEqual(result, json.loads((EVIDENCE / "qa-paired.json").read_text(encoding="utf-8")))
        self.assertTrue(result["qa_policy"])
        self.assertEqual([arm["scored"] for arm in result["arms"].values()], [12, 12])
        html = build([path])
        self.assertIn("测试模型独立提取版本和参数", html)
        self.assertIn("模型依据", html)
        self.assertIn("策略预期", html)

        rows = path.read_text(encoding="utf-8").splitlines()
        row = json.loads(rows[-1])
        del row["qa_policy"]
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "mixed.jsonl"
            bad.write_text("\n".join([*rows[:-1], json.dumps(row)]), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "mixed QA modes"):
                score(bad)

    def test_replay_saved_model_diagnostic(self):
        path = EVIDENCE / "qa-policy.jsonl"
        result = verify_probe(path)
        self.assertEqual(result["current"], {"tasks": 12, "model_only": 0, "policy": 12, "stale": 0})
        self.assertEqual(result["note"], {"tasks": 12, "model_only": 0, "policy": 6, "stale": 3})
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows[0]["derived"]["A"][1] = bool(rows[0]["derived"]["A"][1])
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "tampered.jsonl"
            bad.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "incorrect derived"):
                verify_probe(bad)

    def test_hold_developer_first_answers_fixed_for_offline_comparison(self):
        # Pair answers by task and arm only. This does not execute a delivery or count retries.
        source = (EVIDENCE / "qwen4.jsonl").read_text(encoding="utf-8").splitlines()
        probe = (EVIDENCE / "qa-policy.jsonl").read_text(encoding="utf-8").splitlines()
        evidence = {(r["case"], r["arm"]): parse(r["reply"]["raw"]) for r in map(json.loads, probe)}
        matched = {"note": 0, "current": 0}
        for (case, arm), row in zip(schedule(), map(json.loads, source), strict=True):
            self.assertEqual((case.key, arm), (row["case"], row["arm"]))
            dev = parse(row["roles"]["dev"]["calls"][0]["raw"])
            qa = derive(case.domain, evidence[case.key, arm])
            if not errors(case, "dev", dev) and not errors(case, "qa", qa):
                self.assertEqual(verify_behavior(case, {"dev": dev, "qa": qa}), 6)
                matched[arm] += 1
        self.assertEqual(matched, {"note": 1, "current": 8})


class TestPolicyHandoff(unittest.IsolatedAsyncioTestCase):
    async def test_same_value_from_old_version_blocks_writes_even_after_repair(self):
        case = next(c for c in CASES if c.key == "refund-rollback")
        params = settings("test-model", False)
        row = {"case": case.key, "arm": "note", "mode": "local", "params": params, "qa_policy": True}
        stale = {"A": {"version": 2, "value": 7}, "B": {"version": 1, "value": 30},
                 "C": {"version": 1, "value": 30}}

        def fake(request):
            is_qa = json.loads(request.content)["response_format"]["type"] == "json_schema"
            value = stale if is_qa else case.answer("dev")
            return httpx.Response(200, json={"model": "test-model", "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps(value)}}]})

        with tempfile.TemporaryDirectory() as folder:
            async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
                await trial(Path(folder) / "test.db", http, "http://localhost/v1/chat/completions", params,
                            case, "note", row)
        self.assertEqual(row["writes"], 0)
        self.assertNotIn("receipt", row)
        self.assertEqual(len(row["roles"]["qa"]["calls"]), 2)
        result = verify(row, case, "note")
        self.assertTrue(result["stale"])
        self.assertFalse(result["final"])

    async def test_independent_qa_repair_and_commit(self):
        case = next(c for c in CASES if c.key == "access-single")
        requests = []
        evidence = {"A": {"version": 2, "value": 0}, "B": {"version": 1, "value": 1},
                    "C": {"version": 1, "value": 1}}

        def fake(request):
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                value = {"A": [2, 0], "B": [1, 1], "C": [1, 1]}
            elif len(requests) == 2:
                value = evidence | {"A": {"version": 2, "value": 1}}
            else:
                value = evidence
            return httpx.Response(200, json={"model": "test-model", "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps(value)}}]})

        params = settings("test-model", False)
        row = {"case": case.key, "arm": "current", "mode": "local", "params": params, "qa_policy": True}
        with tempfile.TemporaryDirectory() as folder:
            async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
                await trial(Path(folder) / "test.db", http, "http://localhost/v1/chat/completions", params,
                            case, "current", row)
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0]["response_format"], {"type": "json_object"})
        self.assertEqual(requests[1]["response_format"], policy_format())
        schema = requests[1]["response_format"]["json_schema"]["schema"]
        self.assertEqual(set(schema["required"]), set(GROUPS))
        for group in schema["properties"].values():
            self.assertEqual(group["properties"], {"version": {"type": "integer"}, "value": {"type": "integer"}})
        records = "A 采用D2，参数为0。B 采用D1，参数为1。C 采用D1，参数为1。"
        self.assertEqual(requests[1]["messages"], [{"role": "user", "content": policy_prompt("access", records)}])
        self.assertEqual(len(requests[2]["messages"]), 3)
        self.assertEqual(row["roles"]["qa"]["calls"][0]["failures"], ["behavior"])
        result = verify(row, case, "current")
        self.assertFalse(result["first"])
        self.assertTrue(result["final"])
        self.assertEqual(result["reworks"], 1)
        self.assertEqual(row["receipt"]["committed"], 6)
        row["roles"]["qa"]["calls"][-1]["derived"]["A"][2] = 1
        with self.assertRaisesRegex(RuntimeError, "incorrect derived"):
            verify(row, case, "current")
