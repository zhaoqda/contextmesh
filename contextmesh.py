"""ContextMesh: a project-scoped, persistent MCP decision pool."""
import argparse
import hashlib
import json
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any, Optional
from uuid import uuid4

import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.datastructures import Headers
from starlette.responses import JSONResponse


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def initialize(path):
    with closing(connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS members (
          project TEXT NOT NULL, name TEXT NOT NULL, digest TEXT NOT NULL UNIQUE,
          PRIMARY KEY(project, name)
        );
        CREATE TABLE IF NOT EXISTS decisions (
          id TEXT PRIMARY KEY, project TEXT NOT NULL, author TEXT NOT NULL,
          topic TEXT NOT NULL, audiences TEXT NOT NULL, decision TEXT NOT NULL,
          source TEXT NOT NULL, replaces TEXT REFERENCES decisions(id),
          created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          withdrawn INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS decisions_project ON decisions(project,topic);
        CREATE TABLE IF NOT EXISTS active (
          project TEXT NOT NULL, topic TEXT NOT NULL, audience TEXT NOT NULL,
          id TEXT NOT NULL REFERENCES decisions(id), PRIMARY KEY(project,topic,audience)
        );
        """)
        db.execute("CREATE INDEX IF NOT EXISTS active_id ON active(id,audience)")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='revision_parents'").fetchone():
            db.execute("""CREATE TABLE revision_parents (
                child TEXT NOT NULL REFERENCES decisions(id),
                parent TEXT NOT NULL REFERENCES decisions(id),
                PRIMARY KEY(child,parent))""")
            db.execute("""INSERT INTO revision_parents SELECT id,replaces FROM decisions
                          WHERE replaces IS NOT NULL""")
        return initialize_search(db)


def initialize_search(db):
    # The source text and original scopes are immutable. Joining live bindings at
    # query time also excludes withdrawn decisions and partially replaced scopes.
    installed = db.execute("SELECT 1 FROM sqlite_master WHERE name='scope_search'").fetchone()
    try:
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS scope_search USING fts5(
            decision_id UNINDEXED, audience UNINDEXED, body, tokenize='trigram')""")
        if installed:
            db.execute("SELECT rowid FROM scope_search LIMIT 0")
            return True
    except sqlite3.OperationalError as exc:
        if not any(message in str(exc) for message in ("no such module: fts5", "no such tokenizer: trigram")):
            raise
        if installed:
            raise RuntimeError("This database uses FTS5 trigram. Open it with a compatible SQLite build.") from exc
        return False

    db.execute("""INSERT INTO scope_search(decision_id,audience,body)
        SELECT d.id,j.value,d.topic||' '||d.decision||' '||d.source||' '||j.value
        FROM decisions d,json_each(d.audiences) j""")
    db.execute("""CREATE TRIGGER index_publication AFTER INSERT ON decisions BEGIN
        INSERT INTO scope_search(decision_id,audience,body)
        SELECT NEW.id,value,NEW.topic||' '||NEW.decision||' '||NEW.source||' '||value
        FROM json_each(NEW.audiences);
        END""")
    return True


def grant(path, project, name):
    project, name = clean(project, 120), clean(name, 120)
    token = secrets.token_urlsafe(32)
    with closing(connect(path)) as db, db:
        db.execute("INSERT OR REPLACE INTO members VALUES(?,?,?)",
                   (project, name, digest(token)))
    return token


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def clean(value, limit=4000):
    value = value.strip()
    if not 0 < len(value) <= limit:
        raise ValueError(f"Expected nonempty text of at most {limit} characters.")
    return value


def record(db, row):
    data = dict(row)
    data["audiences"] = json.loads(data["audiences"])
    data["withdrawn"] = bool(data["withdrawn"])
    data["replaces"] = [r[0] for r in db.execute(
        "SELECT parent FROM revision_parents WHERE child=? ORDER BY parent", (data["id"],))]
    return data


def active_record(db, row):
    data = record(db, row)
    data["active_audiences"] = [r[0] for r in db.execute(
        "SELECT audience FROM active WHERE id=? ORDER BY audience", (row["id"],))]
    return data


def publication_result(data, *, conflict=False):
    return CallToolResult(isError=conflict, structuredContent=data,
                          content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))])


class ChecklistItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    audience: Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)]] = None
    reference_id: Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)]] = None


def resolve_reference(db, project, reference_id, audience):
    cited = db.execute("SELECT topic,audiences FROM decisions WHERE id=? AND project=?",
                       (reference_id, project)).fetchone()
    if not cited:
        return {"status": "unknown_reference"}
    if audience not in json.loads(cited["audiences"]):
        return {"status": "scope_mismatch", "id": reference_id, "audience": audience}
    head = db.execute("""SELECT d.* FROM active a JOIN decisions d ON a.id=d.id
                         WHERE a.project=? AND a.topic=? AND a.audience=?""",
                      (project, cited["topic"], audience)).fetchone()
    status = "no_current_rule"
    if head:
        status = "current" if head["id"] == reference_id else "needs_review"
    return {"status": status, "cited_id": reference_id, "audience": audience,
            "current": record(db, head) if head else None}


def build_app(path, host="127.0.0.1"):
    has_trigram = initialize(path)
    server = FastMCP("ContextMesh", host=host, stateless_http=True, json_response=True,
                     instructions="Search current decisions before project work. Publish only confirmed shared facts.")

    @server.tool()
    def publish_context(topic: str, audiences: list[str], decision: str, source: str,
                        ctx: Context, replaces: list[str] | str = "") -> Annotated[CallToolResult, dict[str, Any]]:
        """Publish for named scopes. Supply every distinct current parent ID, including both sides of a merge."""
        project, author = ctx.request_context.request.state.member
        topic, decision, source = clean(topic, 200), clean(decision), clean(source)
        if not 1 <= len(audiences) <= 100:
            raise ValueError("Provide 1–100 explicit audiences.")
        groups = sorted({clean(x, 160) for x in audiences})
        if isinstance(replaces, str):
            replaces = [replaces] if replaces else []
        if len(replaces) > 100:
            raise ValueError("Provide at most 100 parent IDs.")
        parents = sorted({clean(key, 160) for key in replaces})
        with closing(connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in groups)
            current = {r["audience"]: r for r in db.execute(
                f"""SELECT a.audience,d.id,d.author FROM active a JOIN decisions d ON d.id=a.id
                WHERE a.project=? AND a.topic=? AND a.audience IN ({placeholders})""",
                (project, topic, *groups))}
            heads = {r["id"] for r in current.values()}
            if len(heads) == 1 and len(current) == len(groups):
                row = db.execute("SELECT * FROM decisions WHERE id=?", (next(iter(heads)),)).fetchone()
                existing = record(db, row)
                if (existing["author"], existing["audiences"], existing["decision"],
                    existing["source"], existing["replaces"]) == (author, groups, decision, source, parents):
                    return publication_result(existing)
            if heads != set(parents):
                scopes = []
                for group in groups:
                    head = current.get(group)
                    scopes.append({"audience": group, "current_id": head["id"] if head else None,
                                   "author": head["author"] if head else None})
                error = {"code": "version_conflict", "topic": topic, "current_heads": scopes,
                         "unexpected_ids": sorted(heads.difference(parents)),
                         "unused_replaces": sorted(set(parents) - heads)}
                return publication_result({"error": error}, conflict=True)
            key = str(uuid4())
            db.execute("""INSERT INTO decisions(id,project,author,topic,audiences,decision,source)
                         VALUES(?,?,?,?,?,?,?)""", (key, project, author, topic, json.dumps(groups), decision, source))
            db.executemany("INSERT INTO revision_parents VALUES(?,?)", [(key, parent) for parent in parents])
            db.executemany("INSERT OR REPLACE INTO active VALUES(?,?,?,?)",
                           [(project, topic, group, key) for group in groups])
            row = db.execute("SELECT * FROM decisions WHERE id=?", (key,)).fetchone()
            return publication_result(record(db, row))

    @server.tool()
    def search_context(ctx: Context, query: str = "", audience: str = "", offset: int = 0) -> list[dict[str, Any]]:
        """Return 50 matching current decisions per page, each with all currently active audiences."""
        project, _ = ctx.request_context.request.state.member
        query, audience = query.strip(), audience.strip()
        filters = ["a.project=?"]
        params = [project]
        joins = ""
        if audience:
            filters.append("a.audience=?")
            params.append(audience)
        if query:
            joins = "JOIN decisions t ON t.id=a.id"
            if has_trigram and len(query) >= 3 and "\x00" not in query:
                joins += " JOIN scope_search f ON f.decision_id=a.id AND f.audience=a.audience"
                filters.append("f.body MATCH ?")
                params.append('"' + query.replace('"', '""') + '"')
            # Preserve the literal substring contract, including ASCII case folding.
            filters.append("instr(lower(t.topic||' '||t.decision||' '||t.source||' '||a.audience),lower(?))>0")
            params.append(query)
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            rows = db.execute(f"""SELECT d.* FROM decisions d WHERE d.id IN
                (SELECT a.id FROM active a {joins} WHERE {" AND ".join(filters)})
                ORDER BY d.created DESC,d.id LIMIT 50 OFFSET ?""", (*params, max(0, offset)))
            return [active_record(db, row) for row in rows]

    @server.tool()
    def check_reference(id: str, audience: str, ctx: Context) -> dict[str, Any]:
        """Check whether a task's cited decision is current for its audience; return the replacement and source."""
        project, _ = ctx.request_context.request.state.member
        audience = clean(audience, 160)
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            return resolve_reference(db, project, id, audience)

    @server.tool()
    def review_checklist(items: Annotated[list[ChecklistItem], Field(min_length=1, max_length=100)],
                         ctx: Context) -> dict[str, Any]:
        """Check up to 100 checklist citations in one snapshot. Supply item IDs, audiences and decision IDs.
        Returns ordered findings and current decisions keyed by ID. Missing evidence is flagged per item.
        """
        project, _ = ctx.request_context.request.state.member
        counts = {"needs_review": 0, "current": 0, "unresolved": 0}
        findings = []
        decisions = {}
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            for item in items:
                finding = item.model_dump()
                missing = [field for field in ("audience", "reference_id") if not finding[field]]
                if missing:
                    status = "missing_evidence"
                    finding["missing"] = missing
                else:
                    result = resolve_reference(db, project, item.reference_id, item.audience)
                    status = result["status"]
                    current = result.get("current")
                    if current:
                        finding["current_id"] = current["id"]
                        decisions[current["id"]] = current
                finding["status"] = status
                findings.append(finding)
                counts[status if status in ("needs_review", "current") else "unresolved"] += 1
        return {"counts": counts, "items": findings, "decisions": decisions}

    @server.tool()
    def recent_context(ctx: Context, offset: int = 0) -> list[dict[str, Any]]:
        """List publications newest first, including replaced and withdrawn records, with currently active audiences."""
        project, _ = ctx.request_context.request.state.member
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT * FROM decisions WHERE project=? ORDER BY rowid DESC LIMIT 50 OFFSET ?",
                              (project, max(0, offset)))
            return [active_record(db, row) for row in rows]

    @server.tool()
    def withdraw_context(id: str, ctx: Context) -> dict[str, Any]:
        """Withdraw one's own publication from current results. Historical metadata is retained; older rules do not revive."""
        project, author = ctx.request_context.request.state.member
        with closing(connect(path)) as db, db:
            found = db.execute("UPDATE decisions SET withdrawn=1 WHERE id=? AND project=? AND author=?",
                               (id, project, author))
            if not found.rowcount:
                raise ValueError("No withdrawable publication for this identity.")
            db.execute("DELETE FROM active WHERE id=?", (id,))
        return {"id": id, "withdrawn": True}

    app = server.streamable_http_app()

    async def authenticated(scope, receive, send):
        if scope["type"] == "http":
            scheme, _, token = Headers(scope=scope).get("authorization", "").partition(" ")
            with closing(connect(path)) as db:
                member = db.execute("SELECT project,name FROM members WHERE digest=?", (digest(token),)).fetchone()
            if scheme.lower() != "bearer" or not member:
                await JSONResponse({"error": "Invalid project member token"}, status_code=401,
                                   headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            scope.setdefault("state", {})["member"] = tuple(member)
        await app(scope, receive, send)
    return authenticated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("contextmesh.sqlite3"))
    commands = parser.add_subparsers(dest="command", required=True)
    member = commands.add_parser("grant", help="Create or rotate a member token; stdout is the token.")
    member.add_argument("project")
    member.add_argument("name")
    revoke = commands.add_parser("revoke")
    revoke.add_argument("project")
    revoke.add_argument("name")
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    if args.command == "serve":
        uvicorn.run(build_app(args.db, args.host), host=args.host, port=args.port)
    else:
        initialize(args.db)
        if args.command == "grant":
            print(grant(args.db, args.project, args.name))
        else:
            with closing(connect(args.db)) as db, db:
                db.execute("DELETE FROM members WHERE project=? AND name=?", (args.project, args.name))


if __name__ == "__main__":
    main()
