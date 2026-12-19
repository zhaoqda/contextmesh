"""Exploratory replay of written notes and current-only prompts. Constrain syntax, never encode the answer."""
import argparse
import asyncio
import json
from pathlib import Path
from time import monotonic

import httpx

from .comparison import errors
from .delivery import require
from .relay import ROLES, schema


async def probe(source, port, output):
    tasks = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines()]
    tasks = [t for t in tasks if t["arm"] in ("current", "note")]
    require(len(tasks) == 8, "expected four tasks per input")
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=90) as client:
        names = {row["id"] for row in (await client.get("/v1/models")).raise_for_status().json()["data"]}
        require(all(t["model"] in names for t in tasks), "unexpected model")
        with output.open("x", encoding="utf-8") as stream:
            for t in tasks:
                for role in ROLES:
                    original = t["roles"][role][0]
                    fmt = {"type": "json_object", "schema": schema(role, t["spec"]["groups"])}
                    request = t["params"] | {"model": t["model"], "messages": original["messages"],
                                             "seed": original["seed"], "response_format": fmt}
                    started = monotonic()
                    result = await client.post("/v1/chat/completions", json=request)
                    result.raise_for_status()
                    body = result.json()
                    raw = body["choices"][0]["message"]["content"]
                    try:
                        parsed = json.loads(raw)
                    except json.JSONDecodeError:
                        parsed = None
                    entry = {"source_id": t["id"], "arm": t["arm"], "role": role, "request": request, "raw": raw,
                             "usage": body["usage"], "seconds": round(monotonic() - started, 3),
                             "before": original["failures"], "after": errors(role, parsed, t["spec"])}
                    print(json.dumps(entry, ensure_ascii=False), file=stream, flush=True)
                    print(t["spec"]["seed"], role, entry["before"], entry["after"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    asyncio.run(probe(args.source, args.port, args.output))
