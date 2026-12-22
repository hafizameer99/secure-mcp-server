"""Talk to the server through a real MCP client session (in-process)."""

import asyncio
import json
from datetime import date

from mcp import Client

from secure_mcp_server import db
from secure_mcp_server.server import build_server
from secure_mcp_server.service import Service

TODAY = date(2026, 1, 15)


def server_for(email):
    return build_server(Service(db.connect(":memory:", today=TODAY), email, today=lambda: TODAY))


def text(result):
    return json.loads(result.content[0].text)


def test_tools_are_listed_with_safety_annotations():
    async def go():
        async with Client(server_for("bob@example.com")) as client:
            return {t.name: t for t in (await client.list_tools()).tools}

    tools = asyncio.run(go())
    assert set(tools) == {"whoami", "list_projects", "list_tasks", "project_status", "propose_task_update",
                          "propose_new_task", "confirm_action", "cancel_action", "audit_log"}
    assert tools["list_tasks"].annotations.read_only_hint is True
    assert tools["confirm_action"].annotations.read_only_hint is False


def test_propose_and_confirm_over_mcp():
    async def go():
        async with Client(server_for("bob@example.com")) as client:
            tasks = text(await client.call_tool("list_tasks", {"mine_only": True, "overdue_only": True}))["tasks"]
            proposal = text(await client.call_tool("propose_task_update", {"task_id": tasks[0]["id"], "status": "done"}))
            done = text(await client.call_tool("confirm_action", {"confirm_token": proposal["confirm_token"]}))
            return tasks, done

    tasks, done = asyncio.run(go())
    assert tasks[0]["title"] == "Build pricing page"
    assert done["task"]["status"] == "done"


def test_denied_call_returns_a_tool_error_not_a_crash():
    async def go():
        async with Client(server_for("dave@example.com")) as client:
            return await client.call_tool("propose_new_task", {"project_id": 1, "title": "x"})

    result = asyncio.run(go())
    assert result.is_error
    assert "read-only" in result.content[0].text
