"""Shared fixtures for the unit tests."""

import asyncio
import json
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


@pytest.fixture
def http_server():
    """The real server over streamable HTTP, in-process; see _http_server."""
    return _http_server


# Every tool error reply starts with this, followed by the JSON error payload.
TOOL_ERROR_PREFIX = "Error executing tool "


def parse_tool_error(result):
    """Return the JSON payload of an error result, checking it is flagged."""
    assert result.is_error, "a failed call must be marked as an error"
    text = result.content[0].text
    assert text.startswith(TOOL_ERROR_PREFIX), text
    return json.loads(text[text.index("{"):])


@pytest.fixture
def tool_error():
    return parse_tool_error
