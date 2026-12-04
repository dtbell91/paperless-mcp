"""Smoke test against a fake Paperless API. Run: python test_server.py"""

import asyncio
import json
import os

import httpx

os.environ.update(PAPERLESS_URL="http://paperless", PAPERLESS_TOKEN="t",
                  MCP_TRANSPORT="stdio", PAPERLESS_MCP_READ_ONLY="false")
import server  # noqa: E402
from fastmcp import Client  # noqa: E402

LABELS = {
    "tags": [{"id": 1, "name": "Inbox", "document_count": 3}, {"id": 2, "name": "Tax", "document_count": 1}],
    "correspondents": [{"id": 5, "name": "ATO", "document_count": 1}],
    "document_types": [{"id": 7, "name": "Notice", "document_count": 1}],
}
DOC = {"id": 42, "title": "Notice of assessment", "created": "2026-08-01", "correspondent": 5,
       "document_type": 7, "tags": [1], "content": "x" * 12_000 + " Closing balance $1,234.56 " + "y" * 13_000
       + " closing BALANCE again ", "notes": [], "added": "2026-08-02"}
calls = []


def handler(req: httpx.Request) -> httpx.Response:
    calls.append((req.method, req.url.path, dict(req.url.params), req.content.decode() or None))
    assert req.headers["Authorization"] == "Token t"
    assert req.headers["Accept"] == "application/json; version=10"
    kind = req.url.path.split("/")[2]
    if req.method == "GET" and kind in LABELS:
        return httpx.Response(200, json={"count": 1, "results": LABELS[kind]})
    if req.url.path == "/api/documents/" and req.method == "GET":
        return httpx.Response(200, json={"count": 1, "results": [{**DOC, "__search_hit__": {"highlights": "notice of <span>assessment</span>"}}]})
    if req.url.path == "/api/documents/bulk_edit/":
        body = json.loads(req.content)
        task_id = "fail" if 99 in body["documents"] else "noperm" if 77 in body["documents"] else "ok"
        return httpx.Response(200, json={"result": "OK", "task_id": task_id})
    if req.url.path == "/api/tasks/" and req.url.params["task_id"] == "noperm":
        return httpx.Response(403, json={"detail": "You do not have permission to perform this action."})
    if req.url.path == "/api/tasks/":  # API v10 shape: paginated, lowercase status, result_data
        if req.url.params["task_id"] == "fail":
            task = {"task_id": "fail", "status": "failure", "result_data": {"error_message": "Insufficient permissions"}}
        else:
            task = {"task_id": "ok", "status": "success", "result_data": {}}
        return httpx.Response(200, json={"count": 1, "results": [task]})
    if req.url.path == "/api/documents/42/notes/":
        if json.loads(req.content)["note"] == "fail":  # Paperless signals a failed save with 200 + error
            return httpx.Response(200, json={"error": "Error saving note, check logs for more detail."})
        return httpx.Response(200, json=[{"id": 1, "note": "ok"}])
    if req.url.path == "/api/documents/42/":
        body = json.loads(req.content) if req.content else {}
        return httpx.Response(200, json={**DOC, **body})
    return httpx.Response(200, json={"name": "new"})


server.client = httpx.AsyncClient(base_url="http://paperless/api", transport=httpx.MockTransport(handler),
                                  headers=server.client.headers)


async def main():
    async with Client(server.mcp) as c:
        tools = {t.name: t.annotations.readOnlyHint for t in await c.list_tools()}
        print("tools:", tools)
        r = await c.call_tool("search_documents", {"query": "assessment", "tags": ["inbox"],
                                                   "correspondent": "ATO", "created_after": "2026-01-01"})
        print("search:", r.data["documents"][0])
        r = await c.call_tool("get_document", {"document_id": 42})
        print("get (default): content", len(r.data["content"]), "of", r.data["content_total_chars"],
              "next", r.data["next_content_offset"])
        r = await c.call_tool("get_document", {"document_id": 42, "max_chars": 999_999})
        print("get (max_chars=999999): content", len(r.data["content"]), "(capped)")
        r = await c.call_tool("find_in_document", {"document_id": 42, "text": "closing balance", "context_chars": 20})
        print("find:", r.data)
        r = await c.call_tool("find_in_document", {"document_id": 42, "text": "  "}, raise_on_error=False)
        print("find empty:", r.content[0].text)
        r = await c.call_tool("update_document", {"document_id": 42, "add_tags": ["Tax"], "remove_tags": ["Inbox"]})
        print("update tags ->", r.data["tags"])
        r = await c.call_tool("bulk_edit", {"document_ids": [42, 43], "add_tags": ["Tax"], "document_type": "Notice"})
        print("bulk:", r.data)
        r = await c.call_tool("bulk_edit", {"document_ids": [42, 99], "add_tags": ["Tax"]}, raise_on_error=False)
        assert r.is_error, "a failed bulk edit task must surface as a tool error"
        print("bulk error:", r.content[0].text)
        r = await c.call_tool("bulk_edit", {"document_ids": [77], "add_tags": ["Tax"]})
        print("bulk without task permission:", r.data)
        r = await c.call_tool("add_note", {"document_id": 42, "note": "Filed as tax notice"})
        print("note:", r.data)
        r = await c.call_tool("add_note", {"document_id": 42, "note": "fail"}, raise_on_error=False)
        assert r.is_error, "a 200 + error response must surface as a tool error"
        print("note error:", r.content[0].text)
        await c.call_tool("create_label", {"kind": "document_types", "name": "Insurance Policy"})
        [created] = [json.loads(b) for m, path, _, b in calls if m == "POST" and path == "/api/document_types/"]
        assert created == {"name": "Insurance Policy", "matching_algorithm": 6, "owner": None}, created
        print("create_label body:", created)
        r = await c.call_tool("search_documents", {"tags": ["Nope"]}, raise_on_error=False)
        print("unknown tag error:", r.content[0].text)
    print("\nrequests sent to Paperless:")
    for call in calls:
        if call[1].startswith("/api/documents"):
            print(" ", call)


asyncio.run(main())
