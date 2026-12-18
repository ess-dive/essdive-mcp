"""Tests for ESS-DIVE MCP Server."""

from essdive_mcp import main as main_module
from essdive_mcp.main import (
    _mcp_context_session_id,
    ESSDiveClient,
    get_api_key,
    parse_flmd_file,
    sanitize_tsv_field,
    _norm_header_key,
    _is_truthy,
    _normalize_api_token,
    _build_tool_error_payload,
    _normalize_doi,
    doi_to_essdive_id,
    essdive_id_to_doi,
    search_ess_deepdive,
    get_ess_deepdive_dataset,
    get_ess_deepdive_file,
    _summarize_essdeepdive_file_response,
    _load_projects,
    search_projects,
    _dataset_matches_local_filters,
    _normalize_search_text,
    _run_deepdive_search,
    _execute_dataset_search_request,
    LOCAL_FILTER_SCAN_LIMIT,
    _apply_local_dataset_filters,
    _default_dataset_search_is_public,
    _resolve_startup_api_token,
    _build_arg_parser,
    _resolve_runtime_config,
    PaginationStateStore,
    generate_essdive_data_citation,
    generate_crossref_data_citation,
    generate_data_citation_for_identifier,
    generate_data_citation_for_metadata,
    generate_data_citations_for_identifiers,
    generate_data_citations_for_metadata,
    generate_data_citations_for_search,
    _format_citation_output,
    _fetch_crossref_work,
    _looks_like_doi_identifier,
)
import asyncio
import inspect
import re
from pathlib import Path
import pytest
import sys
import os
import requests
import httpx
from types import SimpleNamespace
from unittest.mock import Mock, patch, AsyncMock


class TestGetApiKey:
    """Tests for the get_api_key helper function."""

    def test_get_api_key_from_parameter(self):
        """Test retrieving API key from parameter."""
        result = get_api_key("test_key_123")
        assert result == "test_key_123"

    def test_get_api_key_from_environment(self):
        """Test retrieving API key from environment variable."""
        with patch.dict(os.environ, {"ESSDIVE_API_TOKEN": "env_key_456"}):
            result = get_api_key(None)
            assert result == "env_key_456"

    def test_get_api_key_parameter_takes_precedence(self):
        """Test that parameter takes precedence over environment variable."""
        with patch.dict(os.environ, {"ESSDIVE_API_TOKEN": "env_key"}):
            result = get_api_key("param_key")
            assert result == "param_key"

    def test_get_api_key_missing_returns_none(self):
        """Missing token config should be allowed for anonymous public access."""
        with patch.dict(os.environ, {}, clear=True):
            assert get_api_key(None) is None

    def test_get_api_key_blank_parameter_returns_none(self):
        """Blank explicit tokens should not create Authorization headers."""
        with patch.dict(os.environ, {}, clear=True):
            assert get_api_key("  ") is None

    def test_get_api_key_null_environment_returns_none(self):
        """Null-like environment values should behave as unset tokens."""
        with patch.dict(os.environ, {"ESSDIVE_API_TOKEN": "null"}):
            assert get_api_key(None) is None

    def test_get_api_key_strips_environment_value(self):
        """Environment tokens should be stripped before use."""
        with patch.dict(os.environ, {"ESSDIVE_API_TOKEN": "  env_key_456\n"}):
            assert get_api_key(None) == "env_key_456"

    def test_resolve_startup_api_token_warns_and_falls_back_on_bad_token_file(
        self, caplog: pytest.LogCaptureFixture
    ):
        """Unreadable token files should warn and fall back to anonymous mode."""
        with caplog.at_level("WARNING", logger="essdive_mcp"):
            resolved = _resolve_startup_api_token(token_file="/tmp/definitely-missing")

        assert resolved is None
        assert "Could not read ESS-DIVE token file" in caplog.text
        assert "Starting without ESS-DIVE auth" in caplog.text


class TestBooleanHelpers:
    """Tests for truthy helper parsing."""

    def test_is_truthy_true_values(self):
        """Truthy values are accepted case-insensitively."""
        assert _is_truthy("1")
        assert _is_truthy("true")
        assert _is_truthy("YES")
        assert _is_truthy(" On ")

    def test_is_truthy_false_values(self):
        """Falsy/empty values are rejected."""
        assert not _is_truthy("0")
        assert not _is_truthy("false")
        assert not _is_truthy("")
        assert not _is_truthy(None)


class TestApiTokenNormalization:
    """Tests for optional ESS-DIVE token normalization."""

    def test_normalize_api_token_strips_value(self):
        """Configured tokens should be stripped before use."""
        assert _normalize_api_token("  token-123\n") == "token-123"

    @pytest.mark.parametrize("value", [None, "", "  ", "null", " NULL ", "None"])
    def test_normalize_api_token_empty_or_null_values(self, value):
        """Empty and null-like token values should mean anonymous access."""
        assert _normalize_api_token(value) is None


class TestDatasetSearchVisibilityDefaults:
    """Tests for default public/private search visibility behavior."""

    def test_anonymous_search_defaults_to_public_only(self):
        """Anonymous search should keep the existing public-only behavior."""
        assert _default_dataset_search_is_public(None) is True

    def test_authenticated_search_allows_private_matches(self):
        """Authenticated search should not force the API back to public-only."""
        assert _default_dataset_search_is_public("token-123") is None


class TestServerRuntimeConfig:
    """Tests for CLI/env transport resolution."""

    def test_stdio_is_default_transport(self):
        """Without overrides, the server should stay on stdio for local usage."""
        parser = _build_arg_parser()
        args = parser.parse_args([])

        config = _resolve_runtime_config(args)

        assert config.transport == "stdio"
        assert config.host is None
        assert config.port is None
        assert config.path is None
        assert config.json_response is False
        assert config.stateless_http is False

    def test_streamable_http_uses_defaults(self):
        """Hosted transport should resolve sensible default bind settings."""
        parser = _build_arg_parser()
        args = parser.parse_args(["--transport", "streamable-http"])

        config = _resolve_runtime_config(args)

        assert config.transport == "streamable-http"
        assert config.host == "127.0.0.1"
        assert config.port == 8000
        assert config.path == "/mcp"
        assert config.json_response is False
        assert config.stateless_http is False

    def test_runtime_config_uses_environment_overrides(self):
        """Environment variables should configure hosted transport for containers."""
        parser = _build_arg_parser()
        args = parser.parse_args([])

        with patch.dict(
            os.environ,
            {
                "ESSDIVE_MCP_TRANSPORT": "streamable-http",
                "ESSDIVE_MCP_HOST": "0.0.0.0",
                "ESSDIVE_MCP_PORT": "9000",
                "ESSDIVE_MCP_PATH": "/hosted-mcp",
                "ESSDIVE_MCP_JSON_RESPONSE": "true",
                "ESSDIVE_MCP_STATELESS_HTTP": "1",
            },
            clear=False,
        ):
            config = _resolve_runtime_config(args)

        assert config.transport == "streamable-http"
        assert config.host == "0.0.0.0"
        assert config.port == 9000
        assert config.path == "/hosted-mcp"
        assert config.json_response is True
        assert config.stateless_http is True

    def test_runtime_config_prefers_cli_over_environment(self):
        """CLI options should override container environment defaults."""
        parser = _build_arg_parser()
        args = parser.parse_args(
            [
                "--transport",
                "http",
                "--host",
                "127.0.0.2",
                "--port",
                "8123",
                "--path",
                "/custom",
            ]
        )

        with patch.dict(
            os.environ,
            {
                "ESSDIVE_MCP_TRANSPORT": "stdio",
                "ESSDIVE_MCP_HOST": "0.0.0.0",
                "ESSDIVE_MCP_PORT": "9000",
                "ESSDIVE_MCP_PATH": "/ignored",
            },
            clear=False,
        ):
            config = _resolve_runtime_config(args)

        assert config.transport == "streamable-http"
        assert config.host == "127.0.0.2"
        assert config.port == 8123
        assert config.path == "/custom"


class TestMcpContextSessionId:
    """Tests for the pagination session key derived from the MCP request context."""

    @staticmethod
    def _ctx(session=None, headers=None, meta=None, query_params=None):
        """Build a stand-in for the MCP server Context with the fields we read."""
        return SimpleNamespace(
            session=session if session is not None else object(),
            headers=headers,
            request_context=SimpleNamespace(
                meta=meta,
                request=SimpleNamespace(query_params=query_params),
            ),
        )

    def test_requires_a_context(self):
        """Pagination cannot be scoped without a request context."""
        with pytest.raises(ValueError):
            _mcp_context_session_id(None)

    def test_prefers_an_explicit_session_id(self):
        """A transport-provided session id wins over every fallback."""
        ctx = self._ctx(
            session=SimpleNamespace(session_id="abc"),
            headers={"mcp-session-id": "header-id"},
        )

        assert _mcp_context_session_id(ctx) == "abc"

    def test_falls_back_to_the_streamable_http_session_header(self):
        """MCP 2026-07-28 rebuilds the session per request, so use the header."""
        ctx = self._ctx(headers={"mcp-session-id": "header-id"})

        assert _mcp_context_session_id(ctx) == "transport:header-id"

    def test_falls_back_to_the_sse_session_query_param(self):
        """SSE identifies its session in the message URL, not in a header."""
        ctx = self._ctx(query_params={"session_id": "sse-id"})

        assert _mcp_context_session_id(ctx) == "transport:sse-id"

    def test_ignores_the_session_id_when_the_transport_skips_validation(self):
        """Under --stateless-http the id is caller-chosen, so it cannot partition state."""
        ctx = self._ctx(headers={"mcp-session-id": "someone-elses-session"})

        with patch.object(main_module, "_TRUST_TRANSPORT_SESSION_ID", False), \
                patch.object(main_module, "_SINGLE_CLIENT_SESSION_KEY", None):
            assert not _mcp_context_session_id(ctx).endswith("someone-elses-session")

    def test_falls_back_to_request_meta_client_id(self):
        """A client id in the open request metadata still scopes pagination."""
        ctx = self._ctx(meta={"client_id": "client-9"})

        assert _mcp_context_session_id(ctx) == "client:client-9"

    def test_uses_the_single_client_key_on_stdio(self):
        """One stdio process serves one client, so all its requests share a key."""
        ctx = self._ctx()

        with patch.object(main_module, "_SINGLE_CLIENT_SESSION_KEY", "stdio"):
            assert _mcp_context_session_id(ctx) == "stdio"

    def test_unidentified_callers_never_share_a_key(self):
        """Keys must not be derived from request objects: CPython recycles their ids.

        Both calls pass the same context, which is the worst case a real caller
        can produce - two requests whose session objects landed on one address.
        """
        ctx = self._ctx()

        with patch.object(main_module, "_SINGLE_CLIENT_SESSION_KEY", None):
            keys = {_mcp_context_session_id(ctx) for _ in range(50)}

        assert len(keys) == 50


class TestPaginationStateStore:
    """Tests for server-side pagination state used by next/previous page tools."""

    def test_search_followup_reuses_stored_filters_and_next_cursor(self):
        """Next-search-page should reuse the most recent search context."""
        store = PaginationStateStore()

        store.save_search(
            session_id="session-a",
            state_id="request-1",
            search_kwargs={
                "text": "soil carbon",
                "sort": "name:asc",
                "page_size": 2,
                "cursor": None,
                "row_start": 1,
            },
            local_filters={"funder": ["DOE"]},
            format_type="summary",
            result={"nextCursor": "next-cursor-123", "previousCursor": None},
        )

        state_id, search_kwargs, local_filters, format_type = store.get_search_followup(
            "session-a", "next")

        assert state_id == "request-1"
        assert search_kwargs == {
            "text": "soil carbon",
            "sort": "name:asc",
            "page_size": None,
            "cursor": "next-cursor-123",
            "row_start": None,
        }
        assert local_filters == {"funder": ["DOE"]}
        assert format_type == "summary"

    def test_search_followup_allows_format_override(self):
        """Follow-up search tools may override the stored output format."""
        store = PaginationStateStore()
        store.save_search(
            session_id="session-a",
            state_id="request-1",
            search_kwargs={"text": "soil carbon"},
            local_filters={},
            format_type="summary",
            result={"nextCursor": "next-cursor-123", "previousCursor": None},
        )

        _, _, _, format_type = store.get_search_followup(
            "session-a", "next", format_override="raw")

        assert format_type == "raw"

    def test_search_followup_requires_existing_state(self):
        """Paging without a prior search should raise a clear error."""
        store = PaginationStateStore()

        with pytest.raises(ValueError, match="No prior dataset search"):
            store.get_search_followup("session-a", "next")

    def test_search_followup_requires_requested_direction_cursor(self):
        """Paging should fail cleanly when no next/previous cursor exists."""
        store = PaginationStateStore()
        store.save_search(
            session_id="session-a",
            state_id="request-1",
            search_kwargs={"text": "soil carbon"},
            local_filters={},
            format_type="summary",
            result={"nextCursor": None, "previousCursor": None},
        )

        with pytest.raises(ValueError, match="No next page is available"):
            store.get_search_followup("session-a", "next")

    def test_search_followup_is_scoped_per_session(self):
        """Pagination state should not leak across sessions."""
        store = PaginationStateStore()
        store.save_search(
            session_id="session-a",
            state_id="request-a",
            search_kwargs={"text": "soil carbon"},
            local_filters={},
            format_type="summary",
            result={"nextCursor": "next-a", "previousCursor": None},
        )
        store.save_search(
            session_id="session-b",
            state_id="request-b",
            search_kwargs={"text": "wildfire"},
            local_filters={},
            format_type="detailed",
            result={"nextCursor": "next-b", "previousCursor": None},
        )

        _, kwargs_a, _, format_a = store.get_search_followup("session-a", "next")
        _, kwargs_b, _, format_b = store.get_search_followup("session-b", "next")

        assert kwargs_a["cursor"] == "next-a"
        assert kwargs_b["cursor"] == "next-b"
        assert format_a == "summary"
        assert format_b == "detailed"

    def test_search_followup_keeps_multiple_chains_within_session(self):
        """A newer search should become active without deleting earlier chains."""
        store = PaginationStateStore()
        store.save_search(
            session_id="session-a",
            state_id="request-1",
            search_kwargs={"text": "soil carbon"},
            local_filters={},
            format_type="summary",
            result={"nextCursor": "next-a", "previousCursor": None},
        )
        store.save_search(
            session_id="session-a",
            state_id="request-2",
            search_kwargs={"text": "wildfire"},
            local_filters={"funder": ["DOE"]},
            format_type="detailed",
            result={"nextCursor": "next-b", "previousCursor": None},
        )

        state_id, kwargs, local_filters, format_type = store.get_search_followup(
            "session-a", "next"
        )

        assert sorted(store.search_by_session["session-a"]) == ["request-1", "request-2"]
        assert state_id == "request-2"
        assert kwargs["text"] == "wildfire"
        assert kwargs["cursor"] == "next-b"
        assert local_filters == {"funder": ["DOE"]}
        assert format_type == "detailed"

    def test_search_followup_updates_existing_chain_after_followup(self):
        """Follow-up paging should update the active chain instead of allocating a new one."""
        store = PaginationStateStore()
        store.save_search(
            session_id="session-a",
            state_id="request-1",
            search_kwargs={"text": "soil carbon", "page_size": 2},
            local_filters={},
            format_type="summary",
            result={"nextCursor": "next-a", "previousCursor": None},
        )
        state_id, kwargs, local_filters, format_type = store.get_search_followup(
            "session-a", "next"
        )

        store.save_search(
            session_id="session-a",
            state_id=state_id,
            search_kwargs=kwargs,
            local_filters=local_filters,
            format_type=format_type,
            result={"nextCursor": "next-b", "previousCursor": "prev-b"},
        )

        assert list(store.search_by_session["session-a"]) == ["request-1"]
        _, kwargs_after, _, _ = store.get_search_followup("session-a", "next")
        assert kwargs_after["cursor"] == "next-b"

    def test_versions_followup_reuses_identifier_and_cursor(self):
        """Next/previous version-page tools should reuse the last versions request."""
        store = PaginationStateStore()
        store.save_versions(
            session_id="session-a",
            state_id="request-1",
            identifier="doi:10.1234/example",
            format_type="detailed",
            result={"nextCursor": "next-version-cursor", "previousCursor": None},
        )

        state_id, identifier, cursor, format_type = store.get_versions_followup(
            "session-a", "next")

        assert state_id == "request-1"
        assert identifier == "doi:10.1234/example"
        assert cursor == "next-version-cursor"
        assert format_type == "detailed"

    def test_versions_followup_requires_existing_state(self):
        """Paging versions without a prior request should raise a clear error."""
        store = PaginationStateStore()

        with pytest.raises(ValueError, match="No prior dataset-version request"):
            store.get_versions_followup("session-a", "next")

    def test_versions_followup_is_scoped_per_session(self):
        """Version pagination state should not leak across sessions."""
        store = PaginationStateStore()
        store.save_versions(
            session_id="session-a",
            state_id="request-a",
            identifier="doi:10.1234/example-a",
            format_type="summary",
            result={"nextCursor": "next-a", "previousCursor": None},
        )
        store.save_versions(
            session_id="session-b",
            state_id="request-b",
            identifier="doi:10.1234/example-b",
            format_type="raw",
            result={"nextCursor": "next-b", "previousCursor": None},
        )

        _, identifier_a, cursor_a, format_a = store.get_versions_followup(
            "session-a", "next")
        _, identifier_b, cursor_b, format_b = store.get_versions_followup(
            "session-b", "next")

        assert identifier_a == "doi:10.1234/example-a"
        assert cursor_a == "next-a"
        assert format_a == "summary"
        assert identifier_b == "doi:10.1234/example-b"
        assert cursor_b == "next-b"
        assert format_b == "raw"

    def test_versions_followup_keeps_multiple_chains_within_session(self):
        """Multiple version-history chains should coexist within one session."""
        store = PaginationStateStore()
        store.save_versions(
            session_id="session-a",
            state_id="request-1",
            identifier="doi:10.1234/example-a",
            format_type="summary",
            result={"nextCursor": "next-a", "previousCursor": None},
        )
        store.save_versions(
            session_id="session-a",
            state_id="request-2",
            identifier="doi:10.1234/example-b",
            format_type="raw",
            result={"nextCursor": "next-b", "previousCursor": None},
        )

        state_id, identifier, cursor, format_type = store.get_versions_followup(
            "session-a", "next"
        )

        assert sorted(store.versions_by_session["session-a"]) == ["request-1", "request-2"]
        assert state_id == "request-2"
        assert identifier == "doi:10.1234/example-b"
        assert cursor == "next-b"
        assert format_type == "raw"

    def test_expired_entries_are_pruned(self):
        """Idle session state should expire after the configured timeout."""
        current_time = 100.0

        def fake_time() -> float:
            return current_time

        store = PaginationStateStore(ttl_seconds=30.0, time_fn=fake_time)
        store.save_search(
            session_id="session-a",
            state_id="request-1",
            search_kwargs={"text": "soil carbon"},
            local_filters={},
            format_type="summary",
            result={"nextCursor": "next-a", "previousCursor": None},
        )
        store.save_versions(
            session_id="session-a",
            state_id="request-2",
            identifier="doi:10.1234/example-a",
            format_type="raw",
            result={"nextCursor": "next-b", "previousCursor": None},
        )

        current_time = 131.0

        assert store.prune_expired() == 2
        with pytest.raises(ValueError, match="No prior dataset search"):
            store.get_search_followup("session-a", "next")
        with pytest.raises(ValueError, match="No prior dataset-version request"):
            store.get_versions_followup("session-a", "next")

    def test_clear_session_removes_search_and_version_state(self):
        """Explicit session cleanup should drop all pagination data for that session."""
        store = PaginationStateStore()
        store.save_search(
            session_id="session-a",
            state_id="request-1",
            search_kwargs={"text": "soil carbon"},
            local_filters={},
            format_type="summary",
            result={"nextCursor": "next-a", "previousCursor": None},
        )
        store.save_versions(
            session_id="session-a",
            state_id="request-2",
            identifier="doi:10.1234/example-a",
            format_type="raw",
            result={"nextCursor": "next-b", "previousCursor": None},
        )

        store.clear_session("session-a")

        assert "session-a" not in store.search_by_session
        assert "session-a" not in store.versions_by_session
        assert store.search_handle_sessions == {}
        assert store.versions_handle_sessions == {}


class TestPaginationHandles:
    """Handles name a chain directly, for callers with no MCP session (#55)."""

    @staticmethod
    def _save_search(store, session_id, handle, cursor):
        store.save_search(
            session_id=session_id,
            state_id=handle,
            search_kwargs={"text": handle},
            local_filters={},
            format_type="summary",
            result={"nextCursor": cursor, "previousCursor": None},
        )

    def test_new_handles_are_unique_and_say_what_they_name(self):
        handles = {PaginationStateStore.new_handle("search") for _ in range(200)}
        assert len(handles) == 200
        assert all(handle.startswith("search_") for handle in handles)
        # 16 random bytes, so a handle cannot be guessed.
        assert all(len(handle) >= len("search_") + 22 for handle in handles)

    def test_a_handle_finds_its_chain_from_any_session(self):
        store = PaginationStateStore()
        self._save_search(store, "session-a", "search_a", "next-a")

        state_id, kwargs, _, _ = store.get_search_followup(
            "some-other-session", "next", handle="search_a"
        )

        assert state_id == "search_a"
        assert kwargs["cursor"] == "next-a"

    def test_a_handle_wins_over_the_sessions_most_recent_search(self):
        store = PaginationStateStore()
        self._save_search(store, "session-a", "search_old", "next-old")
        self._save_search(store, "session-a", "search_new", "next-new")

        _, kwargs, _, _ = store.get_search_followup(
            "session-a", "next", handle="search_old"
        )

        assert kwargs["text"] == "search_old"

    def test_an_unknown_handle_never_falls_back_to_another_search(self):
        store = PaginationStateStore()
        self._save_search(store, "session-a", "search_a", "next-a")

        with pytest.raises(ValueError, match="unknown or has expired"):
            store.get_search_followup("session-a", "next", handle="search_typo")

    def test_recording_a_page_moves_the_chain_without_a_session(self):
        store = PaginationStateStore()
        self._save_search(store, "session-a", "search_a", "next-a")

        store.record_search_page(
            "search_a",
            format_type="detailed",
            result={"nextCursor": "next-b", "previousCursor": "prev-b"},
        )

        assert list(store.search_by_session) == ["session-a"]
        _, kwargs, _, format_type = store.get_search_followup(
            None, "previous", handle="search_a"
        )
        assert kwargs["cursor"] == "prev-b"
        assert format_type == "detailed"

    def test_expiry_removes_the_handle(self):
        current_time = 100.0
        store = PaginationStateStore(ttl_seconds=30.0, time_fn=lambda: current_time)
        self._save_search(store, "session-a", "search_a", "next-a")
        store.save_versions(
            session_id="session-a",
            state_id="versions_a",
            identifier="doi:10.1234/example",
            format_type="summary",
            result={"nextCursor": "next-v", "previousCursor": None},
        )

        current_time = 131.0

        assert store.prune_expired() == 2
        assert store.search_handle_sessions == {}
        assert store.versions_handle_sessions == {}
        with pytest.raises(ValueError, match="unknown or has expired"):
            store.get_search_followup(None, "next", handle="search_a")

    def test_recording_a_page_for_an_expired_handle_is_harmless(self):
        store = PaginationStateStore()

        store.record_search_page(
            "search_gone", format_type="summary", result={"nextCursor": "x"}
        )

        assert store.search_by_session == {}

    def test_creation_tools_state_how_long_handles_last(self):
        minutes = int(main_module.PAGINATION_STATE_TTL_SECONDS // 60)
        tools = _all_tools()
        for name in ("search-datasets", "get-dataset-versions"):
            assert f"expire after {minutes} minutes" in tools[name].description, name


class TestToolErrorPayload:
    """Tests for standard MCP error payload generation."""

    def test_payload_includes_http_details_for_requests_error(self):
        """HTTP status and URL should be exposed for requests HTTP errors."""
        response = Mock()
        response.status_code = 404
        response.url = "https://example.org/test"
        response.text = '{"detail":"not found"}'
        exc = requests.HTTPError("404 Client Error")
        exc.response = response

        payload = _build_tool_error_payload("test-op", exc, verbose=False)

        assert payload["error"]["operation"] == "test-op"
        assert payload["error"]["type"] == "HTTPError"
        assert payload["error"]["http"]["status_code"] == 404
        assert payload["error"]["http"]["url"] == "https://example.org/test"
        assert "hint" in payload["error"]
        assert "traceback" not in payload["error"]

    def test_payload_includes_traceback_in_verbose_mode(self):
        """Traceback should be included when verbose mode is enabled."""
        try:
            raise RuntimeError("boom")
        except RuntimeError as exc:
            payload = _build_tool_error_payload(
                "verbose-op", exc, verbose=True)

        assert payload["error"]["operation"] == "verbose-op"
        assert payload["error"]["type"] == "RuntimeError"
        assert "traceback" in payload["error"]
        assert "RuntimeError: boom" in payload["error"]["traceback"]


class TestProjectReferences:
    """Tests for shared ESS-DIVE project references."""

    def test_load_projects(self):
        """Bundled project data should load a non-empty project list."""
        portals = _load_projects()

        assert isinstance(portals, list)
        assert len(portals) >= 400
        assert any(item["acronym"] == "CHESS" for item in portals)

    def test_search_projects_exact_acronym(self):
        """Exact acronym lookup should find the matching portal."""
        result = search_projects("CHESS", limit=5)

        assert result["count"] >= 1
        first = result["results"][0]
        assert first["acronym"] == "CHESS"
        assert "Colorado Headwaters Ecological Spectroscopy Study" in first["name"]
        assert "ecosis.org" in first["url"]

    def test_search_projects_alias(self):
        """Alias lookup should resolve portal entries."""
        result = search_projects("East River", limit=5)

        assert result["count"] >= 1
        assert any("East River" in item["name"] or "East River" in " ".join(
            item["aliases"]) for item in result["results"])

    def test_search_projects_normalizes_watershed_alias_variants(self):
        """Common Watershed shorthand variants should resolve to the canonical project."""
        result = search_projects("Water Shed SFA", limit=5)

        assert result["count"] >= 1
        first = result["results"][0]
        assert first["name"] == "Watershed Function SFA Dataset Collection"
        assert "Watershed SFA" in first["aliases"]

    def test_search_projects_finds_newly_added_entries(self):
        """Recently added project references should be discoverable by name or alias."""
        wade_result = search_projects("WaDE", limit=5)
        missing_water_result = search_projects("Missing Mountain Water", limit=5)

        assert wade_result["count"] >= 1
        assert wade_result["results"][0]["name"] == "Watershed Dynamics and Evolution (WaDE) SFA"
        assert missing_water_result["count"] >= 1
        assert missing_water_result["results"][0]["name"] == "Seasonal Cycles Unravel Mysteries of Missing Mountain Water"

    def test_search_projects_finds_mule_imported_entries(self):
        """Mule registry imports should be discoverable by short name."""
        result = search_projects("UT-GLOBUS", limit=5)

        assert result["count"] >= 1
        first = result["results"][0]
        assert first["name"] == "UT-Global Building heights for Urban Studies (UT-GLOBUS)"
        assert first["mule_id"] == "5312fdc3-f550-44eb-819f-47fa314b1b56"
        assert first["mule_url"].endswith("/5312fdc3-f550-44eb-819f-47fa314b1b56/?format=json")

    def test_search_projects_without_query_lists_entries(self):
        """Listing without a query should return a bounded set of entries."""
        result = search_projects(limit=3)

        assert result["query"] is None
        assert result["count"] >= 3
        assert len(result["results"]) == 3


class TestSanitizeTsvField:
    """Tests for the sanitize_tsv_field helper function."""

    def test_sanitize_newlines(self):
        """Test that newlines are replaced with spaces."""
        result = sanitize_tsv_field("line1\nline2")
        assert result == "line1 line2"

    def test_sanitize_carriage_returns(self):
        """Test that carriage returns are replaced with spaces."""
        result = sanitize_tsv_field("line1\rline2")
        assert result == "line1 line2"

    def test_sanitize_tabs(self):
        """Test that tabs are replaced with spaces."""
        result = sanitize_tsv_field("col1\tcol2")
        assert result == "col1 col2"

    def test_sanitize_multiple_whitespace(self):
        """Test that multiple whitespace is collapsed to single space."""
        result = sanitize_tsv_field("text   with   spaces")
        assert result == "text with spaces"

    def test_sanitize_strips_leading_trailing(self):
        """Test that leading and trailing whitespace is stripped."""
        result = sanitize_tsv_field("  text  ")
        assert result == "text"

    def test_sanitize_none_value(self):
        """Test that None is converted to empty string."""
        result = sanitize_tsv_field(None)
        assert result == ""

    def test_sanitize_numeric_value(self):
        """Test that numeric values are converted to string."""
        result = sanitize_tsv_field(123)
        assert result == "123"


class TestNormHeaderKey:
    """Tests for the _norm_header_key helper function."""

    def test_norm_header_lowercase(self):
        """Test that header is converted to lowercase."""
        result = _norm_header_key("FileName")
        assert result == "filename"

    def test_norm_header_removes_spaces(self):
        """Test that spaces are removed."""
        result = _norm_header_key("File Name")
        assert result == "filename"

    def test_norm_header_removes_punctuation(self):
        """Test that punctuation is removed."""
        result = _norm_header_key("File-Description")
        assert result == "filedescription"

    def test_norm_header_removes_underscores(self):
        """Test that underscores are removed."""
        result = _norm_header_key("file_name")
        assert result == "filename"

    def test_norm_header_preserves_alphanumeric(self):
        """Test that alphanumeric characters are preserved."""
        result = _norm_header_key("File123Name456")
        assert result == "file123name456"


class TestParseFlmdFile:
    """Tests for the parse_flmd_file function."""

    def test_parse_flmd_basic(self):
        """Test basic FLMD file parsing."""
        content = "filename,description\nfile1.csv,First data file\nfile2.txt,Second data file"
        result = parse_flmd_file(content)

        assert len(result) == 2
        assert result["file1.csv"] == "First data file"
        assert result["file2.txt"] == "Second data file"

    def test_parse_flmd_case_insensitive_headers(self):
        """Test that FLMD parsing handles case-insensitive headers."""
        content = "FileName,File Description\nfile1.csv,First data file"
        result = parse_flmd_file(content)

        assert result["file1.csv"] == "First data file"

    def test_parse_flmd_alternative_column_names(self):
        """Test that FLMD parsing accepts alternative column names."""
        content = "file_name,description\nfile1.csv,First data file"
        result = parse_flmd_file(content)

        assert result["file1.csv"] == "First data file"

    def test_parse_flmd_missing_columns(self):
        """Test that FLMD parsing handles missing required columns."""
        content = "name,other_column\nfile1.csv,Some value"
        result = parse_flmd_file(content)

        # Should return empty dict if required columns are missing
        assert len(result) == 0

    def test_parse_flmd_empty_content(self):
        """Test that FLMD parsing handles empty content."""
        content = ""
        result = parse_flmd_file(content)

        assert result == {}

    def test_parse_flmd_sanitizes_descriptions(self):
        """Test that descriptions are sanitized."""
        content = "filename,description\nfile1.csv,Line1\nLine2"
        result = parse_flmd_file(content)

        assert "file1.csv" in result
        # Newlines should be replaced with spaces
        assert "\n" not in result["file1.csv"]

    def test_parse_flmd_skips_empty_rows(self):
        """Test that rows with empty filename or description are skipped."""
        content = "filename,description\nfile1.csv,Description 1\n,Description 2\nfile3.csv,"
        result = parse_flmd_file(content)

        assert len(result) == 1
        assert "file1.csv" in result

    def test_parse_flmd_invalid_content_raises_value_error(self):
        """Test that malformed input raises a clear parsing error."""
        with pytest.raises(ValueError, match="Invalid FLMD CSV content"):
            parse_flmd_file(123)  # type: ignore[arg-type]


class TestESSDiveClient:
    """Tests for the ESSDiveClient class."""

    def test_client_initialization(self):
        """Test ESSDiveClient initialization."""
        client = ESSDiveClient(api_token="test_token")

        assert client.api_token == "test_token"
        assert client.headers["Authorization"] == "Bearer test_token"

    def test_client_initialization_no_token(self):
        """Test ESSDiveClient initialization without token."""
        client = ESSDiveClient(api_token=None)

        assert client.api_token is None
        assert "Authorization" not in client.headers

    @pytest.mark.parametrize("value", ["", "  ", "null", "None"])
    def test_client_initialization_empty_or_null_token_omits_auth(self, value):
        """Unset/null-like tokens should not send Authorization headers."""
        client = ESSDiveClient(api_token=value)

        assert client.api_token is None
        assert client.headers == {}

    def test_get_headers(self):
        """Test _get_headers method."""
        client = ESSDiveClient(api_token="test_token")
        headers = client._get_headers()

        assert headers["Authorization"] == "Bearer test_token"

    @pytest.mark.asyncio
    async def test_search_datasets(self):
        """Test search_datasets method."""
        client = ESSDiveClient(api_token="test_token")

        mock_response = {
            "result": [
                {
                    "id": "ds1",
                    "dataset": {
                        "name": "Dataset 1",
                        "datePublished": "2024-01-01"
                    }
                }
            ],
            "total": 1
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = await client.search_datasets(text="test")

            assert result["total"] == 1
            assert result["result"][0]["id"] == "ds1"

    @pytest.mark.asyncio
    async def test_search_datasets_includes_temporal_and_bbox_params(self):
        """Temporal coverage and bbox filters should be forwarded to the API."""
        client = ESSDiveClient(api_token="test_token")

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = {"result": [], "total": 0}
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            await client.search_datasets(
                text="snow",
                begin_date="2020",
                end_date="2021-06",
                bbox=[34.0, -119.0, 35.0, -117.0],
            )

            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params["beginDate"] == "2020"
            assert params["endDate"] == "2021-06"
            assert params["bbox"] == "34.0,-119.0,35.0,-117.0"

    @pytest.mark.asyncio
    async def test_search_datasets_includes_sort_param(self):
        """Sort directives should be forwarded to the API."""
        client = ESSDiveClient(api_token="test_token")

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = {"result": [], "total": 0}
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            await client.search_datasets(
                text="soil carbon",
                sort="dateUploaded:desc,authorLastName:asc",
            )

            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params["sort"] == "dateUploaded:desc,authorLastName:asc"

    @pytest.mark.asyncio
    async def test_search_datasets_quotes_provider_name_for_exact_match(self):
        """providerName should be quoted so the API treats it as an exact phrase."""
        client = ESSDiveClient(api_token="test_token")

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = {"result": [], "total": 0}
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            await client.search_datasets(provider_name="Watershed Function SFA")

            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params["providerName"] == '"Watershed Function SFA"'

    @pytest.mark.asyncio
    async def test_search_datasets_cursor_omits_legacy_row_start_and_default_page_size(self):
        """Cursor follow-up search requests should not force rowStart or pageSize defaults."""
        client = ESSDiveClient(api_token="test_token")

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = {"result": [], "total": 0}
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            await client.search_datasets(
                text="soil carbon",
                cursor="cursor-123",
                sort="name:asc",
            )

            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params == {"cursor": "cursor-123", "text": "(soil AND carbon)", "sort": "name:asc"}

    @pytest.mark.asyncio
    async def test_search_datasets_cursor_includes_explicit_matching_page_size(self):
        """Cursor follow-up requests may include pageSize only when explicitly supplied."""
        client = ESSDiveClient(api_token="test_token")

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = {"result": [], "total": 0}
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            await client.search_datasets(
                text="soil carbon",
                cursor="cursor-123",
                page_size=10,
            )

            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params["cursor"] == "cursor-123"
            assert params["pageSize"] == 10
            assert "rowStart" not in params

    @pytest.mark.asyncio
    async def test_search_datasets_cursor_followup_flow_uses_returned_next_cursor(self):
        """A first page's nextCursor should work unchanged for a follow-up page request."""
        client = ESSDiveClient(api_token="test_token")

        first_response = {
            "total": 3,
            "pageSize": 2,
            "nextCursor": "next-cursor-123",
            "previousCursor": None,
            "query": {"text": "soil carbon", "sort": "name:asc"},
            "result": [
                {"id": "ds1", "dataset": {"name": "Dataset 1"}},
                {"id": "ds2", "dataset": {"name": "Dataset 2"}},
            ],
        }
        second_response = {
            "total": 3,
            "pageSize": 2,
            "nextCursor": None,
            "previousCursor": "prev-cursor-123",
            "query": {"text": "soil carbon", "sort": "name:asc"},
            "result": [
                {"id": "ds3", "dataset": {"name": "Dataset 3"}},
            ],
        }

        first_response_obj = Mock()
        first_response_obj.json.return_value = first_response
        first_response_obj.raise_for_status = Mock()

        second_response_obj = Mock()
        second_response_obj.json.return_value = second_response
        second_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                side_effect=[first_response_obj, second_response_obj]
            )
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            first_page = await client.search_datasets(
                text="soil carbon",
                page_size=2,
                sort="name:asc",
            )
            second_page = await client.search_datasets(
                text="soil carbon",
                sort="name:asc",
                cursor=first_page["nextCursor"],
            )

            assert first_page["nextCursor"] == "next-cursor-123"
            assert second_page["result"][0]["id"] == "ds3"
            assert second_page["previousCursor"] == "prev-cursor-123"

            first_params = mock_client_instance.get.call_args_list[0].kwargs["params"]
            second_params = mock_client_instance.get.call_args_list[1].kwargs["params"]
            assert first_params["pageSize"] == 2
            assert first_params["text"] == "(soil AND carbon)"
            assert first_params["sort"] == "name:asc"
            assert second_params == {
                "cursor": "next-cursor-123",
                "text": "(soil AND carbon)",
                "sort": "name:asc",
            }

    @pytest.mark.asyncio
    async def test_search_datasets_accepts_string_bbox(self):
        """bbox may be provided in the API's comma-delimited string format."""
        client = ESSDiveClient(api_token="test_token")

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = {"result": [], "total": 0}
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            await client.search_datasets(
                bbox="34.0,-119.0,35.0,-117.0",
            )

            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params["bbox"] == "34.0,-119.0,35.0,-117.0"

    @pytest.mark.asyncio
    async def test_search_datasets_includes_point_search_params(self):
        """Point-based search params should be forwarded together."""
        client = ESSDiveClient(api_token="test_token")

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = {"result": [], "total": 0}
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            await client.search_datasets(
                lat=37.7749,
                lon=-122.4194,
                radius=5000,
            )

            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params["lat"] == 37.7749
            assert params["lon"] == -122.4194
            assert params["radius"] == 5000

    @pytest.mark.asyncio
    async def test_search_datasets_treats_no_matches_404_as_empty_results(self):
        """ESS-DIVE returns 404 for no-match searches; this should not raise."""
        client = ESSDiveClient(api_token="test_token")

        request = httpx.Request("GET", "https://api.ess-dive.lbl.gov/packages")
        response = httpx.Response(
            404,
            request=request,
            json={"detail": "No datasets were found."},
        )
        mock_response_obj = Mock()
        mock_response_obj.status_code = 404
        mock_response_obj.json.return_value = {
            "detail": "No datasets were found."}
        mock_response_obj.raise_for_status.side_effect = httpx.HTTPStatusError(
            "404 not found",
            request=request,
            response=response,
        )

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = await client.search_datasets(
                lat=37.7749,
                lon=-122.4194,
                radius=5000,
                is_public=True,
                page_size=3,
            )

            assert result["total"] == 0
            assert result["result"] == []
            assert result["pageSize"] == 3
            assert result["query"]["lat"] == 37.7749
            assert result["query"]["lon"] == -122.4194
            assert result["query"]["radius"] == 5000
            assert result["query"]["isPublic"] is True

    @pytest.mark.asyncio
    async def test_search_datasets_requires_complete_point_search_params(self):
        """Point-based search requires lat, lon, and radius together."""
        client = ESSDiveClient(api_token="test_token")

        with pytest.raises(
            ValueError,
            match="lat, lon, and radius must all be provided together",
        ):
            await client.search_datasets(lat=37.7749, radius=5000)

    @pytest.mark.asyncio
    async def test_search_datasets_requires_positive_radius(self):
        """Point-based search radius must be positive."""
        client = ESSDiveClient(api_token="test_token")

        with pytest.raises(
            ValueError,
            match="radius must be greater than 0 meters",
        ):
            await client.search_datasets(
                lat=37.7749,
                lon=-122.4194,
                radius=0,
            )

    @pytest.mark.asyncio
    async def test_search_datasets_rejects_bbox_and_point_search_together(self):
        """bbox and point-based search should not be combined in one request."""
        client = ESSDiveClient(api_token="test_token")

        with pytest.raises(
            ValueError,
            match="Use either bbox or lat/lon/radius",
        ):
            await client.search_datasets(
                bbox=[34.0, -119.0, 35.0, -117.0],
                lat=37.7749,
                lon=-122.4194,
                radius=5000,
            )

    def test_dataset_matches_local_filters(self):
        """Local metadata filters should match nested dataset metadata fields."""
        dataset = {
            "creator": [
                {
                    "givenName": "Jane",
                    "familyName": "Doe",
                    "affiliation": "Pennsylvania State University",
                }
            ],
            "variableMeasured": ["snow water equivalent", "soil moisture"],
            "measurementTechnique": ["Automated snow-depth sensor and field surveys"],
            "funder": [{"name": "U.S. Department of Energy"}],
            "license": "https://creativecommons.org/licenses/by/4.0/",
            "alternateName": ["doi:10.15485/example"],
            "editor": {
                "givenName": "Alex",
                "familyName": "Smith",
                "email": "alex@example.org",
            },
            "distribution": [
                {
                    "name": "snow.csv",
                    "encodingFormat": "text/csv",
                    "contentUrl": "https://example.org/snow.csv",
                }
            ],
        }

        assert _dataset_matches_local_filters(
            dataset,
            {
                "creator_affiliation": ["Pennsylvania"],
                "variable_measured": ["snow water"],
                "measurement_technique": ["sensor"],
                "funder": ["department of energy"],
                "license": ["creativecommons"],
                "alternate_name": ["10.15485"],
                "editor": ["alex@example.org"],
                "file_format": ["csv"],
                "file_name": ["snow.csv"],
                "file_url": ["example.org"],
            },
        )

        assert not _dataset_matches_local_filters(
            dataset,
            {"variable_measured": ["streamflow"]},
        )

    @pytest.mark.asyncio
    async def test_apply_local_dataset_filters_hydrates_results(self):
        """Metadata-only filters should hydrate search results with get-dataset."""
        client = ESSDiveClient(api_token="test_token")
        client.get_dataset = AsyncMock(
            return_value={
                "id": "ds1",
                "dataset": {
                    "name": "Snow dataset",
                    "variableMeasured": ["snow water equivalent"],
                    "creator": [
                        {
                            "givenName": "Jane",
                            "familyName": "Doe",
                            "affiliation": "Pennsylvania State University",
                        }
                    ],
                },
            }
        )

        results = {
            "total": 5,
            "query": {"text": "snowmelt"},
            "result": [
                {
                    "id": "ds1",
                    "dataset": {"name": "Snow dataset"},
                    "viewUrl": "https://example.org/ds1",
                }
            ],
        }

        filtered = await _apply_local_dataset_filters(
            client,
            results,
            {
                "creator_affiliation": ["Pennsylvania"],
                "variable_measured": ["snow water"],
            },
        )

        assert filtered["total"] == 1
        assert filtered["result"][0]["dataset"]["variableMeasured"] == [
            "snow water equivalent"
        ]
        assert filtered["query"]["localFilters"]["creator_affiliation"] == [
            "Pennsylvania"
        ]
        assert filtered["filtering"]["native_total"] == 5
        client.get_dataset.assert_awaited_once_with("ds1")

    @pytest.mark.asyncio
    async def test_get_dataset(self):
        """Test get_dataset method."""
        client = ESSDiveClient(api_token="test_token")

        mock_response = {
            "id": "ds1",
            "dataset": {
                "name": "Dataset 1",
                "description": "A test dataset"
            }
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = await client.get_dataset("ds1")

            assert result["id"] == "ds1"
            assert result["dataset"]["name"] == "Dataset 1"

    @pytest.mark.asyncio
    async def test_get_dataset_versions(self):
        """Test get_dataset_versions method."""
        client = ESSDiveClient(api_token="test_token")

        mock_response = {
            "total": 2,
            "pageSize": 2,
            "nextCursor": "next-cursor",
            "previousCursor": None,
            "result": [
                {
                    "id": "ds-v2",
                    "viewUrl": "https://example.org/ds-v2",
                    "dateUploaded": "2026-01-01T00:00:00Z",
                    "dataset": {
                        "name": "Dataset 1 v2",
                        "@id": "doi:10.1234/example",
                        "datePublished": "2026",
                    },
                }
            ],
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = await client.get_dataset_versions("doi:10.1234/example", page_size=2)

            assert result["total"] == 2
            assert result["result"][0]["id"] == "ds-v2"
            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params["pageSize"] == 2

    @pytest.mark.asyncio
    async def test_get_dataset_versions_omits_page_size_when_unset(self):
        """Cursor follow-up requests should not force a default page size."""
        client = ESSDiveClient(api_token="test_token")

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = {"total": 0, "result": []}
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            await client.get_dataset_versions("doi:10.1234/example", cursor="cursor-123")

            params = mock_client_instance.get.call_args.kwargs["params"]
            assert params == {"cursor": "cursor-123"}

    @pytest.mark.asyncio
    async def test_get_dataset_versions_cursor_followup_flow_uses_returned_next_cursor(self):
        """A versions response nextCursor should work unchanged for a follow-up page request."""
        client = ESSDiveClient(api_token="test_token")

        first_response = {
            "total": 3,
            "pageSize": 2,
            "nextCursor": "next-version-cursor",
            "previousCursor": None,
            "result": [
                {"id": "ds-v3", "dataset": {"@id": "doi:10.1234/example"}},
                {"id": "ds-v2", "dataset": {"@id": "doi:10.1234/example"}},
            ],
        }
        second_response = {
            "total": 3,
            "pageSize": 2,
            "nextCursor": None,
            "previousCursor": "prev-version-cursor",
            "result": [
                {"id": "ds-v1", "dataset": {"@id": "doi:10.1234/example"}},
            ],
        }

        first_response_obj = Mock()
        first_response_obj.json.return_value = first_response
        first_response_obj.raise_for_status = Mock()

        second_response_obj = Mock()
        second_response_obj.json.return_value = second_response
        second_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                side_effect=[first_response_obj, second_response_obj]
            )
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            first_page = await client.get_dataset_versions(
                "doi:10.1234/example",
                page_size=2,
            )
            second_page = await client.get_dataset_versions(
                "doi:10.1234/example",
                cursor=first_page["nextCursor"],
            )

            assert first_page["nextCursor"] == "next-version-cursor"
            assert second_page["result"][0]["id"] == "ds-v1"
            assert second_page["previousCursor"] == "prev-version-cursor"

            first_params = mock_client_instance.get.call_args_list[0].kwargs["params"]
            second_params = mock_client_instance.get.call_args_list[1].kwargs["params"]
            assert first_params == {"pageSize": 2}
            assert second_params == {"cursor": "next-version-cursor"}

    @pytest.mark.asyncio
    async def test_get_dataset_status(self):
        """Test get_dataset_status method."""
        client = ESSDiveClient(api_token="test_token")

        mock_response = {
            "status": "published",
            "doi": "10.1234/test"
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = await client.get_dataset_status("ds1")

            assert result["status"] == "published"

    @pytest.mark.asyncio
    async def test_get_dataset_permissions(self):
        """Test get_dataset_permissions method."""
        client = ESSDiveClient(api_token="test_token")

        mock_response = {
            "permissions": [
                {"user": "user1", "access": "read"}
            ]
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = await client.get_dataset_permissions("ds1")

            assert "permissions" in result


class TestFormatResults:
    """Tests for the format_results method."""

    def test_format_results_raw(self):
        """Test raw format returns unchanged results."""
        client = ESSDiveClient()

        results = {
            "result": [{"id": "ds1"}],
            "total": 1
        }

        formatted = client.format_results(results, "raw")
        assert formatted == results

    def test_format_results_summary(self):
        """Test summary format."""
        client = ESSDiveClient()

        results = {
            "result": [
                {
                    "id": "ds1",
                    "isPublic": True,
                    "url": "https://api.example.com/packages/ds1",
                    "previous": "https://api.example.com/packages/ds0",
                    "next": "https://api.example.com/packages/ds2",
                    "dataset": {"name": "Dataset 1", "datePublished": "2024-01-01"},
                    "viewUrl": "https://example.com/ds1"
                }
            ],
            "total": 1,
            "user": "anonymous",
        }

        formatted = client.format_results(results, "summary")

        assert isinstance(formatted, str)
        assert "Dataset 1" in formatted
        assert "ds1" in formatted
        assert "isPublic: True" not in formatted
        assert "Results include public data only." in formatted
        assert (
            "Links: [View dataset](https://example.com/ds1) | "
            "[API record](https://api.example.com/packages/ds1) | "
            "[Previous version](https://api.example.com/packages/ds0) | "
            "[Next version](https://api.example.com/packages/ds2)"
        ) in formatted

    def test_format_results_summary_with_local_filtering(self):
        """Summary format should mention local metadata filtering when used."""
        client = ESSDiveClient()

        results = {
            "result": [
                {
                    "id": "ds1",
                    "dataset": {"name": "Dataset 1", "datePublished": "2024-01-01"},
                    "viewUrl": "https://example.com/ds1",
                }
            ],
            "total": 1,
            "filtering": {
                "native_total": 12,
                "scanned_results": 5,
                "matched_results": 1,
            },
        }

        formatted = client.format_results(results, "summary")

        assert "after local metadata filtering" in formatted
        assert "from 12 native matches" in formatted

    def test_format_results_summary_includes_effective_sort(self):
        """Summary format should surface the effective API sort order."""
        client = ESSDiveClient()

        results = {
            "result": [
                {
                    "id": "ds1",
                    "dataset": {"name": "Dataset 1", "datePublished": "2024-01-01"},
                    "viewUrl": "https://example.com/ds1",
                }
            ],
            "total": 1,
            "query": {"sort": "name:asc"},
        }

        formatted = client.format_results(results, "summary")

        assert "Sort: name:asc" in formatted

    def test_format_results_summary_omits_cursor_pagination(self):
        """Summary format should not expose raw cursor values."""
        client = ESSDiveClient()

        results = {
            "result": [
                {
                    "id": "ds1",
                    "dataset": {"name": "Dataset 1", "datePublished": "2024-01-01"},
                    "viewUrl": "https://example.com/ds1",
                }
            ],
            "total": 10,
            "nextCursor": "next-cursor",
            "previousCursor": None,
        }

        formatted = client.format_results(results, "summary")

        assert "Pagination:" not in formatted
        assert "next-cursor" not in formatted
        assert "More paged results are available" in formatted
        assert "`next-search-page`" in formatted
        assert "`previous-search-page`" not in formatted

    def test_format_results_detailed_with_extra_metadata(self):
        """Detailed format should surface richer dataset metadata when present."""
        client = ESSDiveClient()

        results = {
            "result": [
                {
                    "id": "ds1",
                    "isPublic": True,
                    "url": "https://api.example.com/packages/ds1",
                    "previous": "https://api.example.com/packages/ds0",
                    "next": "https://api.example.com/packages/ds2",
                    "dateUploaded": "2024-01-02T00:00:00Z",
                    "dateModified": "2024-01-03T00:00:00Z",
                    "citation": "Example dataset citation",
                    "dataset": {
                        "name": "Dataset 1",
                        "datePublished": "2024-01-01",
                        "alternateName": ["doi:10.15485/example"],
                        "temporalCoverage": {
                            "startDate": "2020-01-01",
                            "endDate": "2020-12-31",
                        },
                        "spatialCoverage": [
                            {
                                "description": "Pennsylvania",
                                "geo": {"latitude": 41.0, "longitude": -77.5},
                            }
                        ],
                        "variableMeasured": ["snow water equivalent"],
                        "measurementTechnique": ["Automated snow-depth sensor"],
                        "funder": [{"name": "DOE"}],
                        "license": "https://creativecommons.org/licenses/by/4.0/",
                        "provider": {
                            "name": "Example Program",
                            "member": {
                                "givenName": "Ada",
                                "familyName": "Lovelace",
                                "jobTitle": "principalInvestigator",
                                "affiliation": "Example Lab",
                            },
                        },
                        "award": ["DOE Award #12345"],
                    },
                    "viewUrl": "https://example.com/ds1",
                }
            ],
            "total": 1,
            "user": "anonymous",
        }

        formatted = client.format_results(results, "detailed")

        assert "Alternate Names" in formatted
        assert "isPublic: True" not in formatted
        assert "Results include public data only." in formatted
        assert "dateUploaded: 2024-01-02T00:00:00Z" in formatted
        assert "dateModified: 2024-01-03T00:00:00Z" in formatted
        assert (
            "Links: [View dataset](https://example.com/ds1) | "
            "[API record](https://api.example.com/packages/ds1) | "
            "[Previous version](https://api.example.com/packages/ds0) | "
            "[Next version](https://api.example.com/packages/ds2)"
        ) in formatted
        assert "Temporal Coverage: 2020-01-01 to 2020-12-31" in formatted
        assert "Spatial Coverage: Pennsylvania (41.0, -77.5)" in formatted
        assert "Variables Measured: snow water equivalent" in formatted
        assert "Measurement Techniques: Automated snow-depth sensor" in formatted
        assert "Funders: DOE" in formatted
        assert "License: https://creativecommons.org/licenses/by/4.0/" in formatted
        assert "Provider: Example Program (Ada Lovelace, principalInvestigator, Example Lab)" in formatted
        assert "Award: DOE Award #12345" in formatted
        assert "citation: Example dataset citation" in formatted

    def test_format_results_summary_includes_provider_name(self):
        """Summary format should surface the canonical providerName from results."""
        client = ESSDiveClient()

        results = {
            "result": [
                {
                    "id": "ds1",
                    "dataset": {
                        "name": "Dataset 1",
                        "datePublished": "2024-01-01",
                        "providerName": "Watershed Function SFA",
                    },
                }
            ],
            "total": 1,
        }

        formatted = client.format_results(results, "summary")

        assert "Provider: Watershed Function SFA" in formatted

    def test_format_results_detailed_prefers_provider_name(self):
        """Detailed format should use the canonical providerName when present."""
        client = ESSDiveClient()

        results = {
            "result": [
                {
                    "id": "ds1",
                    "dataset": {
                        "name": "Dataset 1",
                        "datePublished": "2024-01-01",
                        "providerName": "River Corridor and Watershed Biogeochemistry SFA",
                        # A full provider object should be ignored in favor of
                        # the canonical providerName when both are present.
                        "provider": {"name": "Some Other Program"},
                    },
                }
            ],
            "total": 1,
        }

        formatted = client.format_results(results, "detailed")

        assert (
            "Provider: River Corridor and Watershed Biogeochemistry SFA"
            in formatted
        )
        assert "Some Other Program" not in formatted

    def test_format_results_pagination_note_mentions_previous_page(self):
        """Formatted search results should point agents to previous-page tool."""
        client = ESSDiveClient()

        results = {
            "result": [
                {
                    "id": "ds1",
                    "dataset": {"name": "Dataset 1", "datePublished": "2024-01-01"},
                }
            ],
            "total": 10,
            "nextCursor": None,
            "previousCursor": "previous-cursor",
        }

        formatted = client.format_results(results, "summary")

        assert "previous-cursor" not in formatted
        assert "`previous-search-page`" in formatted
        assert "`next-search-page`" not in formatted

    def test_format_results_no_results(self):
        """Test formatting when no results are found."""
        client = ESSDiveClient()

        results = {}

        formatted = client.format_results(results, "summary")

        assert "No results found" in formatted

    def test_format_dataset_raw(self):
        """Raw dataset format should return unchanged results."""
        client = ESSDiveClient()
        results = {"id": "ds1", "dataset": {"name": "Dataset 1"}, "isPublic": True}

        formatted = client.format_dataset(results, "raw")

        assert formatted == results

    def test_format_dataset_detailed_includes_top_level_package_fields(self):
        """Detailed dataset format should expose top-level package metadata."""
        client = ESSDiveClient()

        results = {
            "id": "ds1",
            "viewUrl": "https://example.com/ds1",
            "url": "https://api.example.com/packages/ds1",
            "previous": "https://api.example.com/packages/ds0",
            "next": "https://api.example.com/packages/ds2",
            "dateUploaded": "2024-01-02T00:00:00Z",
            "dateModified": "2024-01-03T00:00:00Z",
            "isPublic": True,
            "citation": "Example dataset citation",
            "dataset": {
                "name": "Dataset 1",
                "@id": "doi:10.15485/example",
                "datePublished": "2024-01-01",
                "description": "A test dataset",
                "provider": {
                    "name": "Example Program",
                    "member": {
                        "givenName": "Ada",
                        "familyName": "Lovelace",
                        "jobTitle": "principalInvestigator",
                        "affiliation": "Example Lab",
                    },
                },
                "award": ["DOE Award #12345"],
                "distribution": [
                    {
                        "name": "data.csv",
                        "contentSize": 12,
                        "encodingFormat": "text/csv",
                        "contentUrl": "https://example.com/data.csv",
                        "identifier": "file-1",
                    }
                ],
            },
        }

        formatted = client.format_dataset(results, "detailed")

        assert "**id**: ds1" in formatted
        assert "**doi**: doi:10.15485/example" in formatted
        assert (
            "**links**: [View dataset](https://example.com/ds1) | "
            "[API record](https://api.example.com/packages/ds1) | "
            "[Previous version](https://api.example.com/packages/ds0) | "
            "[Next version](https://api.example.com/packages/ds2)"
        ) in formatted
        assert "**dateUploaded**: 2024-01-02T00:00:00Z" in formatted
        assert "**dateModified**: 2024-01-03T00:00:00Z" in formatted
        assert "**isPublic**: True" in formatted
        assert "**citation**: Example dataset citation" in formatted
        assert "## Provider" in formatted
        assert "Example Program (Ada Lovelace, principalInvestigator, Example Lab)" in formatted
        assert "## Award" in formatted
        assert "DOE Award #12345" in formatted
        assert "## Data Files" in formatted
        assert "data.csv" in formatted

    def test_format_dataset_versions_raw(self):
        """Raw version format should return unchanged results."""
        client = ESSDiveClient()
        results = {"result": [{"id": "ds-v2"}], "total": 1}

        formatted = client.format_dataset_versions(results, "raw")

        assert formatted == results

    def test_format_dataset_versions_summary(self):
        """Summary version format should include pagination cursors and version IDs."""
        client = ESSDiveClient()

        results = {
            "total": 2,
            "pageSize": 2,
            "nextCursor": "next-cursor",
            "previousCursor": None,
            "user": "anonymous",
            "result": [
                {
                    "id": "ds-v2",
                    "isPublic": True,
                    "viewUrl": "https://example.com/ds-v2",
                    "url": "https://api.example.com/packages/ds-v2",
                    "previous": "https://api.example.com/packages/ds-v1",
                    "next": "https://api.example.com/packages/ds-v3",
                    "dateUploaded": "2026-01-01T00:00:00Z",
                    "dataset": {
                        "name": "Dataset 1 v2",
                        "@id": "doi:10.1234/example",
                        "datePublished": "2026",
                    },
                }
            ],
        }

        formatted = client.format_dataset_versions(results, "summary")

        assert isinstance(formatted, str)
        assert "Found 2 visible dataset versions" in formatted
        assert "Results include public data only." in formatted
        assert "Pagination:" not in formatted
        assert "next-cursor" not in formatted
        assert "More paged results are available" in formatted
        assert "`next-dataset-versions-page`" in formatted
        assert "`previous-dataset-versions-page`" not in formatted
        assert "ds-v2" in formatted
        assert "isPublic: True" not in formatted
        assert "dateUploaded: 2026-01-01T00:00:00Z" in formatted
        assert (
            "Links: [View dataset](https://example.com/ds-v2) | "
            "[API record](https://api.example.com/packages/ds-v2) | "
            "[Previous version](https://api.example.com/packages/ds-v1) | "
            "[Next version](https://api.example.com/packages/ds-v3)"
        ) in formatted

    def test_format_dataset_versions_detailed(self):
        """Detailed version format should surface citation and neighbor links."""
        client = ESSDiveClient()

        results = {
            "total": 1,
            "pageSize": 1,
            "nextCursor": None,
            "previousCursor": None,
            "user": "anonymous",
            "result": [
                {
                    "id": "ds-v2",
                    "viewUrl": "https://example.com/ds-v2",
                    "url": "https://api.example.com/packages/ds-v2",
                    "next": "https://api.example.com/packages/ds-v3",
                    "previous": "https://api.example.com/packages/ds-v1",
                    "dateUploaded": "2026-01-01T00:00:00Z",
                    "dateModified": "2026-01-02T00:00:00Z",
                    "isPublic": True,
                    "citation": "Example Citation",
                    "dataset": {
                        "name": "Dataset 1 v2",
                        "@id": "doi:10.1234/example",
                        "datePublished": "2026",
                        "description": "Example description",
                    },
                }
            ],
        }

        formatted = client.format_dataset_versions(results, "detailed")

        assert "Results include public data only." in formatted
        assert "citation: Example Citation" in formatted
        assert "isPublic: True" not in formatted
        assert "dateUploaded: 2026-01-01T00:00:00Z" in formatted
        assert "dateModified: 2026-01-02T00:00:00Z" in formatted
        assert (
            "Links: [View dataset](https://example.com/ds-v2) | "
            "[API record](https://api.example.com/packages/ds-v2) | "
            "[Previous version](https://api.example.com/packages/ds-v1) | "
            "[Next version](https://api.example.com/packages/ds-v3)"
        ) in formatted
        assert "Newer Version URL" in formatted
        assert "Older Version URL" in formatted


class TestDataCitation:
    """Tests for ESS-DIVE data citation formatting."""

    def test_generate_essdive_data_citation_from_package_metadata(self):
        """Structured metadata should produce the expected ESS-DIVE data citation."""
        metadata = {
            "id": "ess-dive-c867baa5f602eed-20260506T011608834",
            "dataset": {
                "@id": "doi:10.15485/3014404",
                "name": "CHESS 2025: Field-collected vegetation attributes and site photos",
                "datePublished": "2026-03-10",
                "creator": [
                    {"givenName": "Ian", "familyName": "Breckheimer"},
                    {"givenName": "Erin", "familyName": "Carroll"},
                    {"givenName": "K. Dana", "familyName": "Chadwick"},
                    {"givenName": "Dylan", "familyName": "O'Ryan"},
                    {"givenName": "H. Marshall", "familyName": "Worsham"},
                ],
                "provider": {"name": "Watershed Function SFA"},
            },
        }

        citation = generate_essdive_data_citation(
            metadata, access_date="2026-05-06")

        assert citation == (
            "Breckheimer I ; Carroll E ; Chadwick K D ; O'Ryan D ; "
            "Worsham H M (2026): CHESS 2025: Field-collected vegetation "
            "attributes and site photos. Watershed Function SFA, ESS-DIVE "
            "repository. Dataset. doi:10.15485/3014404 accessed via "
            "ESS-DIVE API over ESS-DIVE MCP on 2026-05-06"
        )

    def test_generate_essdive_data_citation_uses_provider_name_string(self):
        """Search-result datasets expose providerName instead of a provider object."""
        metadata = {
            "id": "ess-dive-c867baa5f602eed-20260506T011608834",
            "dataset": {
                "@id": "doi:10.15485/3014404",
                "name": "CHESS 2025: Field-collected vegetation attributes and site photos",
                "datePublished": "2026-03-10",
                "creator": [
                    {"givenName": "Ian", "familyName": "Breckheimer"},
                ],
                "providerName": "Watershed Function SFA",
            },
        }

        citation = generate_essdive_data_citation(
            metadata, access_date="2026-05-06")

        assert citation == (
            "Breckheimer I (2026): CHESS 2025: Field-collected vegetation "
            "attributes and site photos. Watershed Function SFA, ESS-DIVE "
            "repository. Dataset. doi:10.15485/3014404 accessed via "
            "ESS-DIVE API over ESS-DIVE MCP on 2026-05-06"
        )

    def test_generate_essdive_data_citation_accepts_dataset_only_metadata(self):
        """Callers may pass the nested dataset object directly."""
        citation = generate_essdive_data_citation(
            {
                "@id": "https://doi.org/10.15485/example",
                "name": "Example dataset",
                "datePublished": "2025",
                "creator": {"givenName": "Ada", "familyName": "Lovelace"},
            },
            access_date="2026-05-06",
            access_method="unit test",
        )

        assert citation == (
            "Lovelace A (2025): Example dataset. ESS-DIVE repository. "
            "Dataset. doi:10.15485/example accessed via unit test on 2026-05-06"
        )

    def test_generate_essdive_data_citation_falls_back_to_existing_citation(self):
        """Existing ESS-DIVE citations should be augmented with repository/access text."""
        citation = generate_essdive_data_citation(
            {
                "citation": (
                    "Breckheimer I; Carroll E (2026): Example dataset. "
                    "Watershed Function SFA. Dataset. doi:10.15485/3014404"
                )
            },
            access_date="2026-05-06",
        )

        assert citation == (
            "Breckheimer I; Carroll E (2026): Example dataset. "
            "Watershed Function SFA, ESS-DIVE repository. Dataset. "
            "doi:10.15485/3014404 accessed via ESS-DIVE API over ESS-DIVE MCP "
            "on 2026-05-06"
        )

    def test_generate_essdive_data_citation_prefers_existing_citation(self):
        """API-provided citation strings should be reused when available."""
        citation = generate_essdive_data_citation(
            {
                "citation": (
                    "Curated A (2026): API formatted title. Example Project. "
                    "Dataset. doi:10.15485/preferred"
                ),
                "dataset": {
                    "@id": "doi:10.15485/reconstructed",
                    "name": "Structured title",
                    "datePublished": "2026",
                    "creator": {"givenName": "Ada", "familyName": "Lovelace"},
                },
            },
            access_date="2026-05-06",
        )

        assert citation == (
            "Curated A (2026): API formatted title. Example Project, ESS-DIVE "
            "repository. Dataset. doi:10.15485/preferred accessed via "
            "ESS-DIVE API over ESS-DIVE MCP on 2026-05-06"
        )

    def test_generate_essdive_data_citation_rejects_bad_access_date(self):
        """Access dates should use ISO date format for consistent exports."""
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            generate_essdive_data_citation(
                {
                    "@id": "doi:10.15485/example",
                    "name": "Example dataset",
                    "creator": {"givenName": "Ada", "familyName": "Lovelace"},
                },
                access_date="05/06/2026",
            )

    @pytest.mark.parametrize(
        ("identifier", "expected"),
        [
            ("doi:10.1038/nature12373", True),
            ("DOI:10.1038/nature12373", True),
            ("10.1038/nature12373", True),
            ("https://doi.org/10.1038/nature12373", True),
            ("ess-dive-abc123", False),
            ("doi:not-a-real-doi", False),
        ],
    )
    def test_looks_like_doi_identifier(self, identifier, expected):
        """DOI fallback should only run for recognizable DOI-shaped values."""
        assert _looks_like_doi_identifier(identifier) is expected

    def test_generate_crossref_data_citation(self):
        """Crossref metadata should format into a citation-like reference."""
        citation = generate_crossref_data_citation(
            {
                "DOI": "10.1038/nature12373",
                "type": "journal-article",
                "title": ["Nanometre-scale thermometry in a living cell"],
                "container-title": ["Nature"],
                "issued": {"date-parts": [[2013, 8]]},
                "author": [
                    {"given": "G.", "family": "Kucsko"},
                    {"given": "P. C.", "family": "Maurer"},
                ],
            },
            access_date="2026-05-06",
        )

        assert citation == (
            "Kucsko G ; Maurer P C (2013): Nanometre-scale thermometry "
            "in a living cell. Nature. Journal article. doi:10.1038/nature12373 "
            "accessed via Crossref API over ESS-DIVE MCP on 2026-05-06"
        )

    def test_format_citation_output_surfaces_warnings(self):
        """Warnings should be visible before citation text for agents."""
        output = _format_citation_output(
            "Example citation",
            ["doi:10.1038/example is not an ESS-DIVE DOI."],
        )

        assert output == (
            "WARNING: doi:10.1038/example is not an ESS-DIVE DOI.\n\n"
            "Example citation"
        )

    def test_fetch_crossref_work_success(self):
        """Crossref fetch should return the work metadata message."""
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"message": {"DOI": "10.1038/example"}}

        with patch("essdive_mcp.main.requests.get", return_value=response) as get:
            result = _fetch_crossref_work("doi:10.1038/example")

        assert result == {"DOI": "10.1038/example"}
        assert get.call_args.args[0].endswith("/10.1038%2Fexample")

    def test_fetch_crossref_work_http_error(self):
        """Crossref HTTP misses should raise a clear error."""
        response = Mock()
        response.status_code = 404

        with patch("essdive_mcp.main.requests.get", return_value=response):
            with pytest.raises(ValueError, match="HTTP 404"):
                _fetch_crossref_work("doi:10.1038/missing")

    def test_fetch_crossref_work_invalid_json(self):
        """Invalid Crossref JSON should raise a clear error."""
        response = Mock()
        response.status_code = 200
        response.json.side_effect = ValueError("bad json")

        with patch("essdive_mcp.main.requests.get", return_value=response):
            with pytest.raises(ValueError, match="invalid JSON"):
                _fetch_crossref_work("doi:10.1038/example")

    def test_fetch_crossref_work_request_error(self):
        """Crossref request failures should raise a clear error."""
        with patch(
            "essdive_mcp.main.requests.get",
            side_effect=requests.RequestException("network"),
        ):
            with pytest.raises(ValueError, match="request failed"):
                _fetch_crossref_work("doi:10.1038/example")

    @pytest.mark.asyncio
    async def test_generate_data_citation_for_non_essdive_doi_warns(self):
        """Non-ESS-DIVE DOIs should use Crossref and warn the caller."""
        client = Mock()
        client.get_dataset = AsyncMock()
        crossref_message = {
            "DOI": "10.1038/nature12373",
            "type": "journal-article",
            "title": ["Nanometre-scale thermometry in a living cell"],
            "container-title": ["Nature"],
            "issued": {"date-parts": [[2013]]},
            "author": [{"given": "G.", "family": "Kucsko"}],
        }

        with patch(
            "essdive_mcp.main._fetch_crossref_work",
            return_value=crossref_message,
        ) as fetch_crossref:
            citation, warnings = await generate_data_citation_for_identifier(
                client,
                "doi:10.1038/nature12373",
                access_date="2026-05-06",
            )

        client.get_dataset.assert_not_called()
        fetch_crossref.assert_called_once_with("doi:10.1038/nature12373")
        assert warnings == [
            "doi:10.1038/nature12373 is not an ESS-DIVE DOI; citation was "
            "generated from Crossref metadata and may not describe an "
            "ESS-DIVE dataset."
        ]
        assert citation.endswith(
            "doi:10.1038/nature12373 accessed via Crossref API over "
            "ESS-DIVE MCP on 2026-05-06"
        )

    @pytest.mark.asyncio
    async def test_generate_data_citation_for_metadata_keeps_essdive_source(self):
        """ESS-DIVE metadata should keep ESS-DIVE repository citation formatting."""
        citation, warnings = await generate_data_citation_for_metadata(
            {
                "dataset": {
                    "@id": "doi:10.15485/example",
                    "name": "Example dataset",
                    "datePublished": "2025",
                    "creator": {"givenName": "Ada", "familyName": "Lovelace"},
                }
            },
            access_date="2026-05-06",
        )

        assert warnings == []
        assert citation == (
            "Lovelace A (2025): Example dataset. ESS-DIVE repository. "
            "Dataset. doi:10.15485/example accessed via ESS-DIVE API over "
            "ESS-DIVE MCP on 2026-05-06"
        )

    @pytest.mark.asyncio
    async def test_generate_data_citations_for_search_results_uses_existing_citations(self):
        """Search/list results with citations should not trigger package lookups."""
        client = Mock()
        client.get_dataset = AsyncMock()

        citations, warnings = await generate_data_citations_for_metadata(
            client,
            {
                "total": 2,
                "result": [
                    {
                        "id": "ess-dive-one",
                        "citation": (
                            "Lovelace A (2025): First dataset. Example Project. "
                            "Dataset. doi:10.15485/one"
                        ),
                    },
                    {
                        "id": "ess-dive-two",
                        "citation": (
                            "Hopper G (2026): Second dataset. Example Project. "
                            "Dataset. doi:10.15485/two"
                        ),
                    },
                ],
            },
            access_date="2026-05-06",
        )

        client.get_dataset.assert_not_called()
        assert warnings == []
        assert citations == [
            (
                "Lovelace A (2025): First dataset. Example Project, ESS-DIVE "
                "repository. Dataset. doi:10.15485/one accessed via ESS-DIVE "
                "API over ESS-DIVE MCP on 2026-05-06"
            ),
            (
                "Hopper G (2026): Second dataset. Example Project, ESS-DIVE "
                "repository. Dataset. doi:10.15485/two accessed via ESS-DIVE "
                "API over ESS-DIVE MCP on 2026-05-06"
            ),
        ]

    @pytest.mark.asyncio
    async def test_generate_data_citations_for_search_results_fetches_missing_citation(self):
        """Search/list items without citations should be hydrated by package ID."""
        client = Mock()
        client.get_dataset = AsyncMock(
            return_value={
                "id": "ess-dive-missing",
                "citation": (
                    "Johnson K (2025): Hydrated dataset. Example Project. "
                    "Dataset. doi:10.15485/hydrated"
                ),
            }
        )

        citations, warnings = await generate_data_citations_for_metadata(
            client,
            {"result": [{"id": "ess-dive-missing", "dataset": {"name": "Preview"}}]},
            access_date="2026-05-06",
        )

        client.get_dataset.assert_awaited_once_with("ess-dive-missing")
        assert warnings == []
        assert citations == [
            (
                "Johnson K (2025): Hydrated dataset. Example Project, ESS-DIVE "
                "repository. Dataset. doi:10.15485/hydrated accessed via "
                "ESS-DIVE API over ESS-DIVE MCP on 2026-05-06"
            )
        ]

    @pytest.mark.asyncio
    async def test_generate_data_citations_for_identifiers_reuses_supplied_metadata(self):
        """Batch identifier citations should reuse matching search-result citations."""
        client = Mock()
        client.get_dataset = AsyncMock(
            return_value={
                "id": "ess-dive-missing",
                "citation": (
                    "Hopper G (2026): Missing citation dataset. Example Project. "
                    "Dataset. doi:10.15485/missing"
                ),
            }
        )

        citations, warnings = await generate_data_citations_for_identifiers(
            client,
            ["ess-dive-present", "ess-dive-missing"],
            dataset_metadata={
                "result": [
                    {
                        "id": "ess-dive-present",
                        "citation": (
                            "Lovelace A (2025): Present dataset. Example Project. "
                            "Dataset. doi:10.15485/present"
                        ),
                    },
                    {"id": "ess-dive-missing", "dataset": {"name": "Preview"}},
                ]
            },
            access_date="2026-05-06",
        )

        client.get_dataset.assert_awaited_once_with("ess-dive-missing")
        assert warnings == []
        assert citations == [
            (
                "Lovelace A (2025): Present dataset. Example Project, ESS-DIVE "
                "repository. Dataset. doi:10.15485/present accessed via "
                "ESS-DIVE API over ESS-DIVE MCP on 2026-05-06"
            ),
            (
                "Hopper G (2026): Missing citation dataset. Example Project, "
                "ESS-DIVE repository. Dataset. doi:10.15485/missing accessed "
                "via ESS-DIVE API over ESS-DIVE MCP on 2026-05-06"
            ),
        ]

    @pytest.mark.asyncio
    async def test_generate_data_citations_for_search_uses_package_list_response(self):
        """Search citation batches should reuse citations returned by listDatasets."""
        client = Mock()
        client.search_datasets = AsyncMock(
            return_value={
                "total": 1,
                "result": [
                    {
                        "id": "ess-dive-search",
                        "citation": (
                            "Lovelace A (2025): Search dataset. Example Project. "
                            "Dataset. doi:10.15485/search"
                        ),
                    }
                ],
            }
        )
        client.get_dataset = AsyncMock()

        citations, warnings = await generate_data_citations_for_search(
            client,
            search_kwargs={
                "text": "BIONTE",
                "page_size": 10,
                "is_public": True,
            },
            access_date="2026-05-06",
        )

        client.search_datasets.assert_awaited_once_with(
            text="BIONTE",
            page_size=10,
            is_public=True,
        )
        client.get_dataset.assert_not_called()
        assert warnings == []
        assert citations == [
            (
                "Lovelace A (2025): Search dataset. Example Project, ESS-DIVE "
                "repository. Dataset. doi:10.15485/search accessed via "
                "ESS-DIVE API over ESS-DIVE MCP on 2026-05-06"
            )
        ]

    @pytest.mark.asyncio
    async def test_generate_data_citation_for_metadata_warns_for_non_essdive_doi(self):
        """Provided non-ESS-DIVE metadata should not be labeled as ESS-DIVE."""
        crossref_message = {
            "DOI": "10.1038/nature12373",
            "type": "journal-article",
            "title": ["Nanometre-scale thermometry in a living cell"],
            "container-title": ["Nature"],
            "issued": {"date-parts": [[2013]]},
            "author": [{"given": "G.", "family": "Kucsko"}],
        }

        with patch(
            "essdive_mcp.main._fetch_crossref_work",
            return_value=crossref_message,
        ) as fetch_crossref:
            citation, warnings = await generate_data_citation_for_metadata(
                {
                    "@id": "doi:10.1038/nature12373",
                    "name": "Nanometre-scale thermometry in a living cell",
                    "datePublished": "2013",
                    "creator": {"givenName": "G.", "familyName": "Kucsko"},
                },
                access_date="2026-05-06",
            )

        fetch_crossref.assert_called_once_with("doi:10.1038/nature12373")
        assert warnings == [
            "doi:10.1038/nature12373 is not an ESS-DIVE DOI; provided "
            "metadata was not treated as ESS-DIVE metadata."
        ]
        assert "ESS-DIVE repository" not in citation
        assert citation == (
            "Kucsko G (2013): Nanometre-scale thermometry in a living cell. "
            "Nature. Journal article. doi:10.1038/nature12373 accessed via "
            "Crossref API over ESS-DIVE MCP on 2026-05-06"
        )

    @pytest.mark.asyncio
    async def test_generate_data_citation_for_crossref_metadata_uses_provided_message(self):
        """Crossref-shaped metadata should warn and avoid an extra fetch."""
        citation, warnings = await generate_data_citation_for_metadata(
            {
                "DOI": "10.1038/nature12373",
                "type": "journal-article",
                "title": ["Nanometre-scale thermometry in a living cell"],
                "container-title": ["Nature"],
                "issued": {"date-parts": [[2013]]},
                "author": [{"given": "G.", "family": "Kucsko"}],
            },
            access_date="2026-05-06",
        )

        assert warnings == [
            "doi:10.1038/nature12373 is not an ESS-DIVE DOI; provided "
            "metadata was not treated as ESS-DIVE metadata."
        ]
        assert citation.startswith("Kucsko G (2013):")
        assert "Crossref API over ESS-DIVE MCP" in citation

    @pytest.mark.asyncio
    async def test_generate_data_citation_for_missing_essdive_doi_tries_crossref(self):
        """DOI-shaped ESS-DIVE misses should try Crossref before failing."""
        client = Mock()
        client.get_dataset = AsyncMock(side_effect=ValueError("not found"))
        crossref_message = {
            "DOI": "10.15485/does-exist-elsewhere",
            "type": "dataset",
            "title": ["Archived dataset"],
            "publisher": "Example Repository",
            "issued": {"date-parts": [[2024]]},
            "author": [{"given": "Ada", "family": "Lovelace"}],
        }

        with patch(
            "essdive_mcp.main._fetch_crossref_work",
            return_value=crossref_message,
        ) as fetch_crossref:
            citation, warnings = await generate_data_citation_for_identifier(
                client,
                "doi:10.15485/does-exist-elsewhere",
                access_date="2026-05-06",
            )

        client.get_dataset.assert_awaited_once()
        fetch_crossref.assert_called_once_with("doi:10.15485/does-exist-elsewhere")
        assert warnings == [
            "doi:10.15485/does-exist-elsewhere could not be retrieved from "
            "ESS-DIVE; citation was generated from Crossref metadata and may "
            "not describe an ESS-DIVE dataset."
        ]
        assert citation == (
            "Lovelace A (2024): Archived dataset. Example Repository. Dataset. "
            "doi:10.15485/does-exist-elsewhere accessed via Crossref API over "
            "ESS-DIVE MCP on 2026-05-06"
        )


class TestNormalizeDoi:
    """Tests for the _normalize_doi helper function."""

    def test_normalize_doi_with_doi_prefix(self):
        """Test normalizing a DOI that already has the doi: prefix."""
        result = _normalize_doi("doi:10.1234/example")
        assert result == "doi:10.1234/example"

    def test_normalize_doi_with_uppercase_doi_prefix(self):
        """Test normalizing a DOI with uppercase DOI prefix."""
        result = _normalize_doi("DOI:10.1234/example")
        assert result == "doi:10.1234/example"

    def test_normalize_doi_without_prefix(self):
        """Test normalizing a DOI without the doi: prefix."""
        result = _normalize_doi("10.1234/example")
        assert result == "doi:10.1234/example"

    def test_normalize_doi_with_https_url(self):
        """Test normalizing a DOI with https://doi.org/ URL."""
        result = _normalize_doi("https://doi.org/10.1234/example")
        assert result == "doi:10.1234/example"

    def test_normalize_doi_with_http_url(self):
        """Test normalizing a DOI with http://doi.org/ URL."""
        result = _normalize_doi("http://doi.org/10.1234/example")
        assert result == "doi:10.1234/example"

    def test_normalize_doi_with_doi_org_prefix(self):
        """Test normalizing a DOI with doi.org/ prefix."""
        result = _normalize_doi("doi.org/10.1234/example")
        assert result == "doi:10.1234/example"

    def test_normalize_doi_strips_whitespace(self):
        """Test that whitespace is stripped."""
        result = _normalize_doi("  10.1234/example  ")
        assert result == "doi:10.1234/example"

    def test_normalize_doi_complex_example(self):
        """Test normalizing a complex real DOI."""
        result = _normalize_doi("https://doi.org/10.15485/1234567")
        assert result == "doi:10.15485/1234567"


class TestDoiConversion:
    """Tests for DOI/ESS-DIVE ID conversion functions."""

    def test_doi_to_essdive_id_success(self):
        """Test successful DOI to ESS-DIVE ID conversion."""
        mock_response = {
            "id": "ess-dive-test-id-12345",
            "dataset": {
                "name": "Test Dataset",
                "doi": "10.1234/test"
            }
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = doi_to_essdive_id("10.1234/test")
            assert result == "ess-dive-test-id-12345"

    def test_doi_to_essdive_id_with_doi_prefix(self):
        """Test DOI conversion with doi: prefix."""
        mock_response = {
            "id": "ess-dive-test-id-67890",
            "dataset": {
                "name": "Test Dataset",
                "doi": "doi:10.1234/test2"
            }
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = doi_to_essdive_id("doi:10.1234/test2")
            assert result == "ess-dive-test-id-67890"

    def test_doi_to_essdive_id_missing_id(self):
        """Test DOI conversion when response has no ID."""
        mock_response = {
            "dataset": {"name": "Test Dataset"}
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            with pytest.raises(ValueError, match="No dataset ID found"):
                doi_to_essdive_id("10.1234/test")

    def test_essdive_id_to_doi_success(self):
        """Test successful ESS-DIVE ID to DOI conversion."""
        mock_response = {
            "id": "ess-dive-test-id-12345",
            "dataset": {
                "name": "Test Dataset",
                "doi": "10.1234/test"
            }
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = essdive_id_to_doi("ess-dive-test-id-12345")
            assert result == "doi:10.1234/test"

    def test_essdive_id_to_doi_with_url_format(self):
        """Test ESS-DIVE ID to DOI conversion when DOI is in URL format."""
        mock_response = {
            "id": "ess-dive-test-id-67890",
            "dataset": {
                "name": "Test Dataset",
                "doi": "https://doi.org/10.1234/test2"
            }
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = essdive_id_to_doi("ess-dive-test-id-67890")
            assert result == "doi:10.1234/test2"

    def test_essdive_id_to_doi_uses_dataset_at_id(self):
        """Test ESS-DIVE ID to DOI conversion using dataset @id field."""
        mock_response = {
            "id": "ess-dive-test-id-at-id",
            "dataset": {
                "name": "Test Dataset",
                "@id": "doi:10.1234/test3",
            }
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = essdive_id_to_doi("ess-dive-test-id-at-id")
            assert result == "doi:10.1234/test3"

    def test_essdive_id_to_doi_prefers_dataset_at_id_over_doi(self):
        """Test @id is preferred when both @id and doi fields are present."""
        mock_response = {
            "id": "ess-dive-test-id-both",
            "dataset": {
                "name": "Test Dataset",
                "@id": "doi:10.1234/preferred",
                "doi": "10.1234/fallback",
            }
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            result = essdive_id_to_doi("ess-dive-test-id-both")
            assert result == "doi:10.1234/preferred"

    def test_essdive_id_to_doi_missing_doi(self):
        """Test ESS-DIVE ID to DOI conversion when response has no DOI."""
        mock_response = {
            "id": "ess-dive-test-id-12345",
            "dataset": {
                "name": "Test Dataset"
            }
        }

        mock_response_obj = Mock()
        mock_response_obj.json.return_value = mock_response
        mock_response_obj.raise_for_status = Mock()

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            with pytest.raises(ValueError, match="No DOI found"):
                essdive_id_to_doi("ess-dive-test-id-12345")


class TestMalformedApiResponses:
    """Tests for malformed payloads/responses from ESS-DIVE/ESS-DeepDive."""

    @pytest.mark.asyncio
    async def test_get_dataset_malformed_json_raises_value_error(self):
        """Invalid JSON payloads from ESS-DIVE should raise a parse error."""
        client = ESSDiveClient(api_token="test_token")
        mock_response_obj = Mock()
        mock_response_obj.raise_for_status = Mock()
        mock_response_obj.json.side_effect = ValueError("malformed JSON")

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            with pytest.raises(ValueError, match="malformed JSON"):
                await client.get_dataset("ds1")

    def test_doi_to_essdive_id_malformed_response_raises_value_error(self):
        """Non-dict ESS-DIVE responses should be surfaced as conversion failures."""
        mock_response_obj = Mock()
        mock_response_obj.raise_for_status = Mock()
        mock_response_obj.json.return_value = ["unexpected", "list"]

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            with pytest.raises(ValueError, match="Failed to convert DOI"):
                doi_to_essdive_id("10.1234/test")

    def test_essdive_id_to_doi_malformed_dataset_type_raises_value_error(self):
        """Malformed dataset payloads should not be silently accepted."""
        mock_response_obj = Mock()
        mock_response_obj.raise_for_status = Mock()
        mock_response_obj.json.return_value = {
            "id": "ess-dive-test-id",
            "dataset": ["not", "a", "dict"],
        }

        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(
                return_value=mock_response_obj)
            mock_client_instance.__aenter__.return_value = mock_client_instance
            mock_client_instance.__aexit__.return_value = None
            mock_client_class.return_value = mock_client_instance

            with pytest.raises(ValueError, match="Failed to convert ESS-DIVE ID"):
                essdive_id_to_doi("ess-dive-test-id")

    def test_search_ess_deepdive_malformed_json_raises_value_error(self):
        """Malformed ESS-DeepDive JSON responses should raise parsing errors."""
        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.raise_for_status = Mock()
            mock_response_obj.json.side_effect = ValueError(
                "invalid deepdive JSON")
            mock_get.return_value = mock_response_obj

            with pytest.raises(ValueError, match="invalid deepdive JSON"):
                search_ess_deepdive(field_name="temperature")

    def test_get_ess_deepdive_dataset_http_error_is_propagated(self):
        """HTTP errors from malformed ESS-DeepDive file lookups should propagate."""
        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.raise_for_status.side_effect = requests.HTTPError(
                "404 not found"
            )
            mock_get.return_value = mock_response_obj

            with pytest.raises(requests.HTTPError, match="404 not found"):
                get_ess_deepdive_dataset("doi:10.1234/test", "missing.csv")


class TestSearchEssDeepDive:
    """Tests for the search_ess_deepdive function."""

    def test_search_ess_deepdive_by_field_name(self):
        """Test searching ESS-DeepDive by field name."""
        mock_response = {
            "results": [
                {
                    "field_name": "temperature",
                    "fieldDefinition": "Temperature measurement",
                    "recordCount": 1000,
                    "doi": "10.1234/test"
                }
            ],
            "pageCount": 1,
            "rowStart": 1,
            "pageSize": 25
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            result = search_ess_deepdive(field_name="temperature")

            assert result["pageCount"] == 1
            assert len(result["results"]) == 1
            assert result["results"][0]["field_name"] == "temperature"
            mock_get.assert_called_once()

    def test_search_ess_deepdive_with_text_value(self):
        """Test searching ESS-DeepDive by text field value."""
        mock_response = {
            "results": [
                {
                    "fieldValueText": "soil",
                    "field_name": "sample_type",
                    "recordCount": 500
                }
            ],
            "pageCount": 1,
            "rowStart": 1,
            "pageSize": 25
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            result = search_ess_deepdive(field_value_text="soil")

            assert result["pageCount"] == 1
            assert result["results"][0]["fieldValueText"] == "soil"

    def test_search_ess_deepdive_with_pagination(self):
        """Test that pagination parameters are included in request."""
        mock_response = {
            "results": [],
            "pageCount": 1,
            "rowStart": 50,
            "pageSize": 10
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            result = search_ess_deepdive(row_start=50, page_size=10)

            # Check that the call included pagination parameters
            call_args = mock_get.call_args
            params = call_args[1].get("params", {})
            assert params["rowStart"] == 50
            assert params["pageSize"] == 10

    def test_search_ess_deepdive_enforces_max_page_size(self):
        """Test that page_size is limited to 100."""
        mock_response = {
            "results": [],
            "pageCount": 1,
            "rowStart": 1,
            "pageSize": 100
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            # Request with page_size > 100
            result = search_ess_deepdive(page_size=200)

            # Check that page_size was capped at 100
            call_args = mock_get.call_args
            params = call_args[1].get("params", {})
            assert params["pageSize"] == 100

    def test_search_ess_deepdive_with_doi_filter(self):
        """Test searching with DOI filter."""
        mock_response = {
            "results": [
                {
                    "field_name": "temperature",
                    "doi": "10.1234/test"
                }
            ],
            "pageCount": 1
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            result = search_ess_deepdive(doi=["10.1234/test", "10.5678/test"])

            call_args = mock_get.call_args
            params = call_args[1].get("params", {})
            assert params["doi"] == ["doi:10.1234/test", "doi:10.5678/test"]

    def test_search_ess_deepdive_enforces_max_doi_count(self):
        """Test that DOI list is limited to 100 items."""
        mock_response = {
            "results": [],
            "pageCount": 1
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            # Create a list of 150 DOIs
            dois = [f"10.{i}/test" for i in range(150)]

            result = search_ess_deepdive(doi=dois)

            # Check that only 100 DOIs were sent
            call_args = mock_get.call_args
            params = call_args[1].get("params", {})
            assert len(params["doi"]) == 100


class TestGetEssDeepDiveDataset:
    """Tests for the get_ess_deepdive_dataset function."""

    def test_get_ess_deepdive_dataset_success(self):
        """Test successfully retrieving an ESS-DeepDive dataset."""
        mock_response = {
            "doi": "doi:10.1234/test",
            "file_path": "dataset.zip/data.csv",
            "file_name": "data.csv",
            "fields": [
                {
                    "field_name": "temperature",
                    "fieldDefinition": "Temperature measurement",
                    "dataType": "numeric"
                }
            ],
            "recordCount": 1000
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            result = get_ess_deepdive_dataset(
                "10.1234/test", "dataset.zip/data.csv")

            assert result["doi"] == "doi:10.1234/test"
            assert result["file_path"] == "dataset.zip/data.csv"
            assert len(result["fields"]) == 1

    def test_get_ess_deepdive_dataset_normalizes_doi(self):
        """Test that DOI is normalized to include doi: prefix."""
        mock_response = {
            "doi": "doi:10.1234/test",
            "fields": []
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            result = get_ess_deepdive_dataset("10.1234/test", "data.csv")

            # Check that the URL was constructed with doi: prefix
            call_args = mock_get.call_args
            url = call_args[0][0]
            assert "doi:10.1234/test" in url

    def test_get_ess_deepdive_dataset_with_doi_prefix_already(self):
        """Test when DOI already has doi: prefix."""
        mock_response = {
            "doi": "doi:10.1234/test",
            "fields": []
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            result = get_ess_deepdive_dataset("doi:10.1234/test", "data.csv")

            call_args = mock_get.call_args
            url = call_args[0][0]
            # Should not double the prefix
            assert url.count("doi:") == 1


    def test_get_ess_deepdive_dataset_accepts_a_doi_link(self):
        """A pasted https://doi.org/ link must reach the API as doi:10.xxxx/..."""
        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_get.return_value = Mock(
                json=Mock(return_value={"doi": "doi:10.1234/test", "fields": []}),
                raise_for_status=Mock(),
            )

            get_ess_deepdive_dataset("https://doi.org/10.1234/test", "data.csv")

            assert mock_get.call_args[0][0].endswith("/doi:10.1234/test:data.csv")


class TestPackageUrlIdentifiers:
    """The Dataset API finds a DOI only as doi:10.xxxx/... (#58)."""

    EXPECTED = "https://api.ess-dive.lbl.gov/packages/doi%3A10.15485%2F2453885"

    @pytest.mark.parametrize("identifier", [
        "doi:10.15485/2453885",
        "DOI:10.15485/2453885",
        "10.15485/2453885",
        " 10.15485/2453885 ",
        "https://doi.org/10.15485/2453885",
        "http://doi.org/10.15485/2453885",
        "https://dx.doi.org/10.15485/2453885",
        "doi.org/10.15485/2453885",
    ])
    def test_every_doi_form_reaches_the_api_as_doi_prefix(self, identifier):
        assert ESSDiveClient()._package_url(identifier) == self.EXPECTED

    @pytest.mark.parametrize("identifier", [
        "ess-dive-9ea5fe57db73c90-20241024T093714082510",
        "ess-dive-9727d2718c0d1d3-20230504T212419449020",
    ])
    def test_essdive_ids_pass_through_unchanged(self, identifier):
        assert ESSDiveClient()._package_url(identifier, "/versions") == (
            f"https://api.ess-dive.lbl.gov/packages/{identifier}/versions"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method, suffix", [
        ("get_dataset", ""),
        ("get_dataset_versions", "/versions"),
        ("get_dataset_status", "/status"),
        ("get_dataset_permissions", "/share"),
    ])
    async def test_every_dataset_lookup_converts_a_bare_doi(self, method, suffix):
        response = Mock(json=Mock(return_value={}), raise_for_status=Mock())
        with patch("essdive_mcp.main.httpx.AsyncClient") as client_class:
            http_client = client_class.return_value.__aenter__.return_value
            http_client.get = AsyncMock(return_value=response)

            await getattr(ESSDiveClient(), method)("10.15485/2453885")

            assert http_client.get.call_args[0][0] == f"{self.EXPECTED}{suffix}"


class TestGetEssDeepDiveFile:
    """Tests for the get_ess_deepdive_file function."""

    def test_get_ess_deepdive_file_success(self):
        """Test successfully retrieving an ESS-DeepDive file."""
        mock_response = {
            "doi": "doi:10.1234/test",
            "file_path": "dataset.zip/data.csv",
            "file_name": "data.csv",
            "fields": [
                {
                    "field_name": "temperature",
                    "fieldDefinition": "Temperature measurement",
                    "dataType": "numeric"
                }
            ],
            "data_download": {
                "contentSize": 1024000,
                "encoding_format": "text/csv",
                "contentURL": "https://example.com/data.csv"
            }
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            result = get_ess_deepdive_file(
                "10.1234/test", "dataset.zip/data.csv")

            assert result["file_name"] == "data.csv"
            assert "data_download" in result
            assert result["data_download"]["contentSize"] == 1024000

    def test_get_ess_deepdive_file_is_alias_for_dataset(self):
        """Test that get_ess_deepdive_file returns same data as get_ess_deepdive_dataset."""
        mock_response = {
            "doi": "doi:10.1234/test",
            "fields": [{"field_name": "test"}]
        }

        with patch("essdive_mcp.main.requests.get") as mock_get:
            mock_response_obj = Mock()
            mock_response_obj.json.return_value = mock_response
            mock_response_obj.raise_for_status = Mock()
            mock_get.return_value = mock_response_obj

            # Both functions should call the same API endpoint
            result1 = get_ess_deepdive_file("10.1234/test", "data.csv")
            result2 = get_ess_deepdive_dataset("10.1234/test", "data.csv")

            assert result1 == result2
            # Should have been called twice (once for each function)
            assert mock_get.call_count == 2


class TestEssDeepDiveFileSummary:
    """Tests for normalization of ESS-DeepDive file summary fields."""

    def test_summary_uses_current_api_keys(self):
        """Summary should map current ESS-DeepDive response keys correctly."""
        response = {
            "doi": "doi:10.1234/test",
            "data_file": "dataset.csv",
            "fields": [{"field_name": "temperature"}],
            "data_download": {
                "contentSize": 1000,
                "encodingFormat": "text/csv",
                "contentUrl": "https://example.org/dataset.csv",
            },
        }

        summary = _summarize_essdeepdive_file_response(response)

        assert summary["doi"] == "doi:10.1234/test"
        assert summary["file_name"] == "dataset.csv"
        assert summary["file_path"] == "dataset.csv"
        assert summary["total_fields"] == 1
        assert summary["field_names"] == ["temperature"]
        assert summary["download_info"]["content_size_kb"] == 1000
        assert "content_size_bytes" not in summary["download_info"]
        assert summary["download_info"]["encoding_format"] == "text/csv"
        assert summary["download_info"]["content_url"] == "https://example.org/dataset.csv"

    def test_summary_supports_legacy_fallback_keys(self):
        """Summary should still support legacy key names."""
        response = {
            "doi": "doi:10.1234/test",
            "file_name": "legacy.csv",
            "file_path": "legacy/path.csv",
            "fields": [{"fieldName": "legacy_field"}],
            "data_download": {
                "contentSize": 1000,
                "encoding_format": "text/csv",
                "contentURL": "https://example.org/legacy.csv",
            },
        }

        summary = _summarize_essdeepdive_file_response(response)

        assert summary["file_name"] == "legacy.csv"
        assert summary["file_path"] == "legacy/path.csv"
        assert summary["field_names"] == ["legacy_field"]
        assert summary["download_info"]["encoding_format"] == "text/csv"
        assert summary["download_info"]["content_url"] == "https://example.org/legacy.csv"


def test_reality():
    """Basic sanity check that tests are working."""
    assert 1 == 1


def _all_tools():
    """Return every tool as clients see it, by capturing the real server."""
    captured = {}

    async def capture_server(self):
        captured["tools"] = await self.list_tools()

    with patch.object(main_module.MCPServer, "run_stdio_async", capture_server), \
            patch.object(sys, "argv", ["essdive-mcp"]), \
            patch.object(main_module, "_resolve_startup_api_token", return_value=None):
        main_module.main()

    return {tool.name: tool for tool in captured["tools"]}


def _search_datasets_tool():
    return _all_tools()["search-datasets"]


class TestToolSchemas:
    """Tool guidance must reach clients, not sit in an unread docstring."""

    def test_every_parameter_of_every_tool_is_described(self):
        undescribed = [
            f"{tool.name}.{name}"
            for tool in _all_tools().values()
            for name, schema in tool.input_schema.get("properties", {}).items()
            if not schema.get("description")
        ]
        assert undescribed == []

    def test_every_tool_has_a_description_without_a_duplicate_args_section(self):
        for tool in _all_tools().values():
            assert tool.description, tool.name
            assert "Args:" not in tool.description, tool.name

    def test_descriptions_carry_no_source_indentation(self):
        for tool in _all_tools().values():
            assert tool.description == inspect.cleandoc(tool.description), tool.name

    def test_parameter_rules_that_silently_lose_results_are_stated(self):
        tools = _all_tools()

        def description(tool, parameter):
            properties = tools[tool].input_schema["properties"]
            return properties[parameter]["description"]

        assert "maximum 10" in description("get-dataset-versions", "page_size")
        assert "LATITUDE-FIRST" in description("coords-to-map-links", "bbox")
        assert "LATITUDE-FIRST" in description("coords-to-map-links", "points")

    def test_dataset_ids_accept_every_doi_form(self):
        """Every DOI form works now, so no description should warn against one."""
        tools = _all_tools()
        for tool, parameter in (
            ("get-dataset", "id"),
            ("generate-data-citation", "id"),
            ("get-ess-deepdive-file", "doi"),
        ):
            text = tools[tool].input_schema["properties"][parameter]["description"]
            assert "https://doi.org/" in text, tool
            assert "not found" not in text, tool

    def test_token_requirements_are_stated(self):
        tools = _all_tools()
        assert "requires an ESS-DIVE API token" in tools["get-dataset-status"].description
        assert "requires an ESS-DIVE API token" in tools["get-dataset-permissions"].description

    def test_citation_search_parameters_match_search_datasets(self):
        tools = _all_tools()
        search = tools["search-datasets"].input_schema["properties"]
        citation = tools["generate-data-citation"].input_schema["properties"]
        for name in ("query", "keywords", "provider_name", "sort", "begin_date"):
            assert citation[name]["description"] == search[name]["description"]

    def test_citation_precedence_is_stated(self):
        assert "first\nthat applies wins" in (
            _all_tools()["generate-data-citation"].description
        )


class TestSearchDatasetsToolSchema:
    """The parameter rules must reach clients, not sit in an unread docstring."""

    def test_easily_misused_parameters_state_their_rules(self):
        properties = _search_datasets_tool().input_schema["properties"]
        assert "METERS" in properties["radius"]["description"]
        assert "LATITUDE-FIRST" in properties["bbox"]["description"]
        assert "case-sensitive" in properties["keywords"]["description"]
        assert "ALL match" in properties["keywords"]["description"]
        assert "post-filter" in properties["variable_measured"]["description"]

    def test_description_steers_place_searches_away_from_keywords(self):
        description = _search_datasets_tool().description
        assert 'query="Alaska"' in description
        assert "next-search-page" in description


class TestNormalizeSearchText:
    """Multi-word text must not lose every word after the first."""

    @pytest.mark.parametrize("text, expected", [
        ("Alaska", "Alaska"),
        ("  Alaska  ", "Alaska"),
        ("Alaska?", "Alaska"),
        ("Alas*", "Alas*"),
        ("ESS-DIVE", "ESS-DIVE"),
        ('"Alaska"', '"Alaska"'),
        ('"soil carbon"', '"soil carbon"'),
        ("hydrology Alaska", "(hydrology AND Alaska)"),
        ("soil carbon in Alaska", "(soil AND carbon AND Alaska)"),
        ("datasets in Alaska", "Alaska"),
        ("What datasets are from Alaska?", "Alaska"),
        ("Utqiagvik (Barrow), Alaska", "(Utqiagvik AND Barrow AND Alaska)"),
        ("Alaska: soil", "(Alaska AND soil)"),
        ('"soil carbon" Alaska', '("soil carbon" AND Alaska)'),
        ('"soil carbon', "(soil AND carbon)"),
        ("ess-dive data", "(ess-dive AND data)"),
    ])
    def test_plain_text_requires_every_meaningful_word(self, text, expected):
        assert _normalize_search_text(text) == expected

    @pytest.mark.parametrize("text, expected", [
        ("Alaska AND permafrost", "(Alaska AND permafrost)"),
        ("xyzzyqq OR Alaska", "(xyzzyqq OR Alaska)"),
        ("Alaska NOT permafrost", "(Alaska NOT permafrost)"),
        ("Alaska -permafrost", "(Alaska -permafrost)"),
        ("+Alaska +permafrost", "(+Alaska +permafrost)"),
    ])
    def test_explicit_operators_keep_their_meaning(self, text, expected):
        assert _normalize_search_text(text) == expected

    def test_punctuation_only_text_is_left_alone(self):
        assert _normalize_search_text("?") == "?"

    @pytest.mark.asyncio
    async def test_search_sends_rewritten_text_and_records_it(self):
        response = Mock()
        response.json.return_value = {"total": 59, "result": []}
        response.raise_for_status.return_value = None
        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client = AsyncMock()
            mock_client_class.return_value.__aenter__.return_value = mock_client
            mock_client.get.return_value = response

            result = await ESSDiveClient().search_datasets(text="hydrology Alaska")

        params = mock_client.get.call_args.kwargs["params"]
        assert params["text"] == "(hydrology AND Alaska)"
        assert result["appliedText"] == "(hydrology AND Alaska)"
        assert "Search text sent to ESS-DIVE: (hydrology AND Alaska)" in (
            ESSDiveClient().format_results(result)
        )

    @pytest.mark.asyncio
    async def test_unchanged_text_is_not_reported_as_rewritten(self):
        response = Mock()
        response.json.return_value = {"total": 364, "result": []}
        response.raise_for_status.return_value = None
        with patch("essdive_mcp.main.httpx.AsyncClient") as mock_client_class:
            mock_client = AsyncMock()
            mock_client_class.return_value.__aenter__.return_value = mock_client
            mock_client.get.return_value = response

            result = await ESSDiveClient().search_datasets(text="Alaska")

        assert "appliedText" not in result


def _paged_filter_client(pages):
    """Build a client over fake API pages; ids starting with 'hit' match a filter."""
    client = ESSDiveClient()
    responses = {None: pages[0]}
    for index, page in enumerate(pages[:-1]):
        page["nextCursor"] = f"cursor-{index + 1}"
        responses[page["nextCursor"]] = pages[index + 1]
    for index, page in enumerate(pages[1:]):
        page["previousCursor"] = f"back-{index}"

    async def search_datasets(**kwargs):
        return dict(responses[kwargs.get("cursor")])

    async def get_dataset(identifier):
        variables = ["temperature"] if identifier.startswith("hit") else ["pH"]
        return {"dataset": {"variableMeasured": variables}}

    client.search_datasets = AsyncMock(side_effect=search_datasets)
    client.get_dataset = AsyncMock(side_effect=get_dataset)
    return client


def _fake_page(ids, total):
    return {"total": total, "result": [{"id": item} for item in ids]}


class TestLocalFilterScan:
    """Local filters must not report one page of matches as the whole answer."""

    FILTERS = {"variable_measured": ["temperature"]}

    @pytest.mark.asyncio
    async def test_scans_later_pages_and_reports_a_true_total(self):
        client = _paged_filter_client([
            _fake_page(["miss-1", "hit-1"], 5),
            _fake_page(["miss-2", "miss-3"], 5),
            _fake_page(["hit-2"], 5),
        ])

        result = await _execute_dataset_search_request(
            client, search_kwargs={"text": "Alaska"}, local_filters=self.FILTERS
        )

        assert [item["id"] for item in result["result"]] == ["hit-1", "hit-2"]
        assert result["total"] == 2
        assert result["filtering"]["complete"] is True
        assert result["filtering"]["scanned_results"] == 5
        assert result["filtering"]["native_total"] == 5
        assert "nextCursor" not in result

    @pytest.mark.asyncio
    async def test_stops_once_a_page_of_matches_is_full(self):
        client = _paged_filter_client([
            _fake_page(["hit-1", "miss-1"], 6),
            _fake_page(["hit-2", "hit-3"], 6),
            _fake_page(["hit-4", "hit-5"], 6),
        ])

        result = await _execute_dataset_search_request(
            client, search_kwargs={"text": "Alaska"}, local_filters=self.FILTERS
        )

        assert [item["id"] for item in result["result"]] == [
            "hit-1", "hit-2", "hit-3",
        ]
        assert result["total"] is None
        assert result["filtering"]["complete"] is False
        assert result["nextCursor"] == "cursor-2"
        assert client.search_datasets.await_count == 2

    @pytest.mark.asyncio
    async def test_stops_at_the_scan_limit_and_keeps_the_cursor(self):
        page_size = 50
        pages = [
            _fake_page([f"miss-{page}-{row}" for row in range(page_size)], 1000)
            for page in range(20)
        ]
        client = _paged_filter_client(pages)

        result = await _execute_dataset_search_request(
            client, search_kwargs={"text": "Alaska"}, local_filters=self.FILTERS
        )

        assert result["filtering"]["scanned_results"] == LOCAL_FILTER_SCAN_LIMIT
        assert result["result"] == []
        assert result["total"] is None
        assert result["nextCursor"] == "cursor-4"

    @pytest.mark.asyncio
    async def test_follow_up_scan_is_never_called_complete(self):
        """Reaching the end from a cursor says nothing about earlier pages."""
        client = _paged_filter_client([
            _fake_page(["hit-1"], 2),
            _fake_page(["hit-2"], 2),
        ])

        result = await _execute_dataset_search_request(
            client,
            search_kwargs={"text": "Alaska", "cursor": "cursor-1"},
            local_filters=self.FILTERS,
        )

        assert result["total"] is None
        assert result["filtering"]["complete"] is False
        assert "nextCursor" not in result

    @pytest.mark.asyncio
    async def test_keeps_the_first_pages_previous_cursor(self):
        client = _paged_filter_client([
            _fake_page(["miss-1"], 3),
            _fake_page(["miss-2"], 3),
            _fake_page(["hit-1"], 3),
        ])

        result = await _execute_dataset_search_request(
            client,
            search_kwargs={"text": "Alaska", "cursor": "cursor-1"},
            local_filters=self.FILTERS,
        )

        assert result["previousCursor"] == "back-0"

    @pytest.mark.asyncio
    async def test_search_without_filters_makes_one_request(self):
        client = _paged_filter_client([
            _fake_page(["hit-1"], 2),
            _fake_page(["hit-2"], 2),
        ])

        result = await _execute_dataset_search_request(
            client, search_kwargs={"text": "Alaska"}, local_filters={"funder": []}
        )

        assert client.search_datasets.await_count == 1
        assert result["total"] == 2
        assert "filtering" not in result

    def test_partial_scan_header_does_not_claim_a_total(self):
        formatted = ESSDiveClient().format_results({
            "total": None,
            "result": [],
            "nextCursor": "cursor-1",
            "filtering": {
                "native_total": 364,
                "scanned_results": 200,
                "complete": False,
            },
        })

        assert "Found" not in formatted
        assert "Scanned 200 API results in this request of 364" in formatted
        assert "total number of matches is not known" in formatted
        assert "next-search-page" in formatted


class TestDeepDiveDoiFilter:
    """The API returns nothing for DOIs without the doi: prefix."""

    @pytest.mark.parametrize("doi", [
        "doi:10.15485/2587853",
        "10.15485/2587853",
        "https://doi.org/10.15485/2587853",
    ])
    def test_common_forms_are_sent_with_the_prefix(self, doi):
        response = Mock()
        response.json.return_value = {"results": [], "pageCount": 0}
        with patch("essdive_mcp.main.requests.get", return_value=response) as get:
            search_ess_deepdive(doi=[doi])

        assert get.call_args.kwargs["params"]["doi"] == ["doi:10.15485/2587853"]


def _deepdive_pages(*row_counts):
    """Fake API pages; pageCount is rows on the page, as in the real API."""
    pages = []
    for index, count in enumerate(row_counts):
        pages.append({
            "pageCount": count,
            "results": [{"field_name": f"p{index}-{row}"} for row in range(count)],
            "next": "next-url" if index < len(row_counts) - 1 else None,
        })
    return pages


class TestDeepDivePagination:
    """Paging must follow the next link, because pageCount counts rows."""

    KWARGS = {"field_name": "temperature"}

    def _run(self, pages, **kwargs):
        with patch(
            "essdive_mcp.main.search_ess_deepdive", side_effect=pages
        ) as search:
            result = _run_deepdive_search(self.KWARGS, **kwargs)
        return result, search

    def test_single_page_reports_what_it_can_know(self):
        result, _ = self._run(
            _deepdive_pages(25, 25), row_start=26, page_size=25, max_pages=None
        )

        assert result["pagination_info"] == {
            "page_size": 25,
            "results_on_page": 25,
            "next_row_start": 51,
            "note": result["pagination_info"]["note"],
        }

    def test_last_page_has_no_pagination_info(self):
        result, _ = self._run(
            _deepdive_pages(25), row_start=1, page_size=25, max_pages=None
        )

        assert "pagination_info" not in result

    def test_oversized_page_size_uses_the_real_step(self):
        result, _ = self._run(
            _deepdive_pages(100, 100), row_start=1, page_size=500, max_pages=None
        )

        assert result["pagination_info"]["next_row_start"] == 101

    def test_stops_at_max_pages_and_counts_them_correctly(self):
        result, search = self._run(
            _deepdive_pages(2, 2, 2), row_start=1, page_size=2, max_pages=2
        )

        assert search.call_count == 2
        assert result["pages_fetched"] == 2
        assert result["total_results_fetched"] == 4
        assert result["next_row_start"] == 5
        assert "more results may be available" in result["note"]

    def test_stops_when_the_next_link_ends(self):
        result, search = self._run(
            _deepdive_pages(2, 1), row_start=1, page_size=2, max_pages=5
        )

        assert search.call_count == 2
        assert result["pages_fetched"] == 2
        assert result["total_results_fetched"] == 3
        assert "next_row_start" not in result

    def test_empty_page_after_a_full_last_page_is_not_counted(self):
        """The API sets next on any full page, even when nothing follows."""
        pages = _deepdive_pages(2, 2, 0)
        pages[1]["next"] = "next-url"

        result, search = self._run(pages, row_start=1, page_size=2, max_pages=5)

        assert search.call_count == 3
        assert result["pages_fetched"] == 2
        assert "next_row_start" not in result

    def test_one_row_page_does_not_end_the_scan_early(self):
        """A pageCount of 1 used to look like the final page."""
        result, search = self._run(
            _deepdive_pages(1, 1, 1), row_start=1, page_size=1, max_pages=5
        )

        assert search.call_count == 3
        assert result["total_results_fetched"] == 3


LOCAL_TOOLS = {"parse-flmd-file", "lookup-project-portal", "coords-to-map-links"}


class TestToolAnnotations:
    """Clients can only tell that every tool is read-only if it is declared (#57)."""

    def test_every_tool_is_marked_read_only(self):
        for tool in _all_tools().values():
            assert tool.annotations is not None, tool.name
            assert tool.annotations.read_only_hint is True, tool.name

    def test_only_tools_that_reach_an_outside_service_are_open_world(self):
        tools = _all_tools()
        assert LOCAL_TOOLS <= set(tools)
        for name, tool in tools.items():
            assert tool.annotations.open_world_hint is (name not in LOCAL_TOOLS), name


def _pyproject_version():
    text = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text()
    return re.search(r'^version = "([^"]+)"', text, re.MULTILINE).group(1)


class TestServerVersion:
    """pyproject.toml is the one place the version is set (#57)."""

    def test_package_version_comes_from_pyproject(self):
        import essdive_mcp

        assert essdive_mcp.__version__ == _pyproject_version()

    def test_crossref_user_agent_carries_the_version(self):
        assert f"essdive-mcp/{_pyproject_version()} " in main_module.CROSSREF_USER_AGENT

    @pytest.mark.asyncio
    async def test_clients_see_the_server_version(self):
        from mcp import Client

        captured = {}

        async def capture_server(self):
            captured["server"] = self

        with patch.object(main_module.MCPServer, "run_stdio_async", capture_server), \
                patch.object(sys, "argv", ["essdive-mcp"]), \
                patch.object(main_module, "_resolve_startup_api_token", return_value=None):
            # main() starts its own event loop, so it cannot run on this one.
            await asyncio.to_thread(main_module.main)

        # "auto" asks the server to describe itself (server/discover) and then
        # settles on 2026-07-28. A client pinned to that revision skips the
        # discovery step, and so never sees the server's details.
        for mode, protocol in (("auto", "2026-07-28"), ("legacy", "2025-11-25")):
            async with Client(captured["server"], mode=mode) as client:
                assert client.protocol_version == protocol, mode
                assert client.server_info.version == _pyproject_version(), mode
