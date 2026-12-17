# Hosted Streamable HTTP Setup

This guide covers the more technical deployment path for running `essdive-mcp` as a hosted MCP server over streamable HTTP.

Most users do not need this page. If you are using Goose Desktop, Codex, Claude Code, or VS Code locally, the `stdio` setup in the main [README](../README.md) is usually the right starting point.

Use this guide when you want to:

- run `essdive-mcp` in a container
- expose the MCP server from a hosted environment
- use streamable HTTP instead of local `stdio`

## Run Locally Over Streamable HTTP

Start the server with streamable HTTP transport:

```bash
uv run essdive-mcp --transport streamable-http --host 0.0.0.0 --port 8000 --path /mcp
```

## Transport Options

- `--transport stdio` keeps the default local-client workflow.
- `--transport streamable-http` enables hosted MCP over HTTP.
- `--host`, `--port`, and `--path` control the bind address and MCP endpoint path.
- `--json-response` enables JSON response mode for streamable HTTP.
- `--stateless-http` disables sessionful streamable HTTP behavior when each request should be handled independently.

## Environment Variables

The same settings can be supplied through environment variables:

```bash
ESSDIVE_MCP_TRANSPORT=streamable-http
ESSDIVE_MCP_HOST=0.0.0.0
ESSDIVE_MCP_PORT=8000
ESSDIVE_MCP_PATH=/mcp
ESSDIVE_MCP_JSON_RESPONSE=false
ESSDIVE_MCP_STATELESS_HTTP=false
```

## Docker

Build the image:

```bash
docker build -t essdive-mcp .
```

Run the container:

```bash
docker run --rm -p 8000:8000 \
  -e ESSDIVE_MCP_TRANSPORT=streamable-http \
  -e ESSDIVE_MCP_HOST=0.0.0.0 \
  -e ESSDIVE_MCP_PORT=8000 \
  essdive-mcp
```

## Notes

- The default container command already starts `essdive-mcp` with `streamable-http` on port `8000` and path `/mcp`.
- If you need authenticated/private-data access, also pass `ESSDIVE_API_TOKEN` into the container.
- Pagination state is stored in memory. That works for a single server instance, but a multi-replica deployment would need shared state such as Redis, and a restart drops it.
- `search-datasets` and `get-dataset-versions` return a handle, and the page tools (`next-search-page` and friends) take it as their `handle` argument. With a handle, paging works for every client, including those with no transport session: clients on the 2026-07-28 protocol, which dropped sessions, and servers started with `--stateless-http`. Handles expire after 30 minutes without use.
- Without a handle, the page tools fall back to the most recent request in the caller's transport session: the `mcp-session-id` header on streamable HTTP, or the `session_id` the SSE endpoint issues. Callers with no trusted session get a fresh slot per request, so they must pass the handle.
- A handle is all a caller needs to page that search, so anyone who obtains one can read its results until it expires. Handles are random and cannot be guessed. Every caller of a server shares its `ESSDIVE_API_TOKEN`, so a handle shows only what any caller of that server could retrieve directly.
