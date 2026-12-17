"""Paging over streamable HTTP, driven by real MCP clients (#55).

The 2026-07-28 MCP spec removed protocol sessions, so the paging tools cannot
find "the most recent search" from the connection. These tests run the real
server over HTTP in-process, with the ESS-DIVE API replaced by fakes, and page
with a client on each protocol revision.
"""

import asyncio
import json
import re
import sys
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from essdive_mcp import main as main_module

PAGE_SIZE = 2
TOTAL = 6
HANDLE_PATTERN = re.compile(r'handle="([^"]+)"')
# The server checks the Host header, as it would for a real local server.
BASE_URL = "http://127.0.0.1:8000"


def _dataset(n):
    return {
        "id": f"ess-dive-{n}",
        "viewUrl": f"https://data.ess-dive.lbl.gov/view/doi:10.15485/{n}",
        "dataset": {"name": f"Dataset {n}", "@id": f"doi:10.15485/{n}"},
    }


def _page(start):
    """One page of a fake result set, with cursors that encode the start row."""
    return {
        "total": TOTAL,
        "result": [_dataset(n) for n in range(start, start + PAGE_SIZE)],
        "nextCursor": f"cursor-{start + PAGE_SIZE}" if start + PAGE_SIZE <= TOTAL else None,
        "previousCursor": f"cursor-{start - PAGE_SIZE}" if start > 1 else None,
    }


def _start_from_cursor(cursor):
    return int(cursor.removeprefix("cursor-")) if cursor else 1


async def _fake_search_datasets(self, **kwargs):
    return _page(_start_from_cursor(kwargs.get("cursor")))


async def _fake_get_dataset_versions(self, identifier, page_size=None, cursor=None):
    return _page(_start_from_cursor(cursor))


@asynccontextmanager
async def _http_server():
    """Serve the real streamable HTTP app in-process and yield a client factory.

    Clients reach the app through an in-process connection rather than a
    socket, so the tests cannot be broken by local networking, but every
    request still passes through the server's HTTP transport and session
    handling.
    """
    captured = {}

    async def capture(self, **kwargs):
        captured["server"] = self
        captured["kwargs"] = kwargs

    # Hold every patch while the server runs: the tools read these module
    # globals on each call, and other tests may have left stdio values there.
    with patch.object(main_module.MCPServer, "run_streamable_http_async", capture), \
            patch.object(sys, "argv", ["essdive-mcp", "--transport", "streamable-http"]), \
            patch.object(main_module, "_resolve_startup_api_token", return_value=None), \
            patch.object(main_module, "_SINGLE_CLIENT_SESSION_KEY", None), \
            patch.object(main_module, "_TRUST_TRANSPORT_SESSION_ID", True), \
            patch.object(main_module.ESSDiveClient, "search_datasets", _fake_search_datasets), \
            patch.object(main_module.ESSDiveClient, "get_dataset_versions", _fake_get_dataset_versions):
        # main() starts its own event loop, so it cannot run on this one.
        await asyncio.to_thread(main_module.main)
        kwargs = captured["kwargs"]
        path = kwargs["streamable_http_path"]
        app = captured["server"].streamable_http_app(
            streamable_http_path=path,
            json_response=kwargs["json_response"],
            stateless_http=kwargs["stateless_http"],
        )

        @asynccontextmanager
        async def connect(mode):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as http_client, Client(
                streamable_http_client(f"{BASE_URL}{path}", http_client=http_client),
                mode=mode,
            ) as client:
                # Fail loudly if a client quietly settles on another revision.
                if mode == "legacy":
                    assert client.protocol_version != "2026-07-28"
                else:
                    assert client.protocol_version == mode
                yield client

        async with app.router.lifespan_context(app):
            yield connect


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
async def test_search_pages_forward_and_back_with_a_handle(mode):
    async with _http_server() as connect, connect(mode) as client:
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
async def test_versions_page_forward_and_back_with_a_handle(mode):
    async with _http_server() as connect, connect(mode) as client:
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
async def test_two_searches_keep_separate_handles():
    """Paging one search must not move or replace the other."""
    async with _http_server() as connect, connect("2026-07-28") as client:
        handle_a = _handle(await _call(client, "search-datasets", {"query": "soil"}))
        handle_b = _handle(await _call(client, "search-datasets", {"query": "snow"}))
        assert handle_a != handle_b

        await _call(client, "next-search-page", {"handle": handle_b})
        await _call(client, "next-search-page", {"handle": handle_b})

        a_second = await _call(client, "next-search-page", {"handle": handle_a})
        assert _ids(a_second) == ["ess-dive-3", "ess-dive-4"]


@pytest.mark.asyncio
async def test_a_handle_is_used_from_a_different_connection():
    """Handles outlive connections, so a new client can continue a search."""
    async with _http_server() as connect:
        async with connect("2026-07-28") as client:
            handle = _handle(await _call(client, "search-datasets", {"query": "soil"}))
        async with connect("2026-07-28") as other_client:
            second = await _call(other_client, "next-search-page", {"handle": handle})
        assert _ids(second) == ["ess-dive-3", "ess-dive-4"]


@pytest.mark.asyncio
async def test_raw_output_carries_the_handle():
    async with _http_server() as connect, connect("2026-07-28") as client:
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
async def test_an_unknown_handle_says_to_start_again(tool):
    async with _http_server() as connect, connect("2026-07-28") as client:
        text = await _call(client, tool, {"handle": "search_not-a-real-handle"})
        message = json.loads(text)["error"]["message"]
        assert "unknown or has expired" in message


@pytest.mark.asyncio
async def test_a_search_handle_is_not_accepted_for_versions():
    """The two kinds of handle must not be mixed up."""
    async with _http_server() as connect, connect("2026-07-28") as client:
        handle = _handle(await _call(client, "search-datasets", {"query": "soil"}))
        text = await _call(client, "next-dataset-versions-page", {"handle": handle})
        assert "unknown or has expired" in json.loads(text)["error"]["message"]


@pytest.mark.asyncio
async def test_legacy_sessions_still_page_without_a_handle():
    """Clients that never pass a handle keep the session-based behaviour."""
    async with _http_server() as connect, connect("legacy") as client:
        await _call(client, "search-datasets", {"query": "soil"})
        second = await _call(client, "next-search-page")
        assert _ids(second) == ["ess-dive-3", "ess-dive-4"]


@pytest.mark.asyncio
async def test_without_a_handle_the_error_asks_for_one():
    """A 2026-07-28 client that forgets the handle is told what to pass."""
    async with _http_server() as connect, connect("2026-07-28") as client:
        await _call(client, "search-datasets", {"query": "soil"})
        text = await _call(client, "next-search-page")
        assert "handle" in json.loads(text)["error"]["message"]
