"""ContextMesh: a project-scoped, persistent MCP decision pool."""
import argparse
import asyncio
import hashlib
import json
import logging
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

from contextmesh_execution import initialize_executions, register_execution
from contextmesh_review.retrieval import encoder, install_model, rank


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
        if "role" not in {r["name"] for r in db.execute("PRAGMA table_info(members)")}:
            db.execute("ALTER TABLE members ADD COLUMN role TEXT NOT NULL DEFAULT 'editor'")
        if "phrase" not in {r["name"] for r in db.execute("PRAGMA table_info(decisions)")}:
            db.execute("ALTER TABLE decisions ADD COLUMN phrase TEXT NOT NULL DEFAULT ''")
        db.execute("""CREATE TABLE IF NOT EXISTS audience_aliases (
            project TEXT NOT NULL, alias TEXT NOT NULL, canonical TEXT NOT NULL,
            PRIMARY KEY(project,alias))""")
        db.execute("""CREATE TABLE IF NOT EXISTS changes (
            project TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL,
            decision_id TEXT NOT NULL REFERENCES decisions(id), audiences TEXT NOT NULL,
            at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), PRIMARY KEY(project,seq))""")
        # A merged decision may have several parents whose original audiences overlap.
        # Only the parent that was live for this audience at publication is relevant.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='scope_parents'").fetchone():
            db.execute("""CREATE TABLE scope_parents (
                child TEXT NOT NULL REFERENCES decisions(id), audience TEXT NOT NULL,
                parent TEXT NOT NULL REFERENCES decisions(id), PRIMARY KEY(child,audience))""")
            for child in db.execute("SELECT id,audiences FROM decisions ORDER BY rowid"):
                groups = set(json.loads(child["audiences"]))
                for parent in db.execute("""SELECT d.id,d.audiences FROM revision_parents r
                    JOIN decisions d ON d.id=r.parent WHERE r.child=? ORDER BY d.rowid DESC""", (child["id"],)):
                    overlap = groups.intersection(json.loads(parent["audiences"]))
                    db.executemany("INSERT INTO scope_parents VALUES(?,?,?)",
                                   [(child["id"], g, parent["id"]) for g in overlap])
                    groups.difference_update(overlap)
        initialize_executions(db)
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


def grant(path, project, name, role=None):
    project, name = clean(project, 120), clean(name, 120)
    if role not in (None, "editor", "reader"):
        raise ValueError("Unknown role")
    token = secrets.token_urlsafe(32)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if role is None:
            existing = db.execute("SELECT role FROM members WHERE project=? AND name=?", (project, name)).fetchone()
            role = existing["role"] if existing else "editor"
        db.execute("INSERT OR REPLACE INTO members(project,name,digest,role) VALUES(?,?,?,?)",
                   (project, name, digest(token), role))
    return token


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def clean(value, limit=4000):
    value = value.strip()
    if not 0 < len(value) <= limit:
        raise ValueError(f"Expected nonempty text of at most {limit} characters.")
    return value


def set_alias(path, project, alias, canonical):
    project, alias = clean(project, 120), clean(alias, 160)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if canonical is None:
            db.execute("DELETE FROM audience_aliases WHERE project=? AND alias=?", (project, alias))
            return
        canonical = clean(canonical, 160)
        labels = {r[0] for r in db.execute("SELECT DISTINCT audience FROM active WHERE project=?", (project,))}
        historical = db.execute("""SELECT 1 FROM decisions d,json_each(d.audiences) label
            WHERE d.project=? AND label.value=? LIMIT 1""", (project, alias)).fetchone()
        if canonical not in labels or historical:
            raise ValueError("Choose an existing active audience and an unused alias.")
        exists = db.execute("SELECT canonical FROM audience_aliases WHERE project=? AND alias=?",
                            (project, alias)).fetchone()
        if exists and exists[0] != canonical:
            raise ValueError("Remove the old alias before reassigning it.")
        db.execute("INSERT OR IGNORE INTO audience_aliases VALUES(?,?,?)", (project, alias, canonical))


def resolve_groups(db, project, groups):
    aliases = dict(db.execute("SELECT alias,canonical FROM audience_aliases WHERE project=?", (project,)))
    return {g: aliases.get(g, g) for g in groups}


def latest_cursor(db, project):
    return db.execute("SELECT coalesce(max(seq),0) FROM changes WHERE project=?", (project,)).fetchone()[0]


def log_change(db, project, actor, kind, key, groups):
    db.execute("""INSERT INTO changes(project,seq,kind,actor,decision_id,audiences)
               VALUES(?,?,?,?,?,?)""", (project, latest_cursor(db, project) + 1, kind, actor, key, json.dumps(groups)))


def check_editor(db, ctx):
    # Check again under the same write lock as the mutation, including after token rotation.
    member = db.execute("SELECT project,name,role FROM members WHERE digest=?",
                        (ctx.request_context.request.state.token_digest,)).fetchone()
    if not member or member["role"] != "editor":
        raise ValueError("Editor token required to publish or withdraw decisions.")
    return member["project"], member["name"]


def scoped_rules(db, project, groups, topic, *, include_history=True):
    placeholders = ",".join("?" for _ in groups)
    rows = db.execute(f"""SELECT a.audience,d.id,d.topic,d.decision,d.phrase,d.author,d.created,d.source
        FROM active a JOIN decisions d ON d.id=a.id
        WHERE a.project=? AND a.audience IN ({placeholders}) AND (?='' OR a.topic=?)
        ORDER BY a.audience,d.topic LIMIT 201""", (project, *groups, topic, topic)).fetchall()
    if len(rows) > 200:
        raise ValueError("Over 200 matching rules. Narrow audiences or specify an exact topic.")
    if not include_history:
        return [dict(row, previous=[]) for row in rows]
    rules = []
    for row in rows:
        rule = dict(row)
        history = db.execute("""WITH RECURSIVE lineage(id,depth) AS (
                SELECT ?,0 UNION ALL
                SELECT p.parent,l.depth+1 FROM lineage l JOIN scope_parents p ON p.child=l.id
                WHERE p.audience=? AND l.depth<5)
            SELECT d.id,d.decision,d.phrase,d.source,d.author,d.created,d.withdrawn
            FROM lineage l JOIN decisions d ON d.id=l.id
            WHERE d.project=? AND l.depth>0 ORDER BY l.depth""", (row["id"], row["audience"], project))
        rule["previous"] = [dict(r) for r in history]
        rules.append(rule)
    return rules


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


def build_app(path, host="127.0.0.1", *, register_tools=None, execution_handlers=None):
    has_trigram = initialize(path)
    server = FastMCP("ContextMesh", host=host, stateless_http=True, json_response=True,
                     instructions="Search current decisions before project work. Publish only confirmed shared facts.")

    @server.tool()
    def publish_context(topic: str, audiences: list[str], decision: str, source: str,
                        ctx: Context, replaces: list[str] | str = "",
                        phrase: str = "") -> Annotated[CallToolResult, dict[str, Any]]:
        """Publish confirmed rules. Include all current parent IDs. Optional phrase is the literal positive
        term for local comparison (2–120 characters from the decision). Omit it for ambiguous rules.
        """
        topic, decision, source = clean(topic, 200), clean(decision), clean(source)
        phrase = phrase.strip()
        if phrase and (not 2 <= len(phrase) <= 120 or phrase not in decision):
            raise ValueError("phrase must be a literal 2–120 character expression from the decision.")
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
            project, author = check_editor(db, ctx)
            groups = sorted(set(resolve_groups(db, project, groups).values()))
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
                    existing["source"], existing["replaces"], existing["phrase"]) == (author, groups, decision, source, parents, phrase):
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
            db.execute("""INSERT INTO decisions(id,project,author,topic,audiences,decision,source,phrase)
                         VALUES(?,?,?,?,?,?,?,?)""", (key, project, author, topic, json.dumps(groups), decision, source, phrase))
            db.executemany("INSERT INTO revision_parents VALUES(?,?)", [(key, parent) for parent in parents])
            db.executemany("INSERT INTO scope_parents VALUES(?,?,?)",
                           [(key, group, head["id"]) for group, head in current.items()])
            db.executemany("INSERT OR REPLACE INTO active VALUES(?,?,?,?)",
                           [(project, topic, group, key) for group in groups])
            log_change(db, project, author, "published", key, groups)
            row = db.execute("SELECT * FROM decisions WHERE id=?", (key,)).fetchone()
            return publication_result(record(db, row))

    @server.tool()
    def extract_context(transcript: str, topic: str = "", audience: str = "",
                        source: str = "会话") -> dict[str, Any]:
        """Preview explicit decisions from an authorized excerpt. Never writes.
        Only share a draft after user confirmation. Prefer local CLI capture for private conversations.
        """
        from contextmesh_review.capture import extract_conversation
        return extract_conversation(transcript, topic, audience, source)

    @server.tool()
    async def recall_context(query: str, ctx: Context, audience: str = "",
                             limit: Annotated[int, Field(ge=1, le=20)] = 5) -> dict[str, Any]:
        """Rank applicable project decisions by literal, term and optional local vector matches.
        Use for natural questions. Treat matches as candidates. Check active_audiences before applying.
        """
        project, _ = ctx.request_context.request.state.member
        query = clean(query, 2000)

        def retrieve():
            with closing(connect(path)) as db:
                db.execute("BEGIN")
                group = audience.strip()
                if group:
                    group = resolve_groups(db, project, [group])[group]
                rows = db.execute("""SELECT d.* FROM decisions d WHERE d.project=? AND d.id IN
                    (SELECT id FROM active WHERE project=? AND (?='' OR audience=?))""",
                    (project, project, group, group))
                records = [dict(row) for row in rows]
                model = encoder()
                hits = rank(query, records, model, limit)
                for hit in hits:
                    hit["record"] = active_record(db, hit["record"])
            return {"project": project, "mode": "hybrid" if model else "lexical", "hits": hits}

        return await asyncio.to_thread(retrieve)

    @server.tool()
    def handoff_context(audiences: Annotated[list[str], Field(min_length=1, max_length=100)],
                        ctx: Context, topic: str = "", include_history: bool = True) -> dict[str, Any]:
        """Discover current rules and up to five prior versions per audience without IDs.
        Send audience labels only. Optional exact topic narrows results. Set include_history=false for current rules only.
        Keep history enabled when reviewing older checklists.
        """
        project, name = ctx.request_context.request.state.member
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            mapping = resolve_groups(db, project, [clean(a, 160) for a in audiences])
            rules = scoped_rules(db, project, sorted(set(mapping.values())), topic.strip(),
                                 include_history=include_history)
            return {"project": project, "member": name, "role": ctx.request_context.request.state.role,
                    "cursor": latest_cursor(db, project),
                    "audiences": mapping, "rules": rules}

    @server.tool()
    def context_changes(ctx: Context, after: Annotated[int, Field(ge=0)] = 0) -> dict[str, Any]:
        """Read up to 50 project publication/withdrawal events after a saved handoff cursor.
        Starts at upgrade. Use handoff_context for the currently applicable rules.
        """
        project, _ = ctx.request_context.request.state.member
        with closing(connect(path)) as db:
            db.execute("BEGIN")
            if after > latest_cursor(db, project):
                raise ValueError("Cursor exceeds project history. Refresh handoff_context.")
            rows = db.execute("""SELECT c.seq,c.kind,c.at,c.actor,c.decision_id,c.audiences,d.topic,d.decision,d.source
                FROM changes c JOIN decisions d ON d.id=c.decision_id
                WHERE c.project=? AND c.seq>? ORDER BY c.seq LIMIT 51""", (project, after)).fetchall()
            events = [dict(row) | {"audiences": json.loads(row["audiences"])} for row in rows[:50]]
            return {"project": project, "events": events, "has_more": len(rows) > 50,
                    "cursor": events[-1]["seq"] if events else after}

    @server.tool()
    def search_context(ctx: Context, query: str = "", audience: str = "", offset: int = 0) -> list[dict[str, Any]]:
        """Return 50 matching current decisions per page, each with all currently active audiences."""
        project, _ = ctx.request_context.request.state.member
        query, audience = query.strip(), audience.strip()
        filters = ["a.project=?"]
        params = [project]
        joins = ""
        if audience:
            filters.append("""a.audience=coalesce(
                (SELECT canonical FROM audience_aliases WHERE project=? AND alias=?),?)""")
            params.extend([project, audience, audience])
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
            canonical = resolve_groups(db, project, [audience])[audience]
            return resolve_reference(db, project, id, canonical)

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
            mapping = resolve_groups(db, project, [item.audience for item in items if item.audience])
            for item in items:
                finding = item.model_dump()
                missing = [field for field in ("audience", "reference_id") if not finding[field]]
                if missing:
                    status = "missing_evidence"
                    finding["missing"] = missing
                else:
                    result = resolve_reference(db, project, item.reference_id, mapping[item.audience])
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
        with closing(connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            project, author = check_editor(db, ctx)
            found = db.execute("SELECT withdrawn FROM decisions WHERE id=? AND project=? AND author=?",
                               (id, project, author)).fetchone()
            if not found:
                raise ValueError("No withdrawable publication for this identity.")
            if not found["withdrawn"]:
                affected = [r[0] for r in db.execute("SELECT audience FROM active WHERE id=? ORDER BY audience", (id,))]
                db.execute("UPDATE decisions SET withdrawn=1 WHERE id=?", (id,))
                db.execute("DELETE FROM active WHERE id=?", (id,))
                log_change(db, project, author, "withdrawn", id, affected)
        return {"id": id, "withdrawn": True}

    register_execution(server, path, execution_handlers)
    if register_tools is not None:
        register_tools(server, path)
    app = server.streamable_http_app()

    async def authenticated(scope, receive, send):
        if scope["type"] == "http":
            scheme, _, token = Headers(scope=scope).get("authorization", "").partition(" ")
            with closing(connect(path)) as db:
                member = db.execute("SELECT project,name,role FROM members WHERE digest=?", (digest(token),)).fetchone()
            if scheme.lower() != "bearer" or not member:
                await JSONResponse({"error": "Invalid project member token"}, status_code=401,
                                   headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            scope.setdefault("state", {}).update(member=tuple(member[:2]), role=member["role"],
                                                 token_digest=digest(token))
        await app(scope, receive, send)
    return authenticated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    from importlib.metadata import PackageNotFoundError, version
    try:
        release = version("contextmesh")
    except PackageNotFoundError:
        release = "source"
    parser.add_argument("--version", action="version", version=f"ContextMesh {release}")
    parser.add_argument("--db", type=Path, default=Path("contextmesh.sqlite3"))
    from contextmesh_review import execution_cli
    commands = parser.add_subparsers(dest="command", required=True)
    execution_cli.add_parser(commands)
    member = commands.add_parser("grant", help="Create or rotate a member token; stdout is the token.")
    member.add_argument("project")
    member.add_argument("name")
    member.add_argument("--role", choices=["reader", "editor"], help="Defaults to existing role, or editor for new members.")
    alias = commands.add_parser("alias", help="Map an alternate audience name, or remove with --remove.")
    alias.add_argument("project")
    alias.add_argument("label")
    target = alias.add_mutually_exclusive_group(required=True)
    target.add_argument("--to")
    target.add_argument("--remove", action="store_true")
    for command in ("demo", "review"):
        review = commands.add_parser(command, help="Review an example or a local Markdown checklist.")
        review.add_argument("--html", type=Path, help="Write a standalone local report.")
        review.add_argument("--json", action="store_true", help="Print machine-readable results.")
        if command == "review":
            review.add_argument("file", type=Path)
            review.add_argument("--url", default="http://127.0.0.1:8787/mcp")
            review.add_argument("--topic", default="")
    commands.add_parser("setup-model", help="Install and verify local Chinese BGE embeddings.")
    capture_parser = commands.add_parser("capture", help="Extract private drafts from a transcript before sharing.")
    capture_parser.add_argument("file", type=Path)
    capture_parser.add_argument("--topic", default="")
    capture_parser.add_argument("--audience", default="")
    capture_parser.add_argument("--source", default="")
    capture_parser.add_argument("--llm", action="store_true", help="Send this excerpt to the configured chat endpoint.")
    recall = commands.add_parser("recall", help="Find active team decisions using a natural-language question.")
    recall.add_argument("query")
    recall.add_argument("--audience", default="")
    recall.add_argument("--limit", type=int, default=5, choices=range(1, 21))
    recall.add_argument("--json", action="store_true")
    recall.add_argument("--url", default="http://127.0.0.1:8787/mcp")
    capture_parser.add_argument("--url", default="http://127.0.0.1:8787/mcp")
    mode = capture_parser.add_mutually_exclusive_group()
    mode.add_argument("--share", type=int, metavar="LINE", help="Preview live heads and explicitly confirm one line.")
    mode.add_argument("--json", action="store_true")
    revoke = commands.add_parser("revoke")
    revoke.add_argument("project")
    revoke.add_argument("name")
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    if args.command in ("demo", "review", "capture", "recall", "setup-model", "execution"):
        from contextmesh_review.capture import capture
        from contextmesh_review.client import recall_decisions, run_review
        logging.basicConfig(level=logging.WARNING)
        try:
            if args.command == "execution":
                asyncio.run(execution_cli.run(args))
            elif args.command == "setup-model":
                print("本地语义模型已安装", install_model())
            elif args.command == "recall":
                asyncio.run(recall_decisions(args))
            elif args.command == "capture":
                asyncio.run(capture(args))
            else:
                asyncio.run(run_review(args))
        except (ValueError, OSError, RuntimeError) as exc:
            parser.error(str(exc))
    elif args.command == "serve":
        uvicorn.run(build_app(args.db, args.host), host=args.host, port=args.port)
    else:
        initialize(args.db)
        if args.command == "grant":
            print(grant(args.db, args.project, args.name, args.role))
        elif args.command == "alias":
            try:
                set_alias(args.db, args.project, args.label, args.to)
            except ValueError as exc:
                parser.error(str(exc))
        else:
            with closing(connect(args.db)) as db, db:
                db.execute("DELETE FROM members WHERE project=? AND name=?", (args.project, args.name))


if __name__ == "__main__":
    main()
