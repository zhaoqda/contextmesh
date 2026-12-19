"""Opt-in MCP tool for the isolated login fixture. Never registered by contextmesh serve."""
import json
from contextlib import closing
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import Context
from mcp.types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from contextmesh import connect, digest, publication_result

from .relay import PILOT, PUBLIC, QUERY

Method = Literal["sms", "email"]


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Reference(Strict):
    decision_id: str = Field(pattern=r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
    version: str = Field(pattern=r"^D[1-9][0-9]*$")


class Config(Reference):
    method: Method


class Case(Reference):
    allow: Method
    deny: Method


class Versions(Strict):
    企业试点: Reference
    公众版: Reference


class Implementation(Strict):
    企业试点: Config
    公众版: Config


class Acceptance(Strict):
    企业试点: Case
    公众版: Case


class Application(Strict):
    project: Literal["Login"]
    expected_versions: Versions
    dev: Implementation
    qa: Acceptance


def evaluate(db, project, data):
    try:
        proposal = Application.model_validate(data).model_dump()
    except ValidationError as exc:
        return {"code": "invalid_output", "issues": [
            {"field": list(item["loc"]), "kind": item["type"]} for item in exc.errors()
        ]}
    # The publication sequence is project-local and immutable. Never trust a client
    # alias like D2 without also checking its UUID, topic and current audience.
    current = {r["audience"]: dict(r) for r in db.execute("""
        SELECT a.audience, a.id AS decision_id, 'D'||c.seq AS version, d.decision AS method
        FROM active a JOIN decisions d ON d.id=a.id AND d.project=a.project
        JOIN changes c ON c.project=a.project AND c.decision_id=a.id AND c.kind='published'
        WHERE a.project=? AND a.topic=? AND a.audience IN (?,?) AND d.withdrawn=0
        """, (project, QUERY["topic"], PILOT, PUBLIC))}
    changed, invalid = {}, []
    for group, ref in proposal["expected_versions"].items():
        active = current.get(group)
        dev, qa = proposal["dev"][group], proposal["qa"][group]
        if active is None or any(active[k] != v for k, v in ref.items()):
            changed[group] = active
        elif (any(row[k] != v for row in (dev, qa) for k, v in ref.items())
              or dev["method"] != active["method"] or qa["allow"] != active["method"]
              or qa["deny"] == qa["allow"]):
            invalid.append(group)
    if changed:
        return {"code": "version_conflict", "current": changed}
    if invalid:
        return {"code": "inconsistent_artifacts", "audiences": invalid}
    return {"code": "applied", "versions": proposal["expected_versions"]}


def register_login(server, path):
    with closing(connect(path)) as db, db:
        # The committed row IS the business config. No filesystem write after CAS.
        db.executescript("""
            CREATE TABLE IF NOT EXISTS login_releases (
                seq INTEGER PRIMARY KEY, project TEXT NOT NULL, actor TEXT NOT NULL,
                request_id TEXT NOT NULL, payload TEXT NOT NULL,
                UNIQUE(project,actor,request_id));
            CREATE TABLE IF NOT EXISTS login_audit (
                seq INTEGER PRIMARY KEY, project TEXT NOT NULL, actor TEXT NOT NULL,
                request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, result TEXT NOT NULL,
                at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
            CREATE INDEX IF NOT EXISTS login_requests ON login_audit(project,actor,request_id,seq);
        """)

    @server.tool()
    def apply_login(request_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,96}$")],
                    payload: dict[str, Any], ctx: Context) -> Annotated[CallToolResult, dict[str, Any]]:
        """Apply a complete development and acceptance bundle to the disposable Login example."""
        state = ctx.request_context.request.state
        project, actor = state.member
        key = (project, actor, request_id)
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        fingerprint = digest(body)
        with closing(connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            editor = db.execute("""SELECT 1 FROM members WHERE project=? AND name=?
                                AND digest=? AND role='editor'""", (project, actor, state.token_digest)).fetchone()
            previous = db.execute("""SELECT fingerprint,result FROM login_audit
                                  WHERE project=? AND actor=? AND request_id=? AND
                                  json_extract(result,'$.code')!='forbidden' ORDER BY seq LIMIT 1""", key).fetchone()
            if not editor or project != "Login" or payload.get("project") != project:
                result = {"code": "forbidden"}
            elif previous:
                if previous["fingerprint"] != fingerprint:
                    result = {"code": "request_mismatch"}
                else:
                    result = json.loads(previous["result"]) | {"replayed": True}
            else:
                result = evaluate(db, project, payload)
                if result["code"] == "applied":
                    result["release"] = db.execute("""INSERT INTO login_releases
                        (project,actor,request_id,payload) VALUES(?,?,?,?)""", (*key, body)).lastrowid
            db.execute("""INSERT INTO login_audit(project,actor,request_id,fingerprint,result)
                       VALUES(?,?,?,?,?)""", (*key, fingerprint, json.dumps(result, ensure_ascii=False)))
        ok = result["code"] == "applied"
        return publication_result(result if ok else {"error": result}, conflict=not ok)
