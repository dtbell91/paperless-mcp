"""Minimal, auditable MCP server for a personal Paperless-ngx instance.

Deliberately small: a handful of tools, no delete operations, one transport.
Permissions are enforced by Paperless itself: run this with a token belonging
to a dedicated Paperless user that has no delete or admin rights.
"""

import asyncio
import os
from datetime import date
from typing import Literal

import httpx
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

PAPERLESS_URL = os.environ["PAPERLESS_URL"].rstrip("/")  # e.g. http://paperless:8000
PAPERLESS_TOKEN = os.environ["PAPERLESS_TOKEN"]
PUBLIC_URL = (os.environ.get("PAPERLESS_PUBLIC_URL") or PAPERLESS_URL).rstrip("/")  # empty -> fallback
API_VERSION = os.environ.get("PAPERLESS_API_VERSION", "10")  # Paperless-ngx v3; v9 also works
READ_ONLY = os.environ.get("PAPERLESS_MCP_READ_ONLY", "true").lower() == "true"
MCP_TOKEN = os.environ.get("PAPERLESS_MCP_AUTH_TOKEN")  # required unless MCP_TRANSPORT=stdio
TRANSPORT = os.environ.get("MCP_TRANSPORT", "http")
DEFAULT_CONTENT = 4_000  # characters of OCR text returned per get_document call by default
MAX_CONTENT = 20_000  # hard ceiling per call, whatever Claude asks for

Kind = Literal["tags", "correspondents", "document_types"]

client = httpx.AsyncClient(
    base_url=f"{PAPERLESS_URL}/api",
    headers={
        "Authorization": f"Token {PAPERLESS_TOKEN}",
        "Accept": f"application/json; version={API_VERSION}",
    },
    timeout=30,
)


async def api(method: str, path: str, **kwargs) -> dict | list:
    r = await client.request(method, path, **kwargs)
    if r.is_error:
        # Surface Paperless's own error message (e.g. permission denied) to Claude.
        raise RuntimeError(f"Paperless {r.status_code} on {method} {path}: {r.text[:500]}")
    return r.json() if r.content else {}


async def lookup(kind: Kind) -> dict[int, str]:
    """id -> name for tags, correspondents or document types (personal scale: one page)."""
    data = await api("GET", f"/{kind}/", params={"page_size": 10_000})
    return {item["id"]: item["name"] for item in data["results"]}


async def resolve(kind: Kind, names: list[str]) -> list[int]:
    """Names -> ids, case-insensitive. Fails loudly rather than guessing."""
    by_name = {n.lower(): i for i, n in (await lookup(kind)).items()}
    missing = [n for n in names if n.lower() not in by_name]
    if missing:
        raise ValueError(f"Unknown {kind}: {missing}. Create them first with create_label.")
    return [by_name[n.lower()] for n in names]


async def summarise(docs: list[dict]) -> list[dict]:
    tags, corrs, types = await lookup("tags"), await lookup("correspondents"), await lookup("document_types")
    return [
        {
            "id": d["id"],
            "title": d["title"],
            "created": d["created"],
            "correspondent": corrs.get(d["correspondent"]),
            "document_type": types.get(d["document_type"]),
            "tags": [tags.get(t) for t in d["tags"]],
            "url": f"{PUBLIC_URL}/documents/{d['id']}/details",
            **({"match": d["__search_hit__"].get("highlights")} if d.get("__search_hit__") else {}),
        }
        for d in docs
    ]


auth = StaticTokenVerifier({MCP_TOKEN: {"client_id": "owner", "scopes": []}}) if MCP_TOKEN else None
if TRANSPORT != "stdio" and auth is None:
    raise SystemExit("Refusing to serve HTTP without PAPERLESS_MCP_AUTH_TOKEN.")

mcp = FastMCP(
    "paperless",
    instructions=(
        "Personal document archive (Paperless-ngx). Search before answering questions about "
        "documents, quote what the document says, and include its url. Ask before bulk changes."
    ),
    auth=auth,
)
READ = {"readOnlyHint": True, "openWorldHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}


# ---------------------------------------------------------------- read tools

@mcp.tool(annotations=READ)
async def search_documents(
    query: str | None = None,
    tags: list[str] | None = None,
    correspondent: str | None = None,
    document_type: str | None = None,
    created_after: date | None = None,
    created_before: date | None = None,
    page: int = 1,
) -> dict:
    """Search documents. `query` is Paperless full-text search (supports words, "phrases",
    AND/OR, and fields like title:invoice; plain words don't match notes or custom fields, so
    use notes.note:word or custom_fields.value:word for those). Filters are by name and are ANDed together.
    With no arguments, lists the newest documents."""
    # truncate_content keeps Paperless from sending every result's full OCR text to this server.
    params: dict = {"page": page, "page_size": 25, "ordering": "-created", "truncate_content": "true"}
    if query:
        params["query"] = query
    if tags:
        params["tags__id__all"] = ",".join(map(str, await resolve("tags", tags)))
    if correspondent:
        params["correspondent__id"] = (await resolve("correspondents", [correspondent]))[0]
    if document_type:
        params["document_type__id"] = (await resolve("document_types", [document_type]))[0]
    if created_after:
        params["created__date__gte"] = created_after.isoformat()
    if created_before:
        params["created__date__lte"] = created_before.isoformat()
    data = await api("GET", "/documents/", params=params)
    return {"total": data["count"], "page": page, "documents": await summarise(data["results"])}


@mcp.tool(annotations=READ)
async def get_document(document_id: int, content_offset: int = 0, max_chars: int = DEFAULT_CONTENT) -> dict:
    """Get one document's metadata, notes and the start of its OCR text. To answer a specific
    question about a long document, prefer find_in_document. Otherwise read further by calling
    again with next_content_offset; raise max_chars (up to 20000) only when you need the whole text."""
    doc = await api("GET", f"/documents/{document_id}/")
    [summary] = await summarise([doc])
    text = doc.get("content") or ""
    chunk = text[content_offset : content_offset + max(1, min(max_chars, MAX_CONTENT))]
    return {
        **summary,
        "added": doc.get("added"),
        "original_file_name": doc.get("original_file_name"),
        "notes": [n["note"] for n in doc.get("notes", [])],
        "content": chunk,
        "content_total_chars": len(text),
        "next_content_offset": content_offset + len(chunk) if content_offset + len(chunk) < len(text) else None,
    }


@mcp.tool(annotations=READ)
async def find_in_document(document_id: int, text: str, context_chars: int = 200, max_matches: int = 10) -> dict:
    """Find a word or phrase (case-insensitive) in one document's OCR text and return only the
    surrounding passages, e.g. "closing balance" in a statement. Each match has an offset you can
    pass to get_document as content_offset to read around it."""
    if not text.strip():
        raise ValueError("Give some text to search for.")
    content = (await api("GET", f"/documents/{document_id}/"))["content"] or ""
    lower, needle, context = content.lower(), text.lower(), max(0, min(context_chars, 1_000))
    matches, pos = [], lower.find(needle)
    while pos != -1 and len(matches) < max(1, min(max_matches, 25)):
        start = max(0, pos - context)
        matches.append({"offset": start, "passage": content[start : pos + len(needle) + context]})
        pos = lower.find(needle, pos + len(needle))
    return {"document_id": document_id, "total_matches": lower.count(needle), "matches": matches}


@mcp.tool(annotations=READ)
async def list_labels(kind: Kind) -> list[dict]:
    """List all tags, correspondents or document types, with how many documents use each."""
    data = await api("GET", f"/{kind}/", params={"page_size": 10_000})
    return [{"name": i["name"], "documents": i.get("document_count")} for i in data["results"]]


# --------------------------------------------------------------- write tools
# Registered only when PAPERLESS_MCP_READ_ONLY=false. There are no delete tools.

async def update_document(
    document_id: int,
    title: str | None = None,
    created: date | None = None,
    correspondent: str | None = None,
    document_type: str | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
) -> dict:
    """Change one document's title, date, correspondent, type or tags (by name)."""
    patch: dict = {}
    if title is not None:
        patch["title"] = title
    if created is not None:
        patch["created"] = created.isoformat()
    if correspondent is not None:
        patch["correspondent"] = (await resolve("correspondents", [correspondent]))[0]
    if document_type is not None:
        patch["document_type"] = (await resolve("document_types", [document_type]))[0]
    if add_tags or remove_tags:
        current = set((await api("GET", f"/documents/{document_id}/"))["tags"])
        current |= set(await resolve("tags", add_tags or []))
        current -= set(await resolve("tags", remove_tags or []))
        patch["tags"] = sorted(current)
    if not patch:
        raise ValueError("Nothing to change.")
    [summary] = await summarise([await api("PATCH", f"/documents/{document_id}/", json=patch)])
    return summary


async def bulk_edit(
    document_ids: list[int],
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    correspondent: str | None = None,
    document_type: str | None = None,
) -> str:
    """Apply the same tag/correspondent/type change to many documents at once."""
    ops: list[tuple[str, dict]] = []
    if add_tags or remove_tags:
        ops.append(("modify_tags", {
            "add_tags": await resolve("tags", add_tags or []),
            "remove_tags": await resolve("tags", remove_tags or []),
        }))
    if correspondent:
        ops.append(("set_correspondent", {"correspondent": (await resolve("correspondents", [correspondent]))[0]}))
    if document_type:
        ops.append(("set_document_type", {"document_type": (await resolve("document_types", [document_type]))[0]}))
    if not ops:
        raise ValueError("Nothing to change.")
    results = []
    for method, parameters in ops:
        queued = await api("POST", "/documents/bulk_edit/",
                           json={"documents": document_ids, "method": method, "parameters": parameters})
        status, detail = await wait_for_task(queued.get("task_id"))
        if status == "failure":
            raise RuntimeError(f"Paperless bulk edit {method} failed: {detail or 'no details given'}")
        results.append(f"{method}: " + {"success": "done", "pending": "still running in Paperless"}.get(
            status, "queued (give the Paperless user view permission on tasks to confirm results)"))
    return f"{len(document_ids)} documents. " + "; ".join(results)


async def wait_for_task(task_id: str | None, timeout: float = 15) -> tuple[str, object]:
    """Paperless runs bulk edits as background tasks; wait for the result so failures (e.g. missing
    permissions on some documents) are reported instead of lost. Returns (status, detail)."""
    if not task_id:
        return "unknown", None
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        r = await client.get("/tasks/", params={"task_id": task_id})
        if r.status_code == 403:  # the Paperless user lacks "view" on tasks: can't check, not a failure
            return "unchecked", None
        if r.is_error:
            raise RuntimeError(f"Paperless {r.status_code} on GET /tasks/: {r.text[:500]}")
        data = r.json()
        tasks = data.get("results", []) if isinstance(data, dict) else data  # v10 paginates, v9 doesn't
        if tasks:
            task = tasks[0]
            status = str(task.get("status", "")).lower()
            if status in ("success", "failure", "revoked"):
                detail = task.get("result_data") or task.get("result")  # v10 / v9 field names
                return ("failure" if status == "revoked" else status), detail
        if asyncio.get_running_loop().time() >= deadline:
            return "pending", None
        await asyncio.sleep(0.5)


async def create_label(kind: Kind, name: str) -> dict:
    """Create a new tag, correspondent or document type. Check list_labels first to avoid near-duplicates."""
    # matching_algorithm 6 is "Auto" (learned by the classifier), the Paperless UI's default for
    # new labels. Without it the API creates the label with no matching, so it's never auto-assigned.
    # owner None makes the label unowned, visible to every Paperless user like ones made in the UI by
    # an admin. Without it Paperless makes this server's user the owner, hiding it from other users.
    item = await api("POST", f"/{kind}/", json={"name": name, "matching_algorithm": 6, "owner": None})
    return {"kind": kind, "name": item["name"]}


async def add_note(document_id: int, note: str) -> str:
    """Add a note to a document (e.g. a summary, or why it was filed a certain way)."""
    result = await api("POST", f"/documents/{document_id}/notes/", json={"note": note})
    # Paperless reports a failed save as HTTP 200 with {"error": ...}, not an error status.
    if isinstance(result, dict) and "error" in result:
        raise RuntimeError(f"Paperless could not save the note: {result['error']}")
    return "Note added."


if not READ_ONLY:
    for fn in (update_document, bulk_edit, create_label, add_note):
        mcp.tool(fn, annotations=WRITE)

if __name__ == "__main__":
    if TRANSPORT == "stdio":
        mcp.run()
    else:
        mcp.run(transport="http", host="0.0.0.0", port=int(os.environ.get("MCP_PORT", "8000")))
