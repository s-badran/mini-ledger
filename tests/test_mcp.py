import json
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp import Client, MCPError
from mcp.server import MCPServer
from mcp.types import TextContent, TextResourceContents
from sqlalchemy.orm import Session, sessionmaker

from mcp_server.server import create_server


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def mcp_server(session_factory: sessionmaker[Session]) -> MCPServer:
    return create_server(session_factory)


@pytest.mark.anyio
async def test_list_accounts_tool(mcp_server: MCPServer, chart: dict[str, Any]) -> None:
    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        tools = await mcp_client.list_tools()
        result = await mcp_client.call_tool("list_accounts", {})

    assert {tool.name for tool in tools.tools} == {
        "list_accounts",
        "get_balance",
        "get_entry",
        "list_entries",
        "post_entry",
    }
    assert not result.is_error
    structured = result.model_dump(by_alias=True).get("structuredContent")
    assert structured is not None
    assert [account["code"] for account in structured["result"]] == sorted(chart)


@pytest.mark.anyio
async def test_server_instructions_and_close_month_prompt(mcp_server: MCPServer) -> None:
    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        prompts = await mcp_client.list_prompts()
        result = await mcp_client.get_prompt("close_the_month", {"month": "2026-03"})

    instructions = mcp_server.instructions or ""
    prompt_content = result.messages[0].content
    assert isinstance(prompt_content, TextContent)
    assert "minor units" in instructions
    assert "idempotency_key" in instructions
    assert [prompt.name for prompt in prompts.prompts] == ["close_the_month"]
    assert result.messages[0].role == "user"
    assert "2026-03" in prompt_content.text
    assert "Do not post or change entries" in prompt_content.text


@pytest.mark.anyio
async def test_accounts_and_balance_resources(mcp_server: MCPServer, chart: dict[str, Any]) -> None:
    account_id = chart["1000"]
    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        resources = await mcp_client.list_resources()
        templates = await mcp_client.list_resource_templates()
        accounts_result = await mcp_client.read_resource("ledger://accounts")
        balance_result = await mcp_client.read_resource(f"ledger://accounts/{account_id}/balance")

    assert {resource.uri for resource in resources.resources} == {"ledger://accounts"}
    assert {template.uri_template for template in templates.resource_templates} == {
        "ledger://accounts/{account_id}/balance"
    }
    assert isinstance(accounts_result.contents[0], TextResourceContents)
    assert isinstance(balance_result.contents[0], TextResourceContents)
    accounts = json.loads(accounts_result.contents[0].text)
    balance = json.loads(balance_result.contents[0].text)
    assert [account["code"] for account in accounts] == sorted(chart)
    assert balance["account_id"] == account_id
    assert balance["balance"] == 0


@pytest.mark.anyio
async def test_get_balance_tool(mcp_server: MCPServer, chart: dict[str, Any]) -> None:
    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        result = await mcp_client.call_tool("get_balance", {"account_id": chart["1000"]})

    assert not result.is_error
    structured = result.model_dump(by_alias=True)["structuredContent"]
    assert structured["account_id"] == chart["1000"]
    assert structured["balance"] == 0
    assert structured["normal_side"] == "debit"


@pytest.mark.anyio
async def test_missing_balance_resource_is_protocol_error(mcp_server: MCPServer) -> None:
    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        with pytest.raises(MCPError, match="no such account"):
            await mcp_client.read_resource(f"ledger://accounts/{uuid.uuid4()}/balance")


@pytest.mark.anyio
async def test_post_entry_replays_and_list_entries_exposes_id(
    mcp_server: MCPServer,
    chart: dict[str, Any],
) -> None:
    arguments = {
        "description": "MCP post test",
        "lines": [
            {"account_id": chart["1000"], "side": "debit", "amount": 1250},
            {"account_id": chart["4000"], "side": "credit", "amount": 1250},
        ],
        "idempotency_key": "mcp-post-test",
    }

    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        first = await mcp_client.call_tool("post_entry", arguments)
        replay = await mcp_client.call_tool("post_entry", arguments)
        page = await mcp_client.call_tool("list_entries", {"limit": 10})

    assert not first.is_error
    assert not replay.is_error
    first_entry = first.model_dump(by_alias=True)["structuredContent"]
    replay_entry = replay.model_dump(by_alias=True)["structuredContent"]
    listed_page = page.model_dump(by_alias=True)["structuredContent"]
    assert replay_entry["id"] == first_entry["id"]
    assert replay_entry["description"] == "MCP post test"
    assert [entry["id"] for entry in listed_page["items"]] == [first_entry["id"]]
    assert listed_page["next_cursor"] is None


@pytest.mark.anyio
async def test_post_entry_without_key_creates_two_entries(
    mcp_server: MCPServer,
    chart: dict[str, Any],
) -> None:
    arguments = {
        "description": "MCP unkeyed post test",
        "lines": [
            {"account_id": chart["1000"], "side": "debit", "amount": 1250},
            {"account_id": chart["4000"], "side": "credit", "amount": 1250},
        ],
    }

    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        first = await mcp_client.call_tool("post_entry", arguments)
        second = await mcp_client.call_tool("post_entry", arguments)
        page = await mcp_client.call_tool("list_entries", {"limit": 10})

    first_entry = first.model_dump(by_alias=True)["structuredContent"]
    second_entry = second.model_dump(by_alias=True)["structuredContent"]
    listed_page = page.model_dump(by_alias=True)["structuredContent"]
    assert not first.is_error
    assert not second.is_error
    assert first_entry["id"] != second_entry["id"]
    assert {entry["id"] for entry in listed_page["items"]} == {
        first_entry["id"],
        second_entry["id"],
    }


@pytest.mark.anyio
async def test_unbalanced_post_returns_tool_error(
    mcp_server: MCPServer,
    chart: dict[str, Any],
) -> None:
    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        result = await mcp_client.call_tool(
            "post_entry",
            {
                "lines": [
                    {"account_id": chart["1000"], "side": "debit", "amount": 100},
                    {"account_id": chart["4000"], "side": "credit", "amount": 90},
                ]
            },
        )

    assert result.is_error
    assert isinstance(result.content[0], TextContent)
    assert "entry does not balance" in result.content[0].text


@pytest.mark.anyio
async def test_get_entry_tool_returns_entry_and_lines(
    mcp_server: MCPServer,
    client: TestClient,
    chart: dict[str, Any],
) -> None:
    response = client.post(
        "/entries",
        json={
            "description": "MCP read test",
            "lines": [
                {"account_id": chart["1000"], "side": "debit", "amount": 1250},
                {"account_id": chart["4000"], "side": "credit", "amount": 1250},
            ],
        },
    )
    assert response.status_code == 201, response.text
    entry_id = response.json()["id"]

    async with Client(mcp_server, raise_exceptions=True) as mcp_client:
        result = await mcp_client.call_tool("get_entry", {"entry_id": entry_id})

    assert not result.is_error
    structured = result.model_dump(by_alias=True).get("structuredContent")
    assert structured is not None
    assert structured["id"] == entry_id
    assert structured["description"] == "MCP read test"
    assert len(structured["lines"]) == 2
