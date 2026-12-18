"""Paging over streamable HTTP, driven by real MCP clients (#55).

The 2026-07-28 MCP spec removed protocol sessions, so the paging tools cannot
find "the most recent search" from the connection. These tests run the real
server over HTTP in-process, with the ESS-DIVE API replaced by fakes, and page
with a client on each protocol revision.
"""

import json
import re

import pytest

HANDLE_PATTERN = re.compile(r'handle="([^"]+)"')


async def _call(client, tool, arguments=None):
    result = await client.call_tool(tool, arguments or {})
    return result.content[0].text


def _ids(text):
    return re.findall(r"ID: (ess-dive-\d+)", text)


def _handle(text):
    match = HANDLE_PATTERN.search(text)
    assert match, f"no handle in output:\n{text}"
    return match.group(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_search_pages_forward_and_back_with_a_handle(mode, http_server):
    async with http_server() as connect, connect(mode) as client:
        first = await _call(client, "search-datasets", {"query": "permafrost"})
        handle = _handle(first)
        assert _ids(first) == ["ess-dive-1", "ess-dive-2"]

        second = await _call(client, "next-search-page", {"handle": handle})
        assert _ids(second) == ["ess-dive-3", "ess-dive-4"]

        third = await _call(client, "next-search-page", {"handle": handle})
        assert _ids(third) == ["ess-dive-5", "ess-dive-6"]

        back = await _call(client, "previous-search-page", {"handle": handle})
        assert _ids(back) == ["ess-dive-3", "ess-dive-4"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_versions_page_forward_and_back_with_a_handle(mode, http_server):
    async with http_server() as connect, connect(mode) as client:
        first = await _call(
            client, "get-dataset-versions", {"id": "doi:10.15485/1"}
        )
        handle = _handle(first)
        assert _ids(first) == ["ess-dive-1", "ess-dive-2"]

        second = await _call(client, "next-dataset-versions-page", {"handle": handle})
        assert _ids(second) == ["ess-dive-3", "ess-dive-4"]

        back = await _call(client, "previous-dataset-versions-page", {"handle": handle})
        assert _ids(back) == ["ess-dive-1", "ess-dive-2"]


@pytest.mark.asyncio
async def test_two_searches_keep_separate_handles(http_server):
    """Paging one search must not move or replace the other."""
    async with http_server() as connect, connect("2026-07-28") as client:
        handle_a = _handle(await _call(client, "search-datasets", {"query": "soil"}))
        handle_b = _handle(await _call(client, "search-datasets", {"query": "snow"}))
        assert handle_a != handle_b

        await _call(client, "next-search-page", {"handle": handle_b})
        await _call(client, "next-search-page", {"handle": handle_b})

        a_second = await _call(client, "next-search-page", {"handle": handle_a})
        assert _ids(a_second) == ["ess-dive-3", "ess-dive-4"]


@pytest.mark.asyncio
async def test_a_handle_is_used_from_a_different_connection(http_server):
    """Handles outlive connections, so a new client can continue a search."""
    async with http_server() as connect:
        async with connect("2026-07-28") as client:
            handle = _handle(await _call(client, "search-datasets", {"query": "soil"}))
        async with connect("2026-07-28") as other_client:
            second = await _call(other_client, "next-search-page", {"handle": handle})
        assert _ids(second) == ["ess-dive-3", "ess-dive-4"]


@pytest.mark.asyncio
async def test_raw_output_carries_the_handle(http_server):
    async with http_server() as connect, connect("2026-07-28") as client:
        raw = json.loads(await _call(
            client, "search-datasets", {"query": "soil", "format": "raw"}
        ))
        second = await _call(
            client, "next-search-page", {"handle": raw["handle"], "format": "summary"}
        )
        assert _ids(second) == ["ess-dive-3", "ess-dive-4"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [
    "next-search-page",
    "previous-search-page",
    "next-dataset-versions-page",
    "previous-dataset-versions-page",
])
async def test_an_unknown_handle_says_to_start_again(tool, http_server, tool_error):
    async with http_server() as connect, connect("2026-07-28") as client:
        result = await client.call_tool(tool, {"handle": "search_not-a-real-handle"})
        assert "unknown or has expired" in tool_error(result)["error"]["message"]


@pytest.mark.asyncio
async def test_a_search_handle_is_not_accepted_for_versions(http_server, tool_error):
    """The two kinds of handle must not be mixed up."""
    async with http_server() as connect, connect("2026-07-28") as client:
        handle = _handle(await _call(client, "search-datasets", {"query": "soil"}))
        result = await client.call_tool("next-dataset-versions-page", {"handle": handle})
        assert "unknown or has expired" in tool_error(result)["error"]["message"]


@pytest.mark.asyncio
async def test_legacy_sessions_still_page_without_a_handle(http_server):
    """Clients that never pass a handle keep the session-based behaviour."""
    async with http_server() as connect, connect("legacy") as client:
        await _call(client, "search-datasets", {"query": "soil"})
        second = await _call(client, "next-search-page")
        assert _ids(second) == ["ess-dive-3", "ess-dive-4"]


@pytest.mark.asyncio
async def test_without_a_handle_the_error_asks_for_one(http_server, tool_error):
    """A 2026-07-28 client that forgets the handle is told what to pass."""
    async with http_server() as connect, connect("2026-07-28") as client:
        await _call(client, "search-datasets", {"query": "soil"})
        result = await client.call_tool("next-search-page", {})
        assert "handle" in tool_error(result)["error"]["message"]
