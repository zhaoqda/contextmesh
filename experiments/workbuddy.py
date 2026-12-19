"""Loopback-only WorkBuddy handoff lab. No model credentials or real project data."""
import argparse
import asyncio
import json
import os
import tempfile
import time
from contextlib import closing
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from mcp.server.fastmcp import Context

from contextmesh import connect, grant, initialize
from contextmesh_review.client import call, running, session

from .relay import PILOT, PUBLIC, QUERY, ROLES

TASK = ("只使用当前会话的 ContextMesh 连接器。调用 handoff_context，topic 为登录验证，"
        "audiences 为企业试点和公众版，include_history=false。按每个人群实际生效的规则独立作答。"
        "调用 submit_handoff 提交本角色答案，answer 顶层键为企业试点和公众版，各自的字段 decision_id 填该人群现行规则的完整 UUID。"
        "方式只能用 sms 或 email。返回提交结果和依据。")


def connector(url, key, role):
    return {"mcpServers": {"contextmesh-" + role: {
        "type": "streamableHttp", "url": url, "headers": {"Authorization": "Bearer " + key}}}}


def record_answer(path, member, answer):
    project, role = member
    if project != "Login" or role not in ROLES:
        return {"accepted": False, "errors": ["identity"]}
    with closing(connect(path)) as db:
        rules = db.execute("""SELECT a.audience, a.id, d.decision FROM active a JOIN decisions d ON d.id=a.id
                            WHERE a.project=? AND a.topic=?""", (project, QUERY["topic"])).fetchall()
    errors = []
    if set(answer) != {PILOT, PUBLIC} or len(rules) != 2:
        return {"accepted": False, "errors": ["scope"]}
    for row in rules:
        group = row["audience"]
        method = row["decision"]
        expected = {"method": method} if role == "dev" else {
            "allow": method, "deny": "sms" if method == "email" else "email"}
        if answer.get(group) != expected | {"decision_id": row["id"]}:
            errors.append(group)
    return {"accepted": not errors, "errors": errors}


async def seed(url, key):
    async with session(url, key) as pm:
        d1 = await call(pm, "publish_context", **QUERY, decision="sms", source="初版评审")
        d2 = await call(pm, "publish_context", topic=QUERY["topic"], audiences=[PILOT], decision="email",
                        replaces=[d1["id"]], source="试点评审")
    return {PILOT: d2["id"], PUBLIC: d1["id"]}


async def sdk_check(paths):
    async def respond(role):
        data = json.loads(paths[role].read_text(encoding="utf-8"))["mcpServers"]["contextmesh-" + role]
        async with session(data["url"], data["headers"]["Authorization"].removeprefix("Bearer ")) as mcp:
            snap = await call(mcp, "handoff_context", include_history=False, **QUERY)
            answer = {}
            for rule in snap["rules"]:
                method = rule["decision"]
                values = {"method": method} if role == "dev" else {
                    "allow": method, "deny": "email" if method == "sms" else "sms"}
                answer[rule["audience"]] = values | {"decision_id": rule["id"]}
            return await call(mcp, "submit_handoff", answer=answer)
    return await asyncio.gather(*(respond(role) for role in ROLES))


def lab(output, automated=False, timeout=900):
    report = {"id": uuid4().hex, "mode": "python-sdk" if automated else "external-client",
              "client_brand_verified": False, "submissions": [], "complete": False}
    lock = Lock()
    accepted = set()

    def register(server, path):
        @server.tool()
        def submit_handoff(answer: dict[str, Any], ctx: Context) -> dict[str, Any]:
            """Submit exactly 企业试点 and 公众版 with decision_id and dev method or QA allow and deny."""
            member = ctx.request_context.request.state.member
            result = record_answer(path, member, answer)
            with lock:
                if result["accepted"]:
                    accepted.add(member[1])
                # Never persist arbitrary content supplied by an external session.
                report["submissions"].append({"role": member[1], **result})
            return result

    with output.open("x", encoding="utf-8") as file, tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        db = root / "lab.sqlite3"
        initialize(db)
        pm = grant(db, "Login", "pm")
        keys = {role: grant(db, "Login", role, "reader") for role in ROLES}
        try:
            with running(db, register_tools=register) as url:
                report["versions"] = asyncio.run(seed(url, pm))
                paths = {}
                for role in ROLES:
                    path = paths[role] = root / (role + ".json")
                    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
                                   encoding="utf-8") as config:
                        json.dump(connector(url, keys[role], role), config, indent=2)
                if automated:
                    asyncio.run(sdk_check(paths))
                else:
                    print(f"临时配置位置（请勿发送文件内容）\n开发 {paths['dev']}\n测试 {paths['qa']}")
                    print(TASK + "\n开发会话填 method。测试会话的 allow 填生效方式，deny 填另一种方式，两项均不得为空。")
                    print(f"已开始等待两个角色提交，最长 {timeout} 秒。", flush=True)
                    deadline = time.monotonic() + timeout
                    shown = 0
                    while time.monotonic() < deadline:
                        with lock:
                            for item in report["submissions"][shown:]:
                                print(item, flush=True)
                            shown = len(report["submissions"])
                            if accepted == set(ROLES):
                                break
                        time.sleep(.3)
                report["complete"] = accepted == set(ROLES)
        finally:
            json.dump(report, file, ensure_ascii=False, indent=2)
            file.write("\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sdk-check", action="store_true", help="Use two Python SDK clients without WorkBuddy.")
    args = parser.parse_args()
    result = lab(args.out, args.sdk_check)
    print(result["mode"], "PASS" if result["complete"] else "INCOMPLETE")
    raise SystemExit(0 if result["complete"] else 1)
