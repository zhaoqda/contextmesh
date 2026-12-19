"""Version-pinned execution targets. Only trusted server code can install a SQLite writer."""
import inspect
import json
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from typing import Annotated, Any, Literal, Optional

from mcp.server.fastmcp import Context
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

RequestId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,96}$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=160, pattern=r"^\S(?:.*\S)?$")]
Topic = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^\S(?:.*\S)?$")]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^\S+$")]
Result = Annotated[CallToolResult, dict[str, Any]]
Writer = Callable[[sqlite3.Connection, dict[str, Any], list[dict[str, Any]]], None]


class ExecutionPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    project: Annotated[Label, Field(max_length=120)]
    target: Label
    topic: Topic
    expected_revision: int = Field(ge=0, lt=2**63 - 1)
    expected_heads: dict[Label, Identifier] = Field(min_length=1, max_length=100)
    mode: Literal["snapshot", "transaction"]


class ExecutionHandler(BaseModel):
    """A server-owned binding. The client cannot choose the writer or narrow its approved scope."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    topic: Topic
    audiences: frozenset[Label] = Field(min_length=1, max_length=100)
    write: Writer

    @field_validator("write")
    @classmethod
    def synchronous(cls, value):
        for fn in (value, getattr(value, "__call__", None)):
            if inspect.iscoroutinefunction(fn) or inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
                raise ValueError("Execution writers must be synchronous functions")
        return value


class ExecutionRejected(Exception):
    """A registered writer rejected the business values. Its SQL changes will be discarded."""


def initialize_executions(db):
    # NULL revisions are rejected requests, never visible as committed snapshots.
    db.execute("""CREATE TABLE IF NOT EXISTS execution_requests (
        project TEXT NOT NULL, actor TEXT NOT NULL, request_id TEXT NOT NULL,
        target TEXT NOT NULL, revision INTEGER, plan TEXT NOT NULL, result TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        PRIMARY KEY(project,actor,request_id), UNIQUE(project,target,revision))""")


def _identity(db, ctx):
    state = ctx.request_context.request.state
    project, actor = state.member
    return db.execute("SELECT project,name,role FROM members WHERE project=? AND name=? AND digest=?",
                      (project, actor, state.token_digest)).fetchone()


def _latest(db, project, target):
    return db.execute("""SELECT * FROM execution_requests
        WHERE project=? AND target=? AND revision IS NOT NULL ORDER BY revision DESC LIMIT 1""",
                      (project, target)).fetchone()


def _active(db, project, topic, groups):
    marks = ",".join("?" for _ in groups)
    rows = db.execute(f"""SELECT a.audience,d.id,d.decision,d.source,d.author
        FROM active a JOIN decisions d ON d.project=a.project AND d.id=a.id AND d.topic=a.topic
        WHERE a.project=? AND a.topic=? AND a.audience IN ({marks}) AND d.withdrawn=0
        ORDER BY a.audience""", (project, topic, *groups))
    return {r["audience"]: dict(r) for r in rows}


def _conflicts(expected, current):
    conflicts = []
    for group, expected_id in sorted(expected.items()):
        actual = current.get(group, {})
        if actual.get("id") != expected_id:
            conflicts.append({"audience": group, "expected_id": expected_id,
                              "current_id": actual.get("id"), "author": actual.get("author")})
    return conflicts


def _target_error(last, topic, groups, handler):
    if handler is not None and (topic != handler.topic or set(groups) != handler.audiences):
        return {"code": "scope_mismatch", "topic": handler.topic, "audiences": sorted(handler.audiences)}
    if last is None:
        return None
    previous = json.loads(last["plan"])
    if previous["topic"] != topic or set(previous["expected_heads"]) != set(groups):
        return {"code": "scope_mismatch", "topic": previous["topic"],
                "audiences": sorted(previous["expected_heads"])}
    if previous["mode"] != ("transaction" if handler else "snapshot"):
        return {"code": "mode_mismatch"}
    return None


def _check(db, plan, handler):
    last = _latest(db, plan.project, plan.target)
    mode = "transaction" if handler else "snapshot"
    problem = _target_error(last, plan.topic, plan.expected_heads, handler)
    if problem:
        return problem, []
    if plan.mode != mode:
        return {"code": "mode_mismatch"}, []
    revision = last["revision"] if last else 0
    current = _active(db, plan.project, plan.topic, plan.expected_heads)
    conflicts = _conflicts(plan.expected_heads, current)
    if conflicts or plan.expected_revision != revision:
        return {"code": "version_conflict" if conflicts else "revision_conflict",
                "expected_revision": plan.expected_revision, "current_revision": revision,
                "conflicts": conflicts}, []
    return None, list(current.values())


def _saved_rules(db, plan):
    # Decisions are immutable apart from withdrawal. Keep the original ID even after a rollback.
    ids = sorted(set(plan.expected_heads.values()))
    marks = ",".join("?" for _ in ids)
    decisions = {r["id"]: dict(r) for r in db.execute(
        f"SELECT id,decision,author,source FROM decisions WHERE project=? AND topic=? AND id IN ({marks})",
        (plan.project, plan.topic, *ids))}
    return [decisions[key] | {"audience": group} for group, key in sorted(plan.expected_heads.items())]


def _preview(db, plan, rules):
    previous = {}
    if plan.expected_revision:
        last = _latest(db, plan.project, plan.target)
        previous = {r["audience"]: r for r in _saved_rules(db, ExecutionPlan.model_validate_json(last["plan"]))}
    changes = []
    for rule in rules:
        before = previous.get(rule["audience"])
        if before is None or before["id"] != rule["id"]:
            changes.append({"audience": rule["audience"], "previous_id": before["id"] if before else None,
                            "previous_decision": before["decision"] if before else None,
                            "next_id": rule["id"], "next_decision": rule["decision"]})
    return {"plan": plan.model_dump(), "rules": rules, "changes": changes}


def _snapshot(db, row, latest_revision):
    plan = ExecutionPlan.model_validate_json(row["plan"])
    rules = _saved_rules(db, plan)
    conflicts = _conflicts(plan.expected_heads, _active(db, plan.project, plan.topic, plan.expected_heads))
    return json.loads(row["result"]) | {
        "code": "snapshot", "rules": rules, "created_at": row["created_at"], "latest_revision": latest_revision,
        "conflicts": conflicts, "is_current": not conflicts and row["revision"] == latest_revision,
    }


def _invoke(db, handler, receipt, rules):
    # Keep the transaction boundary with the guard even if a writer uses "with db"
    # or executescript. This is a misuse check, not a sandbox for untrusted code.
    attempted = False

    def authorize(action, *args):
        nonlocal attempted
        if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
            attempted = True
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(authorize)
    try:
        result = handler.write(db, receipt.copy(), rules)
        if inspect.iscoroutine(result):
            result.close()
        if attempted or result is not None:
            raise TypeError("Invalid transaction writer")
    finally:
        # set_authorizer(None) is only supported from Python 3.11.
        db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)


def _commit(db, actor, plan, request_id, handler):
    key = (plan.project, actor, request_id)
    encoded = json.dumps(plan.model_dump(), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    previous = db.execute("""SELECT plan,result FROM execution_requests
        WHERE project=? AND actor=? AND request_id=?""", key).fetchone()
    if previous:
        if previous["plan"] != encoded:
            return {"code": "request_mismatch"}
        return json.loads(previous["result"]) | {"replayed": True}

    problem, rules = _check(db, plan, handler)
    receipt = {"project": plan.project, "actor": actor, "request_id": request_id,
               "target": plan.target, "topic": plan.topic, "mode": plan.mode,
               "revision": plan.expected_revision + 1, "code": "committed"}
    if not problem and handler is not None:
        # A writer is trusted in-process code. It must use this transaction only;
        # no COMMIT, executescript, separate connection or external side effects.
        db.execute("SAVEPOINT application")
        try:
            _invoke(db, handler, receipt, rules)
        except ExecutionRejected:
            db.execute("ROLLBACK TO application")
            problem = {"code": "execution_rejected"}
        except Exception:
            # Do not echo arbitrary application exceptions or persist a transient rejection.
            db.rollback()
            return {"code": "execution_failed", "retryable": True}
        db.execute("RELEASE application")
    result = (problem or receipt) | {"replayed": False}
    db.execute("""INSERT INTO execution_requests(project,actor,request_id,target,revision,plan,result)
                  VALUES(?,?,?,?,?,?,?)""", (*key, plan.target, result.get("revision"), encoded,
                                           json.dumps(result, ensure_ascii=False)))
    return result


def register_execution(server, path, handlers: Optional[Mapping[tuple[str, str], ExecutionHandler]] = None):
    from contextmesh import connect, publication_result, resolve_groups

    handlers = dict(handlers or {})
    for key, handler in handlers.items():
        if (not isinstance(key, tuple) or len(key) != 2 or not all(isinstance(s, str) and s for s in key)
                or not isinstance(handler, ExecutionHandler)):
            raise ValueError("Map each (project, target) to an ExecutionHandler")

    def failure(error):
        return publication_result({"error": error}, conflict=True)

    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @server.tool(annotations=read_only)
    def prepare_execution(target: Label, topic: Topic, audiences: Annotated[list[Label], Field(min_length=1, max_length=100)],
                          ctx: Context) -> Result:
        """Pin a target's complete audience set and current decision IDs. Preview changes since its last commit.
        This is read-only. Keep the returned plan unchanged.
        """
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            member = _identity(db, ctx)
            if not member:
                return failure({"code": "forbidden"})
            project = member["project"]
            groups = sorted(set(resolve_groups(db, project, audiences).values()))
            handler = handlers.get((project, target))
            mode = "transaction" if handler else "snapshot"
            last = _latest(db, project, target)
            problem = _target_error(last, topic, groups, handler)
            if problem:
                return failure(problem)
            current = _active(db, project, topic, groups)
            if len(current) != len(groups):
                return failure({"code": "missing_rules", "audiences": sorted(set(groups) - current.keys())})
            plan = ExecutionPlan(project=project, topic=topic, target=target, mode=mode,
                                 expected_revision=last["revision"] if last else 0,
                                 expected_heads={g: current[g]["id"] for g in groups})
            return publication_result(_preview(db, plan, list(current.values())))

    @server.tool(annotations=read_only)
    def check_execution(plan: ExecutionPlan, ctx: Context) -> Result:
        """Preview a pinned plan against a single snapshot. This read reserves nothing. Commit always checks again."""
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            member = _identity(db, ctx)
            if not member or member["project"] != plan.project:
                return failure({"code": "forbidden"})
            problem, rules = _check(db, plan, handlers.get((plan.project, plan.target)))
            if problem:
                return failure(problem)
            return publication_result(_preview(db, plan, rules) | {
                "code": "ready", "can_commit": member["role"] == "editor"})

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                              idempotentHint=True, openWorldHint=False))
    def commit_execution(plan: ExecutionPlan, request_id: RequestId, ctx: Context) -> Result:
        """After explicit approval, commit a reviewed plan as one target revision. Editors only.
        Snapshot mode records the rules. Transaction mode also writes the configured application tables.
        Retry with identical request_id and plan.
        A replay is a historical receipt. On conflict re-read and obtain approval for a new plan, never auto-refresh.
        """
        with closing(connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            member = _identity(db, ctx)
            if not member or member["project"] != plan.project or member["role"] != "editor":
                return failure({"code": "forbidden"})
            handler = handlers.get((plan.project, plan.target))
            result = _commit(db, member["name"], plan, request_id, handler)
            return publication_result(result) if result["code"] == "committed" else failure(result)

    @server.tool(annotations=read_only)
    def get_execution(target: Label, ctx: Context,
                      revision: Optional[Annotated[int, Field(ge=1, lt=2**63)]] = None) -> Result:
        """Read an immutable target revision (latest by default), with current drift and supersession status."""
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            member = _identity(db, ctx)
            if not member:
                return failure({"code": "forbidden"})
            last = _latest(db, member["project"], target)
            row = last if revision is None else db.execute("""SELECT * FROM execution_requests
                WHERE project=? AND target=? AND revision=?""", (member["project"], target, revision)).fetchone()
            if not row:
                return failure({"code": "not_found"})
            return publication_result(_snapshot(db, row, last["revision"]))
