"""Offline regression checks for the client lab, recovery and paired comparison."""
import json
import tempfile
import unittest
from pathlib import Path

from experiments.comparison import TASKS, errors, measure, task
from experiments.recovery import run
from experiments.relay import PILOT, PUBLIC, ROLES, schema, scripted
from experiments.workbuddy import lab


class TestClients(unittest.TestCase):
    def test_independent_sdk_clients(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.json"
            report = lab(path, automated=True)
            self.assertTrue(report["complete"])
            self.assertFalse(report["client_brand_verified"])
            self.assertEqual(report["mode"], "python-sdk")
            self.assertEqual({s["role"] for s in report["submissions"] if s["accepted"]}, set(ROLES))
            self.assertNotIn("Bearer ", path.read_text(encoding="utf-8"))
            with self.assertRaises(FileExistsError):
                lab(path, automated=True)


class TestCrashRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_kills_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.json"
            log = await run(path)
            self.assertTrue(log["passed"])
            traces = {e["point"]: e for e in log["events"]}
            for point in ("kill_before_read", "kill_after_read", "kill_before_write", "kill_after_commit"):
                self.assertNotEqual(traces[point]["exit"], 0)
            self.assertEqual(traces["timeout"]["timeout"], 408)
            self.assertEqual(traces["timeout"]["id"], traces["retry"]["id"])
            self.assertTrue(traces["retry"]["response"]["replayed"])
            self.assertEqual(len(log["releases"]), 1)
            payload = json.loads(log["releases"][0]["payload"])
            self.assertEqual(payload["expected_versions"][PILOT]["version"], "D53")
            self.assertEqual(payload["expected_versions"][PUBLIC]["version"], "D1")
            self.assertEqual([e["dev"]["pages"] for e in log["events"] if e["point"] == "read"],
                             [[50, 1], [50, 1], [50, 2], []])
            self.assertNotIn("Bearer ", path.read_text(encoding="utf-8"))


class TestScoring(unittest.TestCase):
    def test_strict_scoring_both_directions(self):
        for n in range(len(TASKS)):
            spec = task(n)
            records = [(g, "D1", spec["initial"]) for g in spec["groups"]]
            change = (spec["changed"], "D2", "email" if spec["initial"] == "sms" else "sms")
            for role in ROLES:
                self.assertIn("stale", errors(role, scripted(role, records), spec))
                corrected = scripted(role, [*records, change])
                self.assertEqual(errors(role, corrected, spec), [])
                corrected[spec["changed"]]["status"] = "生效"
                self.assertIn("fields", errors(role, corrected, spec))
                props = schema(role, spec["groups"])["properties"]
                self.assertEqual(props[PILOT], props[PUBLIC])
                self.assertEqual(props[PILOT]["properties"]["version"]["enum"], ["D1", "D2"])

    def test_distinguish_lookup_rework_and_failure(self):
        ok = {"failures": [], "seconds": 1}
        lookup = {"lookup": True, "seconds": 1}
        bad = {"failures": ["fields"], "seconds": 1}
        result = measure({"dev": [lookup, ok], "qa": [bad, ok]})
        self.assertEqual(result["lookups"], 1)
        self.assertEqual(result["reworked_roles"], 1)
        self.assertFalse(result["first_pass"])
        self.assertTrue(result["accepted"])
        self.assertIsNone(result["prompt_tokens"])
        self.assertFalse(measure({"dev": [lookup, bad], "qa": [ok]})["accepted"])


class TestTrialRecords(unittest.TestCase):
    def test_offline_rescoring(self):
        from experiments.score_trials import read, score

        folder = Path(__file__).resolve().parents[1] / "experiments/evidence/comparison"
        result = score(folder)
        self.assertEqual(result, json.loads((folder / "summary.json").read_text(encoding="utf-8")))
        self.assertEqual(sum(m["total"]["tasks"] for m in result.values()), 48)
        controls = read(folder / "control.jsonl")
        self.assertEqual([r["spec"] for r in controls], [task(i) for i in range(len(TASKS))])
        for r in controls:
            self.assertEqual(r["mode"], "scripted")
            self.assertTrue(r["first_pass"])
            self.assertEqual(r["receipt"]["release"], 1)
            self.assertEqual(r["tests"]["committed"]["exit_code"], 0)

    def test_upgrade_compares_only_matched_tasks(self):
        from experiments.score_trials import score_upgrade

        folder = Path(__file__).resolve().parents[1] / "experiments/evidence/comparison"
        result = score_upgrade(folder)
        self.assertEqual(result, json.loads((folder / "upgrade.json").read_text(encoding="utf-8")))
        self.assertEqual(len(result), 3)
        for model in result.values():
            self.assertEqual(model["total"]["tasks"], 8)
            self.assertEqual(model["total"]["infrastructure_error"], 0)
            self.assertEqual({arm: v["tasks"] for arm, v in model["arms"].items()}, {"note": 4, "current": 4})

    def test_clarified_instructions(self):
        from experiments.score_trials import score_clarity

        folder = Path(__file__).resolve().parents[1] / "experiments/evidence/comparison"
        result = score_clarity(folder)
        self.assertEqual(result, json.loads((folder / "clarity.json").read_text(encoding="utf-8")))
        for stage in ("before", "after"):
            self.assertEqual(result[stage]["total"]["tasks"], 8)
            self.assertEqual(result[stage]["total"]["infrastructure_error"], 0)

    def test_4b_delivery_only_constrains_final_output(self):
        from experiments.relay import QUERY, grade

        root = Path(__file__).resolve().parents[1] / "experiments/evidence"
        before, after = (json.loads((root / name / "run.json").read_text(encoding="utf-8"))
                         for name in ("login-qwen4", "login-qwen4-structured"))
        self.assertEqual(before["model"], after["model"])
        self.assertEqual(before["params"], after["params"])
        self.assertFalse(before["passed"])
        self.assertFalse(before["attempts"])
        self.assertTrue(after["structured"])
        for role in ROLES:
            first, second = (record["roles"][role]["model_trace"] for record in (before, after))
            for step in ("choice", "output"):
                self.assertEqual(first[step]["messages"], second[step]["messages"])
                self.assertEqual(first[step]["seed"], second[step]["seed"])
            self.assertNotIn("response_format", second["choice"])
            self.assertEqual(second["output"]["response_format"]["schema"], schema(role, QUERY["audiences"]))
            self.assertEqual(grade(role, json.loads(second["output"]["raw"])), second["failures"])
        self.assertTrue(after["passed"])
        self.assertEqual(after["tests"]["committed"]["exit_code"], 0)
        self.assertEqual(len(after["releases"]), 1)
