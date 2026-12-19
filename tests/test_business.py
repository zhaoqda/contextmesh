"""Deterministic business-case, transport and integrity tests. Never invoke a hosted model."""
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

from contextmesh import connect, grant, initialize
from contextmesh_review.client import call, running, session
from experiments.business import apply, infer, parse, remote_config, settings, trial
from experiments.business_cases import (
    ARMS,
    CASES,
    DOMAINS,
    GROUPS,
    ROLES,
    errors,
    evaluate,
    prompt,
    render,
    schedule,
)
from experiments.business_score import score

EVIDENCE = Path(__file__).resolve().parents[1] / "experiments/evidence/business"


class TestBusinessRules(unittest.TestCase):
    def test_order_and_independent_oracles(self):
        self.assertEqual(len(CASES), 12)
        self.assertEqual(len({c.key for c in CASES}), 12)
        self.assertEqual([arm for _, arm in schedule()[::2]], list(ARMS) * 6)
        for case in CASES:
            heads = {}
            for i, (groups, _) in enumerate(case.changes, 1):
                heads.update(dict.fromkeys(groups, i))
            self.assertEqual(tuple(heads[g] for g in GROUPS), case.heads)
            for role in ROLES:
                prompts = [prompt(case, role, render(case, arm)).split("\n")[0] for arm in ARMS]
                self.assertEqual(*prompts)
                self.assertEqual(errors(case, role, case.answer(role)), [])
        for domain, rule in DOMAINS.items():
            for i, value in enumerate(rule.levels):
                self.assertEqual(evaluate(domain, value), list(rule.expected[i]))
        self.assertEqual(evaluate("refund", 30), [1, 1])
        self.assertEqual(evaluate("rollout", 25), [1, 0])
        self.assertEqual(evaluate("access", 1), [1, 0])

    def test_hosted_reasoning_profile_does_not_force_temperature(self):
        params = settings("model", remote=True, reasoning=True)
        self.assertEqual(params["reasoning_effort"], "low")
        self.assertEqual(params["max_completion_tokens"], 512)
        self.assertNotIn("temperature", params)
        self.assertNotIn("reasoning_effort", settings("model", remote=True))
        self.assertIn("max_tokens", settings("model", remote=False))

    def test_same_value_different_version_and_bad_shape(self):
        case = next(c for c in CASES if c.key == "refund-rollback")
        dev = case.answer("dev")
        dev["B"][0] = 1
        self.assertEqual(errors(case, "dev", dev), ["stale", "version"])
        dev["C"][0] = 2
        self.assertEqual(errors(case, "dev", dev | {"B": [3, 30]}), ["version"])
        self.assertEqual(errors(case, "dev", dev | {"extra": []}), ["scope"])
        self.assertIsNone(parse('{"A":[1,7],"A":[2,7]}'))
        for invalid in (False, 1.0, "1", None):
            qa = case.answer("qa")
            qa["A"][1] = invalid
            self.assertEqual(errors(case, "qa", qa), ["fields"])


class TestBusinessExecution(unittest.IsolatedAsyncioTestCase):
    async def test_remote_protocol_and_one_repair(self):
        case = CASES[-1]
        requests = []
        config = {"CONTEXTMESH_CHAT_URL": "https://model.example/v1/chat/completions",
                  "CONTEXTMESH_CHAT_MODEL": "test-model", "CONTEXTMESH_CHAT_KEY": "temporary-test-value"}
        with patch.dict(os.environ, config):
            url, model, headers = remote_config()
        params = settings(model, remote=True)

        def reply(request):
            payload = json.loads(request.content)
            requests.append(payload)
            self.assertEqual(str(request.url), url)
            self.assertEqual(request.headers["Authorization"], "Bearer temporary-test-value")
            self.assertIn("max_completion_tokens", payload)
            role = "qa" if len(requests) == 3 else "dev"
            value = case.answer(role)
            if len(requests) == 1:
                value["C"][1] = 50
            return httpx.Response(200, json={"model": model, "choices": [{"finish_reason": "stop",
                "message": {"content": json.dumps(value), "reasoning_content": "private-test-text"}}]})

        row = {}
        with tempfile.TemporaryDirectory() as tmp:
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply), headers=headers) as http:
                await trial(Path(tmp) / "trial.db", http, url, params, case, "current", row)
        self.assertEqual(len(requests), 3)
        self.assertEqual(len(requests[1]["messages"]), 3)
        self.assertEqual(len(requests[2]["messages"]), 1)
        self.assertEqual(row["roles"]["dev"]["calls"][0]["failures"], ["parameter"])
        self.assertEqual(row["writes"], 1)
        self.assertEqual(row["receipt"]["committed"], 6)
        self.assertNotIn("temporary-test-value", json.dumps(row))
        self.assertNotIn("private-test-text", json.dumps(row))

    async def test_provider_errors_do_not_expose_credentials_or_count_as_success(self):
        for url in ("http://example.com", "http://127.0.0.1", "https://example.com?k=x", "https://u:p@example.com"):
            with patch.dict(os.environ, {"CONTEXTMESH_CHAT_URL": url, "CONTEXTMESH_CHAT_KEY": "key",
                                         "CONTEXTMESH_CHAT_MODEL": "model"}), self.assertRaises(ValueError):
                remote_config()
        for response, kind in [
            (httpx.Response(401, text="private-test-text"), "http_401"),
            (httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]}),
             "token_limit"),
            (httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}), "no_final_answer"),
        ]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: response)) as client:
                result = await infer(client, "https://model.example", {}, [])
            self.assertEqual(result["error"], kind)
            self.assertNotIn("private-test-text", json.dumps(result))

    async def test_recheck_heads_under_write_lock(self):
        from experiments.business import seed

        case = CASES[-2]
        answers = {role: case.answer(role) for role in ROLES}
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "test.db"
            initialize(db)
            with closing(connect(db)) as conn:
                conn.execute("CREATE TABLE sample_release(id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            with running(db) as url:
                ids = await seed(db, url, case)
                async with session(url, grant(db, "Trial", "second")) as editor:
                    await call(editor, "publish_context", topic=case.rule.name, audiences=[case.rule.audiences[0]],
                               decision="2", source="new policy", replaces=[ids[-1]])
                with self.assertRaisesRegex(RuntimeError, "version conflict"):
                    apply(db, case, ids, answers)
                with closing(connect(db)) as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM sample_release").fetchone()[0], 0)


class TestBusinessEvidence(unittest.TestCase):
    def test_script_and_saved_model_results(self):
        for name in ("control", "qwen4", "oss20b"):
            with self.subTest(model=name):
                result = score(EVIDENCE / f"{name}.jsonl")
                expected = json.loads((EVIDENCE / f"{name}.json").read_text(encoding="utf-8"))
                self.assertEqual(result, expected)
                self.assertEqual(sum(len(v) for v in result["pairs"]["first"].values()), 12)
                if name == "control":
                    self.assertEqual(len(result["pairs"]["first"]["both"]), 12)

    def test_tampering_and_missing_tasks_rejected(self):
        rows = (EVIDENCE / "control.jsonl").read_text(encoding="utf-8").splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "broken.jsonl"
            out.write_text("\n".join(rows[:-1]), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "incomplete run"):
                score(out)
            bad = json.loads(rows[0])
            bad["receipt"]["committed"] = 5
            out.write_text("\n".join([json.dumps(bad), *rows[1:]]), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "incorrect receipt"):
                score(out)

    def test_races_include_same_value_reversions(self):
        rows = [json.loads(line) for line in (EVIDENCE / "race.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([c.key for c in CASES], [row["case"] for row in rows])
        self.assertEqual(sum(row["value_unchanged"] for row in rows), 6)
        for case, row in zip(CASES, rows):
            target = case.rule.audiences.index(row["target"])
            self.assertEqual(row["previous"], case.answer("dev")[GROUPS[target]])
            self.assertEqual(row["previous"][1] == row["current"][1], row["value_unchanged"])
            self.assertGreater(row["current"][0], row["previous"][0])
            self.assertTrue(row["stale_rejected"])
            self.assertEqual(row["writes_after_stale"], 0)
            self.assertEqual(row["fresh_receipt"]["committed"], 6)

    def test_guarded_races_report_the_changed_audience_and_one_commit(self):
        records = (EVIDENCE / "guarded-race.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(records), len(CASES))
        for index, (case, line) in enumerate(zip(CASES, records)):
            row = json.loads(line)
            self.assertEqual(row["case"], case.key)
            self.assertEqual(row["target"], case.rule.audiences[index % 3])
            self.assertEqual(row["previous"], case.answer("dev")[GROUPS[index % 3]])
            self.assertEqual(row["previous"][1] == row["current"][1], bool(index % 2))
            self.assertEqual(row["conflict"]["code"], "version_conflict")
            change, = row["conflict"]["conflicts"]
            self.assertEqual(change["audience"], row["target"])
            self.assertNotEqual(change["current_id"], change["expected_id"])
            self.assertEqual(change["current_id"], row["fresh_receipt"]["refs"][row["target"]])
            self.assertEqual(row["writes_after_stale"], 0)
            self.assertEqual(row["fresh_receipt"]["committed"], 6)
            self.assertEqual(row["receipt"]["mode"], "transaction")
            self.assertEqual(row["receipt"]["revision"], 1)
            self.assertTrue(row["retry_replayed"])

    def test_report_handles_untrusted_answers(self):
        from experiments.business_report import build, detail

        html = build([EVIDENCE / "control.jsonl"])
        self.assertEqual(html.count("<details>"), 12)
        self.assertEqual(html.count("</details>"), 12)
        self.assertIn("default-src 'none'", html)
        bad = {"raw": "</code><script>alert(0)</script>", "failures": ["fields"]}
        row = {"roles": {role: {"calls": [bad]} for role in ROLES}}
        fragment = detail(CASES[0], "note", row)
        self.assertNotIn("<script>", fragment)
        self.assertIn("&lt;script&gt;", fragment)


class TestNamedFields(unittest.TestCase):
    def test_required_fields_cannot_encode_or_override_the_answer(self):
        from experiments.business_fields import KEYS, contract, normalize

        case = CASES[0]
        schema = contract()["json_schema"]["schema"]
        self.assertEqual(set(schema["required"]), set(GROUPS))
        for field in schema["properties"].values():
            self.assertEqual(field["properties"], {key: {"type": "integer"} for key in KEYS})
        obj = {g: dict(zip(KEYS, v)) for g, v in case.answer("qa").items()}
        self.assertEqual(errors(case, "qa", normalize(json.dumps(obj))), [])
        obj["A"]["case1"] = 1
        self.assertEqual(errors(case, "qa", normalize(json.dumps(obj))), ["behavior"])
        del obj["A"]["version"]
        self.assertEqual(errors(case, "qa", normalize(json.dumps(obj))), ["fields"])

    def test_regrade_named_fields(self):
        from experiments.business_fields import grade

        actual = grade(EVIDENCE / "oss20b.jsonl", EVIDENCE / "fields.jsonl")
        self.assertEqual(actual, json.loads((EVIDENCE / "fields.json").read_text(encoding="utf-8")))
        for arm in ARMS:
            self.assertEqual(actual[arm]["scored"] + actual[arm]["errors"], 6)
