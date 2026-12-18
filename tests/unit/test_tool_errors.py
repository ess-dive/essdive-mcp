"""Failed tool calls must be marked as errors (#56).

Clients read isError to tell a failure from a result. Until #56 every tool
caught its own failures and returned the JSON error as ordinary text, so
clients that check the flag saw a success.
"""

from unittest.mock import patch

import httpx
import pytest
import requests

from essdive_mcp import main as main_module


def _http_status_error(url, status=404, body='{"detail":"Not found"}'):
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        f"Client error '{status}' for url '{url}'",
        request=request,
        response=httpx.Response(status, request=request, text=body),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_a_failed_lookup_is_an_error_with_its_details(mode, http_server, tool_error):
    url = "https://api.ess-dive.lbl.gov/packages/ess-dive-missing"

    async def fail(self, identifier):
        raise _http_status_error(url)

    with patch.object(main_module.ESSDiveClient, "get_dataset", fail):
        async with http_server() as connect, connect(mode) as client:
            result = await client.call_tool("get-dataset", {"id": "ess-dive-missing"})

    error = tool_error(result)["error"]
    assert error["operation"] == "get-dataset"
    assert error["type"] == "HTTPStatusError"
    assert error["context"]["id"] == "ess-dive-missing"
    assert error["http"]["status_code"] == 404
    assert error["http"]["url"] == url
    assert "Not found" in error["http"]["response_body_preview"]


@pytest.mark.asyncio
async def test_a_failed_synchronous_tool_is_an_error(http_server, tool_error):
    """The DeepDive tools are plain functions; they must report errors the same way."""
    def fail(**kwargs):
        response = requests.Response()
        response.status_code = 422
        response.url = "https://fusion.ess-dive.lbl.gov/api/v1/deepdive"
        raise requests.HTTPError("422 Client Error", response=response)

    with patch.object(main_module, "search_ess_deepdive", fail):
        async with http_server() as connect, connect("2026-07-28") as client:
            result = await client.call_tool("search-ess-deepdive", {"field_name": "x"})

    error = tool_error(result)["error"]
    assert error["operation"] == "search-ess-deepdive"
    assert error["http"]["status_code"] == 422


@pytest.mark.asyncio
async def test_a_local_failure_is_an_error_too(http_server, tool_error):
    """Failures that never reach an API, such as bad input, are errors as well."""
    async with http_server() as connect, connect("2026-07-28") as client:
        result = await client.call_tool(
            "lookup-project-portal", {"query": "NGEE", "limit": 0}
        )

    error = tool_error(result)["error"]
    assert error["operation"] == "lookup-project-portal"
    assert error["type"] == "ValueError"
    assert "greater than 0" in error["message"]


@pytest.mark.asyncio
async def test_a_success_is_not_marked_as_an_error(http_server):
    async with http_server() as connect, connect("2026-07-28") as client:
        result = await client.call_tool("search-datasets", {"query": "soil"})

    assert not result.is_error
    assert result.content[0].text.startswith("Found 6 datasets")
