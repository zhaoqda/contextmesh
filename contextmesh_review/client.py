"""Run a two-client demo or fetch only the context needed for a local review."""
import json
import os
import socket
import tempfile
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .review import LABELS, UNSPECIFIED, parse_checklist, review


@contextmanager
def running(db, *, register_tools=None, execution_handlers=None):
    from contextmesh import build_app

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        app = build_app(db, register_tools=register_tools, execution_handlers=execution_handlers)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                if not thread.is_alive():
                    raise RuntimeError("MCP service exited during startup")
                time.sleep(0.025)
            else:
                raise RuntimeError("MCP service startup timed out")
            yield url
        finally:
            server.should_exit = True
            thread.join(timeout=10)


@asynccontextmanager
async def session(url, key):
    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + key}, trust_env=False) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                yield client


async def call(client, tool, **params):
    reply = await client.call_tool(tool, params)
    if reply.isError:
        raise ValueError(reply.content[0].text)
    payload = reply.structuredContent
    return payload["result"] if set(payload) == {"result"} else payload


def validate_endpoint(url):
    address = urlsplit(url)
    local = address.hostname in {"127.0.0.1", "localhost", "::1"}
    if not address.hostname or not (address.scheme == "https" or (address.scheme == "http" and local)):
        raise ValueError("远程连接需要 HTTPS，本机可使用 HTTP。")


def validate_connection(url, token):
    validate_endpoint(url)
    if not token:
        raise ValueError("请在环境变量 CONTEXTMESH_TOKEN 中设置成员凭据。")


async def collect(url, token, rows, topic=""):
    validate_connection(url, token)
    groups = sorted({row["audience"] for row in rows} - UNSPECIFIED)
    if not groups:
        return {"project": "未查询", "member": "", "audiences": {}, "rules": []}
    if len(groups) > 100:
        raise ValueError("单次最多查询 100 个不同人群，请拆分清单。")
    try:
        async with session(url, token) as client:
            reply = await client.call_tool("handoff_context", {"audiences": groups, "topic": topic})
    except Exception as exc:
        raise RuntimeError("连接失败，请检查 MCP 地址、凭据和服务状态。") from exc
    if reply.isError:
        raise ValueError(reply.content[0].text)
    return reply.structuredContent


async def recall_decisions(args):
    token = os.getenv("CONTEXTMESH_TOKEN")
    validate_connection(args.url, token)
    try:
        async with session(args.url, token) as client:
            reply = await client.call_tool("recall_context", {"query": args.query, "audience": args.audience,
                                                              "limit": args.limit})
    except Exception as exc:
        raise RuntimeError("连接失败，请检查 MCP 地址、凭据和服务状态。") from exc
    if reply.isError:
        raise ValueError(reply.content[0].text)
    result = reply.structuredContent
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(result["project"], result["mode"], len(result["hits"]), "条相关决定")
    for hit in result["hits"]:
        item = hit["record"]
        print(item["topic"], "·", "、".join(item["active_audiences"]), "·", item["decision"])
        if hit["similarity"] is not None:
            print("  语义相似度", hit["similarity"])
        print(" ", item["author"], item["source"], item["id"])


async def demo_snapshot(rows):
    from contextmesh import grant, initialize, set_alias

    from .capture import extract_conversation, publication

    with tempfile.TemporaryDirectory() as folder:
        db = Path(folder) / "demo.sqlite3"
        initialize(db)
        alice = grant(db, "Atlas", "Alice")
        bob = grant(db, "Atlas", "Bob", "reader")
        with running(db) as url:
            async with session(url, alice) as publisher:
                await call(publisher, "publish_context", topic="登录验证", audiences=["企业试点", "公众注册"],
                           decision="使用短信验证码", source="登录方案初版评审", phrase="短信验证码")
                # Only the disposable demo simulates confirmation of the fixture.
                transcript = files("contextmesh_review").joinpath("discussion.txt").read_text(encoding="utf-8")
                draft = extract_conversation(transcript, source="企业试点反馈评审")["drafts"][0]
                snapshot = await call(publisher, "handoff_context", audiences=draft["audiences"], topic=draft["topic"])
                await call(publisher, "publish_context", **publication(draft, snapshot))
            set_alias(db, "Atlas", "首批企业客户", "企业试点")
            return await collect(url, bob, rows)


def render(report):
    payload = json.dumps(report, ensure_ascii=False).replace("<", r"\u003c")
    return files("contextmesh_review").joinpath("report.html").read_text(encoding="utf-8").replace(
        "__REPORT_DATA__", payload)


async def run_review(args):
    from .retrieval import encoder
    model = encoder()
    if args.command == "demo":
        source = files("contextmesh_review").joinpath("sample.md")
    else:
        source = args.file
    rows = parse_checklist(source.read_text(encoding="utf-8-sig"))
    if args.command == "demo":
        snapshot = await demo_snapshot(rows)
    else:
        snapshot = await collect(args.url, os.getenv("CONTEXTMESH_TOKEN"), rows, args.topic)
    report = review(rows, snapshot, source.name, model=model)
    if args.html:
        if args.html.suffix.lower() != ".html":
            raise ValueError("请使用 .html 报告路径。")
        with args.html.open("x", encoding="utf-8") as output:
            output.write(render(report))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    print("检索模式", report["retrieval"])
    print(report["file"], " · ".join(f"{LABELS[key]} {n}" for key, n in report["counts"].items()))
    for item in report["items"]:
        print(f"L{item['line']} {item['item_id']} [{LABELS[item['status']]}] {item['reason']}")
        if item["suggestion"]:
            print("  建议", item["suggestion"])
        for hit in item["evidence"]:
            rule = hit["current"]
            print(f"  {rule['decision']} · {rule['author']} · {rule['source']} · {rule['id']}")
    if args.html:
        print(args.html.resolve())
