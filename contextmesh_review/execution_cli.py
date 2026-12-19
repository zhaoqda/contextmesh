"""CLI for reviewing and committing a pinned, repeatable execution request."""
import json
import os
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from contextmesh_execution import ExecutionPlan, RequestId

from .client import session, validate_connection


class SavedRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    plan: ExecutionPlan
    request_id: RequestId


def add_parser(commands):
    execution = commands.add_parser("execution", help="Review and commit a version-pinned configuration.")
    actions = execution.add_subparsers(dest="operation", required=True)
    actions.add_parser("demo", help="Exercise a stale plan and a safe retry on a temporary refund database.")

    def action(name, help_text):
        parser = actions.add_parser(name, help=help_text, allow_abbrev=False)
        parser.add_argument("--url", default="http://127.0.0.1:8787/mcp")
        return parser

    prepare = action("prepare", "Preview current decisions and save a new request without committing.")
    prepare.add_argument("--topic", required=True)
    prepare.add_argument("--target", required=True)
    prepare.add_argument("--audience", action="append", required=True, help="Repeat for each intended audience.")
    prepare.add_argument("--out", type=Path, required=True, help="New request file. Keep it for retries.")
    check = action("check", "Recheck the saved request and show the exact decisions without writing.")
    check.add_argument("file", type=Path)
    commit = action("commit", "Commit the saved request. Retry the same file if the reply was lost.")
    commit.add_argument("file", type=Path)
    commit.add_argument("--confirm", action="store_true", help="Required to apply the reviewed request.")
    get = action("get", "Read a target snapshot and check whether its decisions are still current.")
    get.add_argument("--target", required=True)
    get.add_argument("--revision", type=int, help="Read this revision instead of the latest one.")


def _reject(code, message):
    print(json.dumps({"error": {"code": code, "message": message}}, ensure_ascii=False))
    raise SystemExit(1)


def _unique(pairs):
    # Duplicate fields could hide the real target, audience or request ID during review.
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Duplicate field")
    return dict(pairs)


def _arguments(args):
    if args.operation == "prepare":
        if args.out.exists():
            raise FileExistsError(args.out)
        return {"topic": args.topic, "target": args.target, "audiences": args.audience}
    if args.operation == "get":
        result = {"target": args.target}
        if args.revision is not None:
            result["revision"] = args.revision
        return result
    if args.operation == "commit" and not args.confirm:
        _reject("confirmation_required", "请先用 execution check 核对目标和版本，再用 --confirm 提交。")
    try:
        data = json.loads(args.file.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
        request = SavedRequest.model_validate(data)
    except (ValueError, RecursionError):
        _reject("invalid_request", "请使用 execution prepare 生成的完整请求文件。")
    if args.operation == "check":
        return {"plan": request.plan.model_dump(mode="json")}
    return request.model_dump(mode="json")


def _save(path, body):
    try:
        request = SavedRequest(plan=body["plan"], request_id=uuid4().hex)
    except (KeyError, ValueError):
        _reject("invalid_response", "服务未返回有效计划，未生成请求文件。")
    # Do not persist credentials, endpoints or a decision preview that could go stale.
    with open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
        output.write(request.model_dump_json(indent=2) + "\n")
    return body | {"request_id": request.request_id}


async def run(args):
    if args.operation == "demo":
        from .guarded_refunds import demo
        print(json.dumps(await demo(), ensure_ascii=False, indent=2))
        return
    try:
        params = _arguments(args)
        token = os.getenv("CONTEXTMESH_TOKEN")
        validate_connection(args.url, token)
        try:
            async with session(args.url, token) as client:
                reply = await client.call_tool(f"{args.operation}_execution", params)
        except Exception:
            _reject("connection_error", "未获得服务回执。请检查地址和凭据，提交重试须使用原请求文件。")
        body = reply.structuredContent
        if reply.isError:
            if not isinstance(body, dict) or "error" not in body:
                _reject("mcp_error", "服务拒绝请求，请检查参数及服务版本。")
            print(json.dumps(body, ensure_ascii=False))
            raise SystemExit(1)
        if not isinstance(body, dict) or not body:
            _reject("invalid_response", "服务未返回结构化结果。")
        if args.operation == "prepare":
            body = _save(args.out, body)
        print(json.dumps(body, ensure_ascii=False, indent=2))
    except FileExistsError:
        _reject("file_exists", "请求文件已存在，请使用新文件名。")
    except OSError:
        _reject("file_error", "无法读写请求文件，请检查路径和权限。")
    except ValueError as exc:
        _reject("invalid_connection", str(exc))
