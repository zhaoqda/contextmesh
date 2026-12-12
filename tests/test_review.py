"""Behavioral checks for local review, privacy boundaries and installed resources."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from contextmesh import grant, initialize
from contextmesh_review.client import call, render, running, session
from contextmesh_review.review import parse_checklist, review


class TestReview(unittest.TestCase):
    def setUp(self):
        self.rule = {"id": "d2", "source": "评审", "topic": "登录", "audience": "企业", "decision": "改用邮箱验证", "phrase": "邮箱验证",
                     "previous": [{"decision": "使用短信验证", "phrase": "短信验证", "withdrawn": False}]}

    def check(self, text, **changes):
        row = {"action": text, "audience": "企业"}
        snapshot = {"project": "p", "member": "bob", "audiences": {"企业": "企业"},
                    "rules": [self.rule | changes]}
        return review([row], snapshot, "test.md")["items"][0]

    def test_reverse_cases_and_ambiguity(self):
        self.assertEqual(self.check("短信验证后登录")["suggestion"], "邮箱验证后登录")
        self.assertEqual(self.check("邮箱验证成功；短信验证必须失败")["status"], "aligned")
        for action in ["拒绝短信验证", "短信验证或邮箱验证", "未指定方式", "邮箱验证失败",
                       "短信验证不应通过", "无需短信验证", "短信验证和邮箱验证"]:
            with self.subTest(action=action):
                self.assertEqual(self.check(action)["status"], "unknown")
                self.assertEqual(self.check(action)["suggestion"], "")

    def test_explanation_uses_the_current_audience_and_matched_phrases(self):
        item = self.check("短信验证后登录")
        self.assertIn("企业", item["reason"])
        self.assertIn("短信验证", item["reason"])
        self.assertIn("邮箱验证", item["reason"])
        reverse = self.check("邮箱验证成功；短信验证必须失败")
        self.assertIn("反向", reverse["reason"])
        self.assertEqual(reverse["suggestion"], "")

    def test_withdrawn_predecessor_and_overlapping_terms(self):
        old = self.rule["previous"][0] | {"withdrawn": True}
        self.assertEqual(self.check("短信验证", previous=[old])["status"], "unknown")
        self.assertEqual(self.check("新短信验证", decision="新短信验证", phrase="新短信验证")["status"], "unknown")

    def test_markdown_and_report_escaping(self):
        source = "用例|验收动作|适用对象\n---|---|---\nA|登录\\|注册|企业"
        rows = parse_checklist("```\n" + source + "\n```\n" + source)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "登录|注册")
        self.assertEqual(rows[0]["line"], 8)
        with self.assertRaises(ValueError):
            parse_checklist(source + "|extra")
        html = render({"file": "</script><img src=x>"})
        self.assertNotIn("</script><img", html)

    def test_demo_runs_end_to_end(self):
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / "review.html"
            output = subprocess.check_output([sys.executable, "-m", "contextmesh", "demo", "--json",
                                              "--html", str(report)], text=True)
            data = json.loads(output)
            self.assertEqual(data["counts"], {"review": 1, "unknown": 2, "aligned": 2})
            self.assertEqual(data["items"][0]["canonical"], "企业试点")
            self.assertEqual(data["items"][3]["status"], "aligned")
            self.assertNotIn("__REPORT_DATA__", report.read_text(encoding="utf-8"))


class TestCLI(unittest.IsolatedAsyncioTestCase):
    async def test_installed_client_and_reader(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "db.sqlite3"
            initialize(db)
            writer = grant(db, "P", "Alice")
            token = grant(db, "P", "Bob", "reader")
            path = Path(folder) / "cases.md"
            original = "|用例|适用对象|验收动作|\n|---|---|---|\n|A|客户|选择标准配送|"
            path.write_text(original, encoding="utf-8")
            with running(db) as url:
                async with session(url, writer) as publisher:
                    first = await call(publisher, "publish_context", topic="物流", audiences=["客户"],
                                       decision="使用标准配送", source="评审", phrase="标准配送")
                    await call(publisher, "publish_context", topic="物流", audiences=["客户"],
                               decision="使用极速配送", source="复审", phrase="极速配送", replaces=[first["id"]])
                command = [sys.executable, "-m", "contextmesh", "review", str(path), "--url", url, "--json"]
                output = subprocess.check_output(command, env={**os.environ, "CONTEXTMESH_TOKEN": token}, text=True)
            self.assertNotIn(token, output)
            self.assertEqual(json.loads(output)["items"][0]["suggestion"], "选择极速配送")
            self.assertEqual(path.read_text(encoding="utf-8"), original)
