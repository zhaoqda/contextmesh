"""Workflow tests for draft confirmation and project-scoped hybrid recall."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from contextmesh import grant, initialize, set_alias
from contextmesh_review.capture import extract_conversation, extract_with_model
from contextmesh_review.client import call, running, session
from contextmesh_review.retrieval import encoder, rank
from contextmesh_review.review import review

CHAT = """主题：物流配送
Alice：建议同城用户使用快递？
Alice：最终决定，同城用户使用标准配送。
Bob：跨省还待确认。"""


class TestCapture(unittest.IsolatedAsyncioTestCase):
    async def test_sensitive_excerpts_are_blocked_before_preview_or_network(self):
        with patch("httpx.AsyncClient.post") as post:
            for field, secret in enumerate(["Authorization: Bearer sample-text-only",
                                            "api_key=sample-secret", "CONTEXTMESH_TOKEN=sample-secret",
                                            "-----BEGIN PRIVATE KEY-----"]):
                args = [CHAT, "物流配送", "同城用户", "评审"]
                args[field] += "\n" + secret
                with self.assertRaisesRegex(ValueError, "凭据") as error:
                    extract_conversation(*args)
                self.assertNotIn(secret, str(error.exception))
                with self.assertRaisesRegex(ValueError, "凭据"):
                    await extract_with_model(*args)
            post.assert_not_called()

    def test_superseded_partial_and_private(self):
        result = extract_conversation(CHAT + "\nAlice：最终决定，同城用户改用极速配送。")
        self.assertEqual([d["state"] for d in result["drafts"]], ["superseded", "draft"])
        draft = result["drafts"][-1]
        self.assertEqual((draft["line"], draft["phrase"], draft["audiences"]), (5, "极速配送", ["同城用户"]))
        partial = extract_conversation("主题：登录\n决定：试点和公众使用短信。\n确认：试点改用邮箱。")
        self.assertEqual(partial["drafts"][0]["state"], "recheck")
        self.assertEqual(extract_conversation(CHAT + "\n撤回刚才的决定。")["drafts"][0]["state"], "recheck")
        self.assertEqual(extract_conversation("这次会议保密。\n" + CHAT)["drafts"], [])
        for text in ("待确认：试点使用短信", "能否确认试点使用邮箱？", "决定：试点使用邮箱，但管理员除外"):
            self.assertFalse(extract_conversation(text, topic="登录")["drafts"])

    async def test_model_must_ground_drafts(self):
        valid = {"line": 3, "topic": "物流配送", "audiences": ["同城用户"],
                 "decision": "同城用户使用标准配送", "phrase": "标准配送"}
        selections = [valid, valid | {"line": 2, "decision": "凭空生成的决定"}]
        answer = {"choices": [{"message": {"content": json.dumps({"drafts": selections})}}]}
        response = httpx.Response(200, json=answer, request=httpx.Request("POST", "http://localhost"))
        with patch.dict(os.environ, CONTEXTMESH_CHAT_URL="http://localhost/chat", CONTEXTMESH_CHAT_MODEL="fixture"):
            with patch("httpx.AsyncClient.post", return_value=response) as post:
                result = await extract_with_model(CHAT, "", "", "评审")
                self.assertEqual([d["line"] for d in result["drafts"]], [3])
                self.assertEqual(result["unresolved"][0]["line"], 2)
                with self.assertRaises(ValueError):
                    await extract_with_model("不要共享" + CHAT, "", "", "内部")
                post.assert_awaited_once()

    async def test_cli_preview_cancel_and_confirm(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "project.sqlite3"
            path = Path(directory) / "chat.txt"
            path.write_text(CHAT, encoding="utf-8")
            initialize(db)
            key = grant(db, "P", "Alice")
            base = [sys.executable, "-m", "contextmesh", "capture", str(path)]
            preview = subprocess.check_output([*base, "--json"], text=True)
            self.assertEqual(len(json.loads(preview)["drafts"]), 1)
            with running(db) as url:
                async with session(url, key) as client:
                    drafts = await call(client, "extract_context", transcript=CHAT)
                    self.assertEqual(drafts["drafts"][0]["topic"], "物流配送")
                    for answer, count in [("n", 0), ("YES", 1), ("YES", 1)]:
                        output = subprocess.check_output([*base, "--share", "3", "--url", url],
                            input=answer+"\n", text=True, env={**os.environ, "CONTEXTMESH_TOKEN": key})
                        self.assertNotIn(key, output)
                        history = await call(client, "recent_context")
                        self.assertEqual(len(history), count)
                    self.assertNotIn("建议", history[0]["decision"])


class TestRecall(unittest.IsolatedAsyncioTestCase):
    async def test_live_scopes_only(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "pool.sqlite3"
            initialize(db)
            alice, outsider = grant(db, "P", "Alice"), grant(db, "Q", "Alice")
            with running(db) as url:
                async with session(url, alice) as a, session(url, outsider) as x:
                    base = {"topic": "登录", "audiences": ["试点", "公众"], "decision": "使用短信验证码", "source": "评审"}
                    first = await call(a, "publish_context", **base)
                    update = base | {"decision": "使用邮箱口令", "audiences": ["试点"], "replaces": [first["id"]]}
                    second = await call(a, "publish_context", **update)
                    set_alias(db, "P", "企业", "试点")
                    hits = await call(a, "recall_context", query="邮箱口令", audience="企业")
                    self.assertEqual([h["record"]["id"] for h in hits["hits"]], [second["id"]])
                    self.assertTrue(hits["hits"][0]["exact"])
                    self.assertEqual((await call(x, "recall_context", query="邮箱口令"))["hits"], [])
                    await call(a, "withdraw_context", id=second["id"])
                    self.assertEqual((await call(a, "recall_context", query="邮箱口令", audience="企业"))["hits"], [])

    def test_real_bge_paraphrase(self):
        model = encoder()
        if not model:
            self.skipTest("Optional BGE weights are not installed")
        docs = [
            {"id": "x", "topic": "物流", "decision": "标准配送每单收费10元", "source": "会议"},
            {"id": "y", "topic": "退费时效", "decision": "退款在三个工作日内原路退还", "source": "会议"},
        ]
        query = "退货后钱什么时候能到账"
        self.assertEqual(rank(query, docs, None), [])
        hits = rank(query, docs, model)
        self.assertEqual(hits[0]["record"]["id"], "y")
        self.assertFalse(hits[0]["terms"])
        self.assertEqual(rank("我想请假", docs, model), [])
        snapshot = {"audiences": {"公众": "公众"}, "project": "test", "member": "Bob",
                    "rules": [r | {"audience": "公众", "previous": [], "phrase": ""} for r in docs]}
        item = review([{"action": query, "audience": "公众"}], snapshot, "case.md", model)["items"][0]
        self.assertEqual((item["status"], item["suggestion"]), ("unknown", ""))
        self.assertEqual(item["evidence"][0]["current"]["id"], "y")
