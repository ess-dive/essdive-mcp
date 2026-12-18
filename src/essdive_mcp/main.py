#!/usr/bin/env python3
"""
ESS-DIVE MCP Server - Main entry point

This module implements a Model Context Protocol (MCP) server that provides
comprehensive tools for accessing and analyzing data from ESS-DIVE and ESS-DeepDive APIs.

MCP Tools Available:

**Dataset Search & Retrieval:**
  - search-datasets: Full-text search across ESS-DIVE datasets with filtering by creator,
    provider, publication date, temporal coverage, keywords, geographic bounds/nearby
    search, and local metadata-aware post-filters for fields exposed on full dataset
    records. Supports pagination and multiple result formats.
  - next-search-page / previous-search-page: Navigate the most recent dataset-search
    result set without exposing raw pagination cursors.
  - get-dataset: Retrieve detailed metadata for a specific dataset, including top-level
    package fields such as isPublic, dateUploaded, dateModified, citation, and
    available data files.
  - get-dataset-versions: List visible versions of a dataset from newest to oldest,
    with cursor-based pagination support for version history navigation.
  - next-dataset-versions-page / previous-dataset-versions-page: Navigate the most
    recent dataset-version history request without exposing raw pagination cursors.
  - get-dataset-status: Get workflow/status metadata for a dataset from the
    /packages/{identifier}/status endpoint.
  - get-dataset-permissions: Get sharing and access permission information for datasets.

**Identifier Conversion:**
  - doi-to-essdive-id: Convert Digital Object Identifiers (DOI) to ESS-DIVE dataset IDs.
    Handles multiple DOI formats (doi:10.xxxx, https://doi.org/10.xxxx, etc.).
  - essdive-id-to-doi: Convert ESS-DIVE dataset IDs to standardized DOI format.

**File-Level Metadata:**
  - parse-flmd-file: Parse File Level Metadata (FLMD) CSV files to extract filename and
    description mappings for dataset files.

**Export Helpers:**
  - generate-data-citation: Generate a consistent data citation with repository
    and access details for ESS-DIVE metadata, with Crossref fallback for other DOIs.

**Project References:**
    - lookup-project-portal: Look up ESS-DIVE-related project names, acronyms, descriptions,
        and portal URLs from shared local project reference data.

**ESS-DeepDive Search & Analysis:**
  - search-ess-deepdive: Search the ESS-DeepDive fusion database for data fields by name,
    definition, value (text/numeric/date), and record count. Supports multi-page results.
  - get-ess-deepdive-dataset: Retrieve detailed field information and metadata for a
    specific file in the ESS-DeepDive database.
  - get-ess-deepdive-file: Get comprehensive file-level information including field names,
    data types, summary statistics, and download metadata from ESS-DeepDive.

**Mapping:**
  - coords-to-map-links: Convert points or a bounding box to viewable map links (e.g., geojson.io).

Authentication:
  Public dataset reads do not require authentication. An API token can still be
  provided via --token, --token-file, or ESSDIVE_API_TOKEN for authenticated
  requests such as private-data access.
"""
import asyncio
import inspect
import os
import argparse
import json
import csv
import re
import logging
import secrets
import traceback
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from threading import RLock
from time import monotonic
import requests
from io import StringIO
from typing import Annotated, Dict, List, NoReturn, Optional, Any, Union, Awaitable, Callable, TypeVar
import httpx
from urllib.parse import quote
from urllib.parse import quote as url_quote
from uuid import uuid4

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from essdive_mcp import __version__
from essdive_mcp import projects as projects_module
from essdive_mcp.projects import ESSDIVE_PROJECTS


LOGGER = logging.getLogger("essdive_mcp")
REQUEST_TIMEOUT_SECONDS = 30.0
PAGINATION_STATE_TTL_SECONDS = 1800.0
PAGINATION_STATE_CLEANUP_INTERVAL_SECONDS = 60.0
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8000
DEFAULT_HTTP_PATH = "/mcp"
DEFAULT_ESSDIVE_ACCESS_METHOD = "ESS-DIVE API over ESS-DIVE MCP"
DEFAULT_CROSSREF_ACCESS_METHOD = "Crossref API over ESS-DIVE MCP"
CROSSREF_WORKS_URL = "https://api.crossref.org/works"
CROSSREF_USER_AGENT = (
    f"essdive-mcp/{__version__} (https://github.com/ess-dive/essdive-mcp)"
)
# Every tool only reads. Most reach an outside service (ESS-DIVE, ESS-DeepDive
# or Crossref); a few work only on their arguments or bundled data.
EXTERNAL_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
LOCAL_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
T = TypeVar("T")
SEARCH_DATASETS_DESCRIPTION = """\
Search for datasets in ESS-DIVE.

Start broad and report the "Found N" total to the user. For a place, use \
query (query="Alaska") or a bounding box. Avoid keywords for places: it \
matches a curated field exactly, so it misses most datasets. Every query word \
must match, so drop words that are not essential if a search comes back small.

Results with more pages end with a handle. When the user asks for more, next \
page, previous page, or continued results, call next-search-page or \
previous-search-page with that handle instead of repeating the search. Handles \
expire after 30 minutes without use.

Examples:
  query="permafrost" and page_size=10
  creator="Smith" and provider_name="NGEE Arctic"
  begin_date="2020" and end_date="2021-06" and format="detailed"
  bbox=[51.0, -180.0, 72.0, -129.0]
  lat=37.7749 and lon=-122.4194 and radius=5000
  query="snowmelt" and creator_affiliation="Pennsylvania"
""".strip()
# Words that say what the user wants rather than what the dataset contains. Solr
# already ignores some of these, but others ("from", "datasets") match only part
# of the catalog, so requiring them would quietly drop real results.
_SEARCH_FILLER_WORDS = frozenset({
    "a", "about", "all", "an", "and", "any", "are", "at", "by", "data",
    "dataset", "datasets", "ess-dive", "essdive", "find", "for", "from", "get",
    "give", "in", "is", "list", "me", "of", "on", "or", "please", "search",
    "show", "that", "the", "there", "to", "what", "which", "with", "within",
})
_SEARCH_OPERATORS = frozenset({"AND", "OR", "NOT", "&&", "||"})
_SEARCH_TOKEN_PATTERN = re.compile(r'"[^"]*"|\S+')
_SEARCH_EDGE_PUNCTUATION = ".,;:!?()[]{}\"'"
# Filtering fetches each dataset's full record, at about 7 records per second, so
# this bounds one tool call to roughly 30 seconds. Later calls resume the scan.
LOCAL_FILTER_SCAN_LIMIT = 200
LOCAL_FILTER_NOTE = (
    "Local post-filter: the server scans API results until it fills a page of "
    f"matches or has scanned {LOCAL_FILTER_SCAN_LIMIT} datasets. If the result "
    "says the scan is partial, next-search-page continues it."
)

# Tool parameters that several tools share, so their rules cannot drift apart.
DATASET_ID_FORMAT = (
    "An ESS-DIVE dataset ID (ess-dive-...) or a DOI, written as 10.xxxx/..., "
    "doi:10.xxxx/..., or a https://doi.org/ link."
)
# Link forms a DOI may arrive in, all reduced to doi:10.xxxx/... before use.
DOI_URL_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi.org/",
    "dx.doi.org/",
)
DatasetIdParam = Annotated[str, Field(description=DATASET_ID_FORMAT)]
ResultFormatParam = Annotated[str, Field(
    description="Result format: summary, detailed, or raw."
)]
FormatOverrideParam = Annotated[Optional[str], Field(description=(
    "Result format: summary, detailed, or raw. Omit to keep the format of the "
    "original request."
))]
SearchQueryParam = Annotated[Optional[str], Field(description=(
    "Full-text search. Every word must match: 'hydrology in Alaska' runs as "
    "(hydrology AND Alaska), with filler words such as 'in' and 'datasets' "
    "removed. Quote a phrase (\"soil carbon\"), or write AND, OR, or NOT "
    "yourself to control the logic."
))]
SearchCreatorParam = Annotated[Optional[str], Field(
    description="Filter by dataset creator name."
)]
SearchProviderParam = Annotated[Optional[str], Field(description=(
    "Filter by exact project/provider name, e.g. 'NGEE Arctic'. This is not a "
    "place filter."
))]
SearchDatePublishedParam = Annotated[Optional[str], Field(
    description="Publication date filter, e.g. '[2016 TO 2023]'."
)]
SearchBeginDateParam = Annotated[Optional[str], Field(description=(
    "Temporal coverage window start: YYYY, YYYY-MM, or YYYY-MM-DD."
))]
SearchEndDateParam = Annotated[Optional[str], Field(description=(
    "Temporal coverage window end: YYYY, YYYY-MM, or YYYY-MM-DD."
))]
SearchKeywordsParam = Annotated[Optional[Union[str, List[str]]], Field(description=(
    "Exact, case-sensitive match on the curated keyword field, which many "
    "datasets lack. Multiple keywords must ALL match, so lists shrink results "
    "fast. Use query, not keywords, for places and broad topics."
))]
SearchSortParam = Annotated[Optional[str], Field(description=(
    "Sort string, e.g. 'name:asc' or 'dateUploaded:desc,authorLastName:asc'. "
    "Results default to newest upload first, not relevance."
))]
SearchRowStartParam = Annotated[Optional[int], Field(description=(
    "Legacy row number to start on when not using cursor pagination."
))]
SearchHandleParam = Annotated[Optional[str], Field(description=(
    "The handle from a search-datasets result, which names that search. Pass "
    "it to page through that search; clients without an MCP session, such as "
    "those on the 2026-07-28 protocol, must. Omit it to use the most recent "
    "search in this session."
))]
VersionsHandleParam = Annotated[Optional[str], Field(description=(
    "The handle from a get-dataset-versions result, which names that version "
    "history. Pass it to page through that history; clients without an MCP "
    "session, such as those on the 2026-07-28 protocol, must. Omit it to use "
    "the most recent request in this session."
))]
DeepDiveDoiParam = Annotated[str, Field(
    description=(
        "The dataset DOI, written as 10.xxxx/..., doi:10.xxxx/..., or a "
        "https://doi.org/ link."
    )
)]
DeepDiveFilePathParam = Annotated[str, Field(description=(
    "The data_file value from a search-ess-deepdive result, e.g. 'data.csv' or "
    "'archive.zip/data.csv'."
))]
PROJECTS_SOURCE_PATH = str(Path(projects_module.__file__).resolve())

# Pagination-state key used when the transport carries no session identity of
# its own. stdio serves exactly one client per process, so every request there
# belongs to the same logical session; HTTP transports may not, so `main()`
# only sets this for stdio.
_SINGLE_CLIENT_SESSION_KEY: Optional[str] = None

# Whether the transport validates the session id it hands us. `main()` clears
# this under --stateless-http, where the session id is passed through unchecked.
_TRUST_TRANSPORT_SESSION_ID: bool = True


def _is_truthy(value: Optional[str]) -> bool:
    """Return True when a string value represents an enabled boolean."""
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _normalize_api_token(api_token: Optional[str]) -> Optional[str]:
    """Return a usable API token, or None for unset/null-like values."""
    if api_token is None:
        return None

    normalized = api_token.strip()
    if not normalized or normalized.lower() in {"null", "none"}:
        return None
    return normalized


def _configure_logging(verbose: bool) -> None:
    """Configure logging for MCP runtime diagnostics."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    LOGGER.setLevel(level)


def _truncate_text(value: str, max_length: int = 500) -> str:
    """Return text truncated to a bounded size with an indicator."""
    if len(value) <= max_length:
        return value
    return f"{value[:max_length]}... [truncated]"


def _iter_exception_chain(exc: BaseException):
    """Yield an exception plus any causes/contexts."""
    current: Optional[BaseException] = exc
    seen_ids: set[int] = set()
    while current and id(current) not in seen_ids:
        seen_ids.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _extract_http_error_details(exc: BaseException) -> Dict[str, Any]:
    """Extract HTTP-centric diagnostics from common request libraries."""
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        request_url = str(
            response.request.url) if response.request else str(response.url)
        details: Dict[str, Any] = {
            "status_code": response.status_code,
            "url": request_url,
        }
        body = response.text.strip()
        if body:
            details["response_body_preview"] = _truncate_text(body)
        return details

    if isinstance(exc, httpx.RequestError):
        details = {"url": str(exc.request.url)} if exc.request else {}
        if str(exc):
            details["request_error"] = str(exc)
        return details

    if isinstance(exc, requests.HTTPError):
        response = exc.response
        if response is None:
            return {}
        details = {
            "status_code": response.status_code,
            "url": response.url,
        }
        body = response.text.strip()
        if body:
            details["response_body_preview"] = _truncate_text(body)
        return details

    if isinstance(exc, requests.RequestException):
        details: Dict[str, Any] = {}
        request = getattr(exc, "request", None)
        if request and getattr(request, "url", None):
            details["url"] = request.url
        if str(exc):
            details["request_error"] = str(exc)
        return details

    return {}


def _build_tool_error_payload(
    operation: str,
    exc: BaseException,
    verbose: bool = False,
    context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a standard MCP tool error payload with optional diagnostics."""
    payload: Dict[str, Any] = {
        "error": {
            "operation": operation,
            "type": exc.__class__.__name__,
            "message": str(exc) or repr(exc),
        }
    }

    if context:
        payload["error"]["context"] = context

    for candidate in _iter_exception_chain(exc):
        http_details = _extract_http_error_details(candidate)
        if http_details:
            payload["error"]["http"] = http_details
            break

    if verbose:
        payload["error"]["traceback"] = traceback.format_exc()
    else:
        payload["error"]["hint"] = (
            "Run the MCP server with --verbose or set ESSDIVE_MCP_VERBOSE=1 for a traceback."
        )

    return payload


def _raise_tool_error(
    operation: str,
    exc: BaseException,
    verbose: bool = False,
    context: Optional[Dict[str, Any]] = None,
) -> NoReturn:
    """Log a tool failure and raise it as a ToolError carrying the JSON payload.

    A ToolError marks the result as an error (isError) so clients can tell it
    from a success, and its message reaches the client unchanged. The message
    of any other exception is withheld from the client, so failures must not
    escape as anything else.
    """
    payload = _build_tool_error_payload(
        operation, exc, verbose=verbose, context=context)
    if verbose:
        LOGGER.exception("Tool %s failed", operation)
    else:
        LOGGER.error("Tool %s failed: %s", operation,
                     payload["error"]["message"])
    raise ToolError(json.dumps(payload, indent=2)) from exc


def _context_without_none(context: Dict[str, Any]) -> Dict[str, Any]:
    """Drop unset keys before emitting tool context."""
    return {key: value for key, value in context.items() if value is not None}


def _transport_session_id(ctx: Context) -> Optional[str]:
    """Return the session id the transport vouched for on this request, if any."""
    if not _TRUST_TRANSPORT_SESSION_ID:
        return None

    # Streamable HTTP: the session manager rejects any id it did not issue
    # before the request reaches a tool, so the echoed header is trustworthy.
    headers = ctx.headers or {}
    session_id = headers.get("mcp-session-id")
    if session_id:
        return session_id

    # SSE carries its session in a query parameter instead, likewise checked
    # against the transport's live sessions before the message is dispatched.
    query_params = getattr(getattr(ctx.request_context, "request", None),
                           "query_params", None)
    if query_params:
        return query_params.get("session_id")

    return None


def _mcp_context_session_id(ctx: Optional[Context]) -> str:
    """Return a stable per-session key from the typed MCP server context."""
    if ctx is None:
        raise ValueError("MCP request context is required for pagination state.")

    session = ctx.session
    for attr_name in ("session_id", "id"):
        value = getattr(session, attr_name, None)
        if value:
            return str(value)

    # MCP 2026-07-28 builds a fresh session object per request, so identity has
    # to come off the transport instead.
    transport_session_id = _transport_session_id(ctx)
    if transport_session_id:
        return f"transport:{transport_session_id}"

    # MCPServer dropped the `Context.client_id` shortcut FastMCP 1.0 had, so
    # read the same value straight off the (open) request metadata.
    meta = getattr(ctx.request_context, "meta", None)
    client_id = meta.get("client_id") if isinstance(meta, Mapping) else None
    if client_id:
        return f"client:{client_id}"

    if _SINGLE_CLIENT_SESSION_KEY is not None:
        return _SINGLE_CLIENT_SESSION_KEY

    # Nothing identifies this caller. Anything derived from the request objects
    # would be recycled along with them - CPython reuses freed addresses, so
    # `id(session)` collides within a few dozen calls - and a collision here
    # hands one caller another caller's search chain. Mint a fresh key instead:
    # pagination cannot chain, but it can never cross over either.
    return f"unidentified:{uuid4()}"


def _default_dataset_search_is_public(api_token: Optional[str]) -> Optional[bool]:
    """Use public-only search anonymously; allow private matches when authenticated."""
    return True if not api_token else None


def _is_essdive_empty_search_response(response: httpx.Response) -> bool:
    """Return True when ESS-DIVE encodes an empty search result as HTTP 404."""
    if response.status_code != 404:
        return False

    try:
        payload = response.json()
    except ValueError:
        return False

    detail = payload.get("detail")
    return (
        isinstance(detail, str)
        and detail.strip().lower() == "no datasets were found."
    )


def _empty_dataset_search_result(
    *,
    row_start: Optional[int],
    page_size: Optional[int],
    cursor: Optional[str],
    is_public: Optional[bool],
    creator: Optional[str],
    provider_name: Optional[str],
    text: Optional[str],
    date_published: Optional[str],
    begin_date: Optional[str],
    end_date: Optional[str],
    keywords: Optional[List[str]],
    sort: Optional[str],
    bbox: Optional[str],
    lat: Optional[float],
    lon: Optional[float],
    radius: Optional[float],
) -> Dict[str, Any]:
    """Return a stable empty search payload when the API reports no matches."""
    payload = {
        "total": 0,
        "result": [],
        "query": {
            "isPublic": is_public,
            "creator": creator,
            "providerName": provider_name,
            "text": text,
            "datePublished": date_published,
            "beginDate": begin_date,
            "endDate": end_date,
            "keywords": keywords,
            "sort": sort,
            "cursor": cursor,
            "bbox": bbox,
            "lat": lat,
            "lon": lon,
            "radius": radius,
        },
    }
    if page_size is not None:
        payload["pageSize"] = page_size
    if row_start is not None:
        payload["rowStart"] = row_start
    return payload


def _quote_exact_search_phrase(value: str) -> str:
    """Wrap a search value in quotes so ESS-DIVE treats it as an exact phrase."""
    normalized_value = value.strip()
    if not normalized_value:
        return normalized_value
    if (
        len(normalized_value) >= 2
        and normalized_value[0] == '"'
        and normalized_value[-1] == '"'
    ):
        return normalized_value
    escaped_value = normalized_value.replace('"', '\\"')
    return f'"{escaped_value}"'


def _is_search_operator(token: str) -> bool:
    """Return True when a token shows the caller wrote explicit query syntax."""
    return token in _SEARCH_OPERATORS or token[0] in "+-!"


def _clean_search_word(token: str) -> str:
    """Strip sentence punctuation, which Solr would read as query syntax."""
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return token
    return token.strip(_SEARCH_EDGE_PUNCTUATION)


def _normalize_search_text(text: str) -> str:
    """Rewrite free text so the ESS-DIVE API applies every word.

    The API builds `text:<value>`, which ties only the first word to the search
    field and silently ignores the rest. Parentheses scope the whole value, and
    AND keeps a place or topic word from being dropped. Text that already uses
    operators keeps its meaning and only gains the parentheses.
    """
    stripped = text.strip()
    tokens = _SEARCH_TOKEN_PATTERN.findall(stripped)
    if any(_is_search_operator(token) for token in tokens):
        return f"({stripped})"

    words = [word for word in map(_clean_search_word, tokens) if word]
    if not words:
        return stripped
    kept = [word for word in words if word.lower() not in _SEARCH_FILLER_WORDS]
    kept = kept or words
    if len(kept) == 1:
        return kept[0]
    return f"({' AND '.join(kept)})"


def _record_applied_text(
    result: Dict[str, Any],
    text: Optional[str],
    applied_text: Optional[str],
) -> Dict[str, Any]:
    """Note a rewritten search so callers can see what actually ran."""
    if applied_text and applied_text != text:
        result["appliedText"] = applied_text
    return result


def _run_in_new_event_loop(awaitable: Awaitable[T]) -> T:
    """Run an awaitable in a dedicated event loop for sync helper functions."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(awaitable)
    finally:
        loop.close()


def _format_dataset_search_bbox(
    bbox: Union[str, List[float]],
) -> str:
    """Normalize a dataset-search bbox into the API's comma-delimited format."""
    if isinstance(bbox, str):
        parts = [part.strip() for part in bbox.split(",")]
    else:
        if len(bbox) != 4:
            raise ValueError(
                "bbox must contain exactly 4 values: min_lat,min_lon,max_lat,max_lon.")
        parts = [str(float(value)) for value in bbox]

    if len(parts) != 4:
        raise ValueError(
            "bbox must contain exactly 4 values: min_lat,min_lon,max_lat,max_lon.")

    try:
        return ",".join(str(float(part)) for part in parts)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "bbox values must be numeric and ordered as min_lat,min_lon,max_lat,max_lon."
        ) from exc


def _as_list(value: Any) -> List[Any]:
    """Return a value as a list without splitting strings into characters."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _as_string_list(value: Any) -> List[str]:
    """Flatten strings and lists of strings into a clean list."""
    values: List[str] = []
    for item in _as_list(value):
        if item is None:
            continue
        if isinstance(item, list):
            values.extend(_as_string_list(item))
            continue
        text = str(item).strip()
        if text:
            values.append(text)
    return values


def _person_display_name(person: Dict[str, Any]) -> str:
    """Return a readable name for a person-like object."""
    given_name = str(person.get("givenName") or "").strip()
    family_name = str(person.get("familyName") or "").strip()
    full_name = f"{given_name} {family_name}".strip()
    return full_name or str(person.get("name") or "").strip()


def _person_search_strings(person: Dict[str, Any]) -> List[str]:
    """Collect useful text fields from a person object for local matching."""
    values = []
    values.extend(_as_string_list(_person_display_name(person)))
    values.extend(_as_string_list(person.get("email")))
    values.extend(_as_string_list(person.get("affiliation")))
    values.extend(_as_string_list(person.get("@id")))
    return values


def _organization_search_strings(organization: Dict[str, Any]) -> List[str]:
    """Collect useful text fields from an organization object for local matching."""
    values = []
    values.extend(_as_string_list(organization.get("name")))
    values.extend(_as_string_list(organization.get("email")))
    values.extend(_as_string_list(organization.get("@id")))
    return values


def _search_result_provider_name(ds_data: Any) -> Optional[str]:
    """Return the canonical ``providerName`` string from a dataset record.

    ESS-DIVE dataset-search results expose the canonical provider/organization
    name directly as ``dataset.providerName`` (a plain string). This is the name
    that matched the ``providerName`` query, so it lets callers verify which
    provider each result actually belongs to without fetching the full record.
    """
    if isinstance(ds_data, dict):
        name = str(ds_data.get("providerName") or "").strip()
        if name:
            return name
    return None


def _summarize_provider(provider: Any) -> List[str]:
    """Return readable provider summaries from dataset metadata."""
    summaries: List[str] = []

    for item in _as_list(provider):
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            member = item.get("member")

            member_labels: List[str] = []
            for member_item in _as_list(member):
                if isinstance(member_item, dict):
                    member_name = _person_display_name(member_item)
                    job_title = str(member_item.get("jobTitle") or "").strip()
                    affiliation = str(member_item.get("affiliation") or "").strip()
                    parts = [part for part in [member_name, job_title, affiliation] if part]
                    if parts:
                        member_labels.append(", ".join(parts))
                else:
                    text = str(member_item).strip()
                    if text:
                        member_labels.append(text)

            label = name or ", ".join(_organization_search_strings(item))
            if member_labels:
                if label:
                    label = f"{label} ({'; '.join(member_labels)})"
                else:
                    label = "; ".join(member_labels)
            if label:
                summaries.append(label)
            continue

        text = str(item).strip()
        if text:
            summaries.append(text)

    return summaries


def _format_result_user_note(user: Any) -> Optional[str]:
    """Return a human-readable visibility note derived from the API user field."""
    if user is None:
        return None

    user_text = str(user).strip()
    if not user_text:
        return None
    if user_text == "anonymous":
        return "Results include public data only."
    return f"User: {user_text}"


def _should_show_is_public(value: Any, user: Any) -> bool:
    """Hide redundant public flags for anonymous result sets."""
    if value is None:
        return False
    user_text = str(user).strip() if user is not None else ""
    if user_text == "anonymous" and value is True:
        return False
    return True


def _markdown_link(label: str, url: Optional[str]) -> Optional[str]:
    """Return a Markdown link when a URL is available."""
    if not url:
        return None
    return f"[{label}]({url})"


@dataclass
class SearchPaginationState:
    """State needed to continue paging through a dataset search."""

    search_kwargs: Dict[str, Any]
    local_filters: Dict[str, List[str]]
    format_type: str
    next_cursor: Optional[str]
    previous_cursor: Optional[str]
    last_touched_monotonic: float


@dataclass
class VersionsPaginationState:
    """State needed to continue paging through dataset versions."""

    identifier: str
    format_type: str
    next_cursor: Optional[str]
    previous_cursor: Optional[str]
    last_touched_monotonic: float


@dataclass(frozen=True)
class ServerRuntimeConfig:
    """Resolved runtime settings for the MCP server process."""

    transport: str
    host: Optional[str]
    port: Optional[int]
    path: Optional[str]
    json_response: bool
    stateless_http: bool


class PaginationStateStore:
    """Track per-session pagination chains with idle expiry."""

    def __init__(
        self,
        *,
        ttl_seconds: float = PAGINATION_STATE_TTL_SECONDS,
        time_fn: Callable[[], float] = monotonic,
    ) -> None:
        self.search_by_session: Dict[str, Dict[str, SearchPaginationState]] = {}
        self.active_search_by_session: Dict[str, str] = {}
        self.versions_by_session: Dict[str, Dict[str, VersionsPaginationState]] = {}
        self.active_versions_by_session: Dict[str, str] = {}
        # Which session each chain is filed under, keyed by its handle (the
        # chain's state_id). Paging by handle needs no session, which is how
        # clients without protocol sessions (MCP 2026-07-28) continue a chain.
        self.search_handle_sessions: Dict[str, str] = {}
        self.versions_handle_sessions: Dict[str, str] = {}
        self._ttl_seconds = ttl_seconds
        self._time_fn = time_fn
        self._lock = RLock()

    @staticmethod
    def new_handle(kind: str) -> str:
        """Mint an unguessable handle for a new pagination chain.

        A handle is all a caller needs to page a chain, so it must not be
        derivable from anything a caller sends, such as a request id.
        """
        return f"{kind}_{secrets.token_urlsafe(16)}"

    def clear_session(self, session_id: str) -> None:
        """Remove all stored pagination state for a single session."""
        with self._lock:
            self.search_by_session.pop(session_id, None)
            self.active_search_by_session.pop(session_id, None)
            self.versions_by_session.pop(session_id, None)
            self.active_versions_by_session.pop(session_id, None)
            for index in (self.search_handle_sessions, self.versions_handle_sessions):
                for handle, owner in list(index.items()):
                    if owner == session_id:
                        del index[handle]

    def clear_all(self) -> None:
        """Remove all stored pagination state."""
        with self._lock:
            self.search_by_session.clear()
            self.active_search_by_session.clear()
            self.versions_by_session.clear()
            self.active_versions_by_session.clear()
            self.search_handle_sessions.clear()
            self.versions_handle_sessions.clear()

    def prune_expired(self) -> int:
        """Remove idle pagination state and return the number of entries deleted."""
        with self._lock:
            return self._prune_expired_locked(self._time_fn())

    def _prune_expired_locked(self, now: float) -> int:
        expired_count = 0

        for session_id, states in list(self.search_by_session.items()):
            for state_id, state in list(states.items()):
                if now - state.last_touched_monotonic >= self._ttl_seconds:
                    del states[state_id]
                    if self.search_handle_sessions.get(state_id) == session_id:
                        del self.search_handle_sessions[state_id]
                    expired_count += 1
            active_state_id = self.active_search_by_session.get(session_id)
            if active_state_id and active_state_id not in states:
                self.active_search_by_session.pop(session_id, None)
            if not states:
                self.search_by_session.pop(session_id, None)

        for session_id, states in list(self.versions_by_session.items()):
            for state_id, state in list(states.items()):
                if now - state.last_touched_monotonic >= self._ttl_seconds:
                    del states[state_id]
                    if self.versions_handle_sessions.get(state_id) == session_id:
                        del self.versions_handle_sessions[state_id]
                    expired_count += 1
            active_state_id = self.active_versions_by_session.get(session_id)
            if active_state_id and active_state_id not in states:
                self.active_versions_by_session.pop(session_id, None)
            if not states:
                self.versions_by_session.pop(session_id, None)

        return expired_count

    def save_search(
        self,
        *,
        session_id: str,
        state_id: str,
        search_kwargs: Dict[str, Any],
        local_filters: Dict[str, List[str]],
        format_type: str,
        result: Dict[str, Any],
    ) -> None:
        base_kwargs = dict(search_kwargs)
        base_kwargs["cursor"] = None
        base_kwargs["row_start"] = None

        now = self._time_fn()
        with self._lock:
            self._prune_expired_locked(now)
            session_states = self.search_by_session.setdefault(session_id, {})
            session_states[state_id] = SearchPaginationState(
                search_kwargs=base_kwargs,
                local_filters={key: list(values) for key, values in local_filters.items()},
                format_type=format_type,
                next_cursor=result.get("nextCursor"),
                previous_cursor=result.get("previousCursor"),
                last_touched_monotonic=now,
            )
            self.active_search_by_session[session_id] = state_id
            self.search_handle_sessions[state_id] = session_id

    def _locate_locked(
        self,
        kind: str,
        session_id: Optional[str],
        handle: Optional[str],
    ) -> tuple[Optional[str], Optional[str]]:
        """Return (owner session, state_id) for a handle, or the session's active chain."""
        by_session = getattr(self, f"{kind}_by_session")
        if handle:
            owner = getattr(self, f"{kind}_handle_sessions").get(handle)
            if owner is None or handle not in by_session.get(owner, {}):
                return None, None
            return owner, handle
        if session_id is None:
            return None, None
        return session_id, getattr(self, f"active_{kind}_by_session").get(session_id)

    def get_search_followup(
        self,
        session_id: Optional[str],
        direction: str,
        *,
        format_override: Optional[str] = None,
        handle: Optional[str] = None,
    ) -> tuple[str, Dict[str, Any], Dict[str, List[str]], str]:
        """Return the next or previous request for a search chain.

        With a handle, continue that chain whichever session it belongs to;
        an unknown handle is an error, never a fall back to another search.
        Without one, continue the session's most recent search.
        """
        now = self._time_fn()
        with self._lock:
            self._prune_expired_locked(now)
            owner, active_state_id = self._locate_locked("search", session_id, handle)
            session_states = (self.search_by_session.get(owner) or {}) if owner else {}
            search_state = (
                session_states.get(active_state_id) if active_state_id else None
            )
            if not search_state:
                if handle:
                    raise ValueError(_unknown_handle_message(handle, "search-datasets"))
                raise ValueError(
                    "No prior dataset search is available for pagination. Pass "
                    "the handle from the search-datasets result, or run the "
                    "search again."
                )

            cursor = (
                search_state.next_cursor
                if direction == "next"
                else search_state.previous_cursor
            )
            if not cursor:
                raise ValueError(
                    f"No {direction} page is available for this dataset search."
                )

            search_state.last_touched_monotonic = now
            followup_kwargs = dict(search_state.search_kwargs)
            followup_kwargs["cursor"] = cursor
            followup_kwargs["row_start"] = None
            followup_kwargs["page_size"] = None
            return (
                active_state_id,
                followup_kwargs,
                {
                    key: list(values)
                    for key, values in search_state.local_filters.items()
                },
                format_override or search_state.format_type,
            )

    def save_versions(
        self,
        *,
        session_id: str,
        state_id: str,
        identifier: str,
        format_type: str,
        result: Dict[str, Any],
    ) -> None:
        now = self._time_fn()
        with self._lock:
            self._prune_expired_locked(now)
            session_states = self.versions_by_session.setdefault(session_id, {})
            session_states[state_id] = VersionsPaginationState(
                identifier=identifier,
                format_type=format_type,
                next_cursor=result.get("nextCursor"),
                previous_cursor=result.get("previousCursor"),
                last_touched_monotonic=now,
            )
            self.active_versions_by_session[session_id] = state_id
            self.versions_handle_sessions[state_id] = session_id

    def get_versions_followup(
        self,
        session_id: Optional[str],
        direction: str,
        *,
        format_override: Optional[str] = None,
        handle: Optional[str] = None,
    ) -> tuple[str, str, str, str]:
        """Return the identifier and cursor for the next or previous versions page.

        Handles work as in get_search_followup.
        """
        now = self._time_fn()
        with self._lock:
            self._prune_expired_locked(now)
            owner, active_state_id = self._locate_locked("versions", session_id, handle)
            session_states = (self.versions_by_session.get(owner) or {}) if owner else {}
            versions_state = (
                session_states.get(active_state_id) if active_state_id else None
            )
            if not versions_state:
                if handle:
                    raise ValueError(
                        _unknown_handle_message(handle, "get-dataset-versions")
                    )
                raise ValueError(
                    "No prior dataset-version request is available for pagination. "
                    "Pass the handle from the get-dataset-versions result, or run "
                    "that request again."
                )

            cursor = (
                versions_state.next_cursor
                if direction == "next"
                else versions_state.previous_cursor
            )
            if not cursor:
                raise ValueError(
                    f"No {direction} page is available for this dataset-version request."
                )

            versions_state.last_touched_monotonic = now
            return (
                active_state_id,
                versions_state.identifier,
                cursor,
                format_override or versions_state.format_type,
            )

    def record_search_page(
        self, handle: str, *, format_type: str, result: Dict[str, Any]
    ) -> None:
        """Store the cursors of a page just fetched for a search chain.

        The chain stays where it is filed, so this needs no session id. That
        matters for callers without a session, whose session key changes on
        every request.
        """
        self._record_page("search", handle, format_type=format_type, result=result)

    def record_versions_page(
        self, handle: str, *, format_type: str, result: Dict[str, Any]
    ) -> None:
        """Store the cursors of a page just fetched for a versions chain."""
        self._record_page("versions", handle, format_type=format_type, result=result)

    def _record_page(
        self, kind: str, handle: str, *, format_type: str, result: Dict[str, Any]
    ) -> None:
        now = self._time_fn()
        with self._lock:
            owner, state_id = self._locate_locked(kind, None, handle)
            if owner is None or state_id is None:
                # Expired between fetching the page and recording it. The
                # caller still gets this page; the next call says to start over.
                return
            state = getattr(self, f"{kind}_by_session")[owner][state_id]
            state.format_type = format_type
            state.next_cursor = result.get("nextCursor")
            state.previous_cursor = result.get("previousCursor")
            state.last_touched_monotonic = now
            getattr(self, f"active_{kind}_by_session")[owner] = state_id


def _unknown_handle_message(handle: str, start_tool: str) -> str:
    """Explain an unusable handle so the caller can recover by starting again."""
    return (
        f"Handle {handle!r} is unknown or has expired. Handles expire after "
        f"{_pagination_ttl_minutes()} minutes without use, and do not survive a "
        f"server restart. Run {start_tool} again to get a new handle."
    )


def _pagination_ttl_minutes() -> int:
    return int(PAGINATION_STATE_TTL_SECONDS // 60)


async def _run_pagination_state_cleanup(
    pagination_store: PaginationStateStore,
    *,
    interval_seconds: float = PAGINATION_STATE_CLEANUP_INTERVAL_SECONDS,
) -> None:
    """Periodically evict idle pagination state while the server is running."""
    while True:
        await asyncio.sleep(interval_seconds)
        expired_entries = pagination_store.prune_expired()
        if expired_entries:
            LOGGER.debug("Expired %s idle pagination-state entries", expired_entries)


def _build_arg_parser() -> argparse.ArgumentParser:
    """Create the command-line parser for the MCP entrypoint."""
    parser = argparse.ArgumentParser(description="Run an ESS-DIVE MCP server")
    parser.add_argument(
        "--token",
        "-t",
        help="Optional ESS-DIVE API token for authenticated/private-data requests (can also use ESSDIVE_API_TOKEN env var)",
    )
    parser.add_argument(
        "--token-file",
        help="Path to a file containing an optional ESS-DIVE API token",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http", "streamable-http", "sse"],
        help=(
            "Server transport to use. Defaults to stdio for local MCP clients. "
            "Use streamable-http for hosted/Docker deployments."
        ),
    )
    parser.add_argument(
        "--host",
        help="Bind address for HTTP/SSE transports",
    )
    parser.add_argument(
        "--port",
        type=int,
        help="Port for HTTP/SSE transports",
    )
    parser.add_argument(
        "--path",
        help="HTTP endpoint path for streamable-http or SSE transports",
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        help="Use JSON response mode for streamable HTTP transport",
    )
    parser.add_argument(
        "--stateless-http",
        action="store_true",
        help="Disable sessionful streamable HTTP mode and treat each HTTP request independently",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose logging and include tracebacks in tool error responses",
    )
    return parser


def _resolve_runtime_config(args: argparse.Namespace) -> ServerRuntimeConfig:
    """Resolve runtime transport settings from CLI args and environment."""
    transport = args.transport or os.getenv("ESSDIVE_MCP_TRANSPORT") or "stdio"

    host = args.host or os.getenv("ESSDIVE_MCP_HOST")
    port = args.port
    if port is None:
        env_port = os.getenv("ESSDIVE_MCP_PORT")
        if env_port:
            port = int(env_port)
    path = args.path or os.getenv("ESSDIVE_MCP_PATH")

    json_response = (
        args.json_response or _is_truthy(os.getenv("ESSDIVE_MCP_JSON_RESPONSE"))
    )
    stateless_http = (
        args.stateless_http or _is_truthy(os.getenv("ESSDIVE_MCP_STATELESS_HTTP"))
    )

    if transport == "stdio":
        return ServerRuntimeConfig(
            transport="stdio",
            host=None,
            port=None,
            path=None,
            json_response=False,
            stateless_http=False,
        )

    if host is None:
        host = DEFAULT_HTTP_HOST
    if port is None:
        port = DEFAULT_HTTP_PORT
    if path is None:
        path = DEFAULT_HTTP_PATH

    normalized_transport = "streamable-http" if transport == "http" else transport
    return ServerRuntimeConfig(
        transport=normalized_transport,
        host=host,
        port=port,
        path=path,
        json_response=json_response,
        stateless_http=stateless_http,
    )


async def _execute_dataset_search_request(
    client: "ESSDiveClient",
    *,
    search_kwargs: Dict[str, Any],
    local_filters: Dict[str, List[str]],
) -> Dict[str, Any]:
    """Run an ESS-DIVE search and apply any local metadata filters."""
    result = await client.search_datasets(**search_kwargs)
    if not any(local_filters.values()):
        return result
    return await _scan_for_local_matches(
        client, result, search_kwargs=search_kwargs, local_filters=local_filters
    )


async def _scan_for_local_matches(
    client: "ESSDiveClient",
    first_page: Dict[str, Any],
    *,
    search_kwargs: Dict[str, Any],
    local_filters: Dict[str, List[str]],
) -> Dict[str, Any]:
    """Filter successive API pages until a page of matches is found or the limit hits.

    Matches can sit on any page, so filtering only the first page undercounts
    them. `total` stays None unless the whole result set was scanned, because
    any number short of that is a partial count.
    """
    wanted = len(first_page.get("result", []))
    page = first_page
    matches: List[Dict[str, Any]] = []
    scanned = 0

    while True:
        filtered = await _apply_local_dataset_filters(client, page, local_filters)
        matches.extend(filtered["result"])
        scanned += len(page.get("result", []))
        next_cursor = page.get("nextCursor")
        if (
            not next_cursor
            or len(matches) >= wanted
            or scanned >= LOCAL_FILTER_SCAN_LIMIT
        ):
            break
        page = await client.search_datasets(
            **{
                **search_kwargs,
                "cursor": next_cursor,
                "row_start": None,
                "page_size": None,
            }
        )

    started_at_beginning = (
        not search_kwargs.get("cursor") and (search_kwargs.get("row_start") or 1) == 1
    )
    complete = started_at_beginning and not next_cursor

    merged = dict(filtered)
    merged["result"] = matches
    merged["total"] = len(matches) if complete else None
    merged.pop("previousCursor", None)
    if first_page.get("previousCursor"):
        merged["previousCursor"] = first_page["previousCursor"]
    merged["filtering"] = {
        **filtered["filtering"],
        "native_total": first_page.get("total"),
        "scanned_results": scanned,
        "matched_results": len(matches),
        "complete": complete,
    }
    return merged


def _render_formatted_output(
    formatted: Union[str, Dict[str, Any]],
    format_type: str,
) -> str:
    """Serialize formatted MCP tool output."""
    if format_type == "raw":
        return json.dumps(formatted, indent=2)
    if isinstance(formatted, dict):
        return json.dumps(formatted, indent=2)
    return str(formatted)


def _pagination_tool_note(
    result: Dict[str, Any],
    *,
    next_tool: str,
    previous_tool: str,
) -> str:
    """Return a cursor-free note that points agents to stateful page tools.

    When the result carries a handle, the note gives the exact argument to
    pass, since clients without an MCP session cannot page without it.
    """
    handle = result.get("handle")
    argument = f' with handle="{handle}"' if handle else ""
    actions = []
    if result.get("nextCursor"):
        actions.append(f"use `{next_tool}`{argument} for the next page")
    if result.get("previousCursor"):
        actions.append(f"use `{previous_tool}`{argument} for the previous page")
    if not actions:
        return ""
    return f"\n\nMore paged results are available; {' or '.join(actions)}."


def _distribution_search_strings(
    distribution: Any,
    *,
    field: str,
) -> List[str]:
    """Collect a single distribution field across all file entries."""
    values: List[str] = []
    for item in _as_list(distribution):
        if isinstance(item, dict):
            values.extend(_as_string_list(item.get(field)))
    return values


def _summarize_temporal_coverage(temporal_coverage: Any) -> Optional[str]:
    """Return a compact temporal coverage string when available."""
    if not isinstance(temporal_coverage, dict):
        return None

    start_date = str(temporal_coverage.get("startDate") or "").strip()
    end_date = str(temporal_coverage.get("endDate") or "").strip()

    if start_date and end_date:
        return f"{start_date} to {end_date}"
    if start_date:
        return f"{start_date} onward"
    if end_date:
        return f"through {end_date}"
    return None


def _summarize_spatial_coverage(spatial_coverage: Any) -> List[str]:
    """Return readable spatial coverage summaries from ESS-DIVE place metadata."""
    summaries: List[str] = []

    for place in _as_list(spatial_coverage):
        if not isinstance(place, dict):
            continue

        descriptions = _as_string_list(place.get("description"))
        geo_entries = _as_list(place.get("geo"))
        geo_parts: List[str] = []
        for geo in geo_entries:
            if not isinstance(geo, dict):
                continue
            lat = geo.get("latitude")
            lon = geo.get("longitude")
            if lat is not None and lon is not None:
                geo_parts.append(f"{lat}, {lon}")

        description = "; ".join(descriptions)
        if description and geo_parts:
            summaries.append(f"{description} ({'; '.join(geo_parts)})")
        elif description:
            summaries.append(description)
        elif geo_parts:
            summaries.append("; ".join(geo_parts))

    return summaries


def _dataset_local_filter_candidates(
    dataset: Dict[str, Any],
    filter_name: str,
) -> List[str]:
    """Collect candidate strings for a local metadata filter."""
    if filter_name == "creator_affiliation":
        values: List[str] = []
        for creator in _as_list(dataset.get("creator")):
            if isinstance(creator, dict):
                values.extend(_as_string_list(creator.get("affiliation")))
        return values

    if filter_name == "variable_measured":
        return _as_string_list(dataset.get("variableMeasured"))

    if filter_name == "measurement_technique":
        return _as_string_list(dataset.get("measurementTechnique"))

    if filter_name == "funder":
        values: List[str] = []
        for funder in _as_list(dataset.get("funder")):
            if isinstance(funder, dict):
                values.extend(_organization_search_strings(funder))
            else:
                values.extend(_as_string_list(funder))
        return values

    if filter_name == "license":
        return _as_string_list(dataset.get("license"))

    if filter_name == "alternate_name":
        return _as_string_list(dataset.get("alternateName"))

    if filter_name == "editor":
        editor = dataset.get("editor")
        if isinstance(editor, dict):
            return _person_search_strings(editor)
        return _as_string_list(editor)

    if filter_name == "file_format":
        return _distribution_search_strings(
            dataset.get("distribution"), field="encodingFormat"
        )

    if filter_name == "file_name":
        return _distribution_search_strings(dataset.get("distribution"), field="name")

    if filter_name == "file_url":
        return _distribution_search_strings(
            dataset.get("distribution"), field="contentUrl"
        )

    return []


def _normalize_local_filter_values(
    value: Optional[Union[str, List[str]]],
) -> List[str]:
    """Normalize local filter values into a clean string list."""
    return _as_string_list(value)


def _dataset_matches_local_filters(
    dataset: Dict[str, Any],
    local_filters: Dict[str, List[str]],
) -> bool:
    """Return True when a dataset matches all requested local metadata filters."""
    for filter_name, expected_values in local_filters.items():
        if not expected_values:
            continue

        candidates = [
            candidate.lower()
            for candidate in _dataset_local_filter_candidates(dataset, filter_name)
            if candidate
        ]
        if not candidates:
            return False

        for expected in expected_values:
            normalized_expected = expected.strip().lower()
            if not normalized_expected:
                continue
            if not any(normalized_expected in candidate for candidate in candidates):
                return False

    return True


async def _hydrate_dataset_search_results(
    client: "ESSDiveClient",
    results: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Fetch full dataset records for a search result page."""
    semaphore = asyncio.Semaphore(5)

    async def fetch_item(item: Dict[str, Any]) -> Dict[str, Any]:
        dataset_id = item.get("id")
        if not dataset_id:
            return item

        async with semaphore:
            try:
                detail = await client.get_dataset(str(dataset_id))
            except Exception as exc:
                LOGGER.warning(
                    "Failed to hydrate dataset search result id=%s: %s",
                    dataset_id,
                    exc,
                )
                return item

        hydrated = dict(item)
        if isinstance(detail, dict):
            detail_dataset = detail.get("dataset")
            if isinstance(detail_dataset, dict):
                hydrated["dataset"] = detail_dataset
            for key in ("viewUrl", "citation", "dateUploaded", "dateModified", "isPublic"):
                if key in detail and key not in hydrated:
                    hydrated[key] = detail[key]
        return hydrated

    items = results.get("result", [])
    if not isinstance(items, list):
        return []
    return await asyncio.gather(*(fetch_item(item) for item in items))


async def _apply_local_dataset_filters(
    client: "ESSDiveClient",
    results: Dict[str, Any],
    local_filters: Dict[str, List[str]],
) -> Dict[str, Any]:
    """Apply metadata-aware local filters to search results using hydrated datasets."""
    active_filters = {
        key: values for key, values in local_filters.items() if values
    }
    if not active_filters:
        return results

    hydrated_items = await _hydrate_dataset_search_results(client, results)
    filtered_items = [
        item
        for item in hydrated_items
        if _dataset_matches_local_filters(item.get("dataset", {}), active_filters)
    ]

    filtered_results = dict(results)
    filtered_results["result"] = filtered_items
    filtered_results["total"] = len(filtered_items)

    query = filtered_results.get("query")
    if isinstance(query, dict):
        query = dict(query)
        query["localFilters"] = active_filters
        filtered_results["query"] = query

    filtered_results["filtering"] = {
        "mode": "api_search_then_local_metadata_filter",
        "native_total": results.get("total"),
        "scanned_results": len(hydrated_items),
        "matched_results": len(filtered_items),
        "local_filters": active_filters,
    }
    return filtered_results


def _normalize_lookup_text(value: str) -> str:
    """Normalize project lookup text for case-insensitive matching."""
    return re.sub(r"[^a-z0-9]+", "", value.lower())


@lru_cache(maxsize=1)
def _load_projects() -> List[Dict[str, Any]]:
    """Load project reference metadata bundled with the MCP package."""
    normalized_projects: List[Dict[str, Any]] = []
    for item in ESSDIVE_PROJECTS:
        if not isinstance(item, dict):
            continue

        aliases = item.get("aliases") or []
        if not isinstance(aliases, list):
            aliases = [str(aliases)]

        project = {
            "name": item.get("name"),
            "acronym": item.get("acronym"),
            "aliases": [str(alias) for alias in aliases if alias],
            "short_description": item.get("short_description"),
            "portal_url": item.get("portal_url"),
            "url": item.get("url") or item.get("portal_url"),
        }
        for key in (
            "mule_id",
            "mule_url",
            "sponsor_program",
            "project_type",
        ):
            if item.get(key):
                project[key] = item[key]

        normalized_projects.append(project)

    return normalized_projects


def _load_project_portals() -> List[Dict[str, Any]]:
    """Backward-compatible wrapper for older internal imports."""
    return _load_projects()


def search_projects(
    query: Optional[str] = None,
    limit: int = 10,
) -> Dict[str, Any]:
    """Search the shared project reference list by acronym, name, or alias."""
    if limit <= 0:
        raise ValueError("limit must be greater than 0.")

    projects = _load_projects()
    if not query:
        return {
            "query": None,
            "count": len(projects),
            "results": projects[:limit],
            "source_file": PROJECTS_SOURCE_PATH,
        }

    normalized_query = _normalize_lookup_text(query)
    if not normalized_query:
        raise ValueError("query must contain at least one letter or number.")

    scored_results: List[tuple[int, Dict[str, Any]]] = []
    for project in projects:
        name = str(project.get("name") or "")
        acronym = str(project.get("acronym") or "")
        description = str(project.get("short_description") or "")
        aliases = [str(alias) for alias in project.get("aliases") or []]

        score = 0
        candidates = [name, acronym, description, *aliases]
        normalized_candidates = [_normalize_lookup_text(value)
                                 for value in candidates if value]

        if acronym and normalized_query == _normalize_lookup_text(acronym):
            score = max(score, 120)
        if name and normalized_query == _normalize_lookup_text(name):
            score = max(score, 110)
        if any(normalized_query == _normalize_lookup_text(alias) for alias in aliases):
            score = max(score, 105)
        if acronym and normalized_query in _normalize_lookup_text(acronym):
            score = max(score, 95)
        if name and normalized_query in _normalize_lookup_text(name):
            score = max(score, 90)
        if any(normalized_query in _normalize_lookup_text(alias) for alias in aliases):
            score = max(score, 85)
        if any(normalized_query in candidate for candidate in normalized_candidates):
            score = max(score, 70)

        if score > 0:
            scored_results.append((score, project))

    scored_results.sort(
        key=lambda item: (-item[0], str(item[1].get("name") or "")))
    results = [item[1] for item in scored_results[:limit]]
    return {
        "query": query,
        "count": len(results),
        "results": results,
        "source_file": PROJECTS_SOURCE_PATH,
    }


def search_project_portals(
    query: Optional[str] = None,
    limit: int = 10,
) -> Dict[str, Any]:
    """Backward-compatible wrapper for older internal imports."""
    return search_projects(query=query, limit=limit)


def _validate_dataset_search_spatial_params(
    bbox: Optional[Union[str, List[float]]] = None,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    radius: Optional[float] = None,
) -> Optional[str]:
    """Validate and normalize ESS-DIVE dataset spatial search parameters."""
    point_search_requested = any(
        value is not None for value in (lat, lon, radius))
    if bbox is not None and point_search_requested:
        raise ValueError(
            "Use either bbox or lat/lon/radius for spatial search, not both.")

    if point_search_requested and not all(value is not None for value in (lat, lon, radius)):
        raise ValueError(
            "lat, lon, and radius must all be provided together for point-based search.")

    if radius is not None and radius <= 0:
        raise ValueError("radius must be greater than 0 meters.")

    if bbox is None:
        return None

    return _format_dataset_search_bbox(bbox)


# Helper functions for FLMD parsing
def sanitize_tsv_field(value) -> str:
    """Normalize a value destined for TSV output.

    Replaces any newlines / carriage returns / tabs with a single space,
    collapses consecutive whitespace, and strips leading/trailing spaces.
    Non-string values are coerced to string. None becomes empty string.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    # Replace problematic control characters with space
    value = value.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    # Collapse multiple whitespace to a single space
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def _looks_like_doi_identifier(identifier: Optional[str]) -> bool:
    """Return True when an identifier has a recognizable DOI shape."""
    text = sanitize_tsv_field(identifier)
    if not text:
        return False
    for prefix in (*DOI_URL_PREFIXES, "doi:"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
            break
    return bool(re.fullmatch(r"10\.\S+/.+", text))


def _is_essdive_doi(identifier: str) -> bool:
    """Return True for normalized ESS-DIVE DOI identifiers."""
    return _normalize_doi(identifier).startswith("doi:10.15485/")


def _crossref_access_method(access_method: str) -> str:
    """Use a Crossref-specific access phrase unless the caller customized it."""
    if access_method == DEFAULT_ESSDIVE_ACCESS_METHOD:
        return DEFAULT_CROSSREF_ACCESS_METHOD
    return access_method


def _citation_person_name(person: Any) -> Optional[str]:
    """Return an ESS-DIVE citation-formatted person name."""
    if not isinstance(person, dict):
        text = sanitize_tsv_field(person)
        return text or None

    family_name = sanitize_tsv_field(person.get("familyName") or person.get("family"))
    given_name = sanitize_tsv_field(person.get("givenName") or person.get("given"))
    if family_name and given_name:
        initials = " ".join(
            token[0].upper() for token in re.findall(r"[A-Za-z0-9]+", given_name)
        )
        return f"{family_name} {initials}".strip()

    name = sanitize_tsv_field(person.get("name"))
    if name:
        return name

    display_name = _person_display_name(person)
    return display_name or None


def _citation_provider_name(provider: Any) -> Optional[str]:
    """Return the first usable project/provider organization name."""
    for item in _as_list(provider):
        if isinstance(item, dict):
            name = sanitize_tsv_field(item.get("name"))
            if name:
                return name
            label = ", ".join(_organization_search_strings(item))
            if label:
                return label
            continue

        text = sanitize_tsv_field(item)
        if text:
            return text
    return None


def _citation_publication_year(dataset: Dict[str, Any], package: Dict[str, Any]) -> str:
    """Return the publication year for citation output."""
    for value in (
        dataset.get("datePublished"),
        package.get("dateUploaded"),
        package.get("dateModified"),
    ):
        text = sanitize_tsv_field(value)
        match = re.search(r"\d{4}", text)
        if match:
            return match.group(0)
    return "n.d."


def _citation_doi(dataset: Dict[str, Any], package: Dict[str, Any]) -> Optional[str]:
    """Return a normalized DOI from dataset or package metadata."""
    for value in (
        dataset.get("@id"),
        dataset.get("doi"),
        dataset.get("DOI"),
        package.get("doi"),
        package.get("@id"),
        package.get("DOI"),
    ):
        text = sanitize_tsv_field(value)
        if not text:
            continue
        doi_prefixes = ("doi:", "10.", *DOI_URL_PREFIXES)
        if text.lower().startswith(doi_prefixes):
            return _normalize_doi(text)
    return None


def _first_text(value: Any) -> Optional[str]:
    """Return the first nonblank text value from a string or list."""
    for item in _as_list(value):
        text = sanitize_tsv_field(item)
        if text:
            return text
    return None


def _crossref_publication_year(message: Dict[str, Any]) -> str:
    """Return the best publication year available from Crossref metadata."""
    for key in ("issued", "published-print", "published-online", "created"):
        date_parts = message.get(key, {}).get("date-parts")
        if not isinstance(date_parts, list) or not date_parts:
            continue
        first_part = date_parts[0]
        if isinstance(first_part, list) and first_part:
            year = sanitize_tsv_field(first_part[0])
            if re.fullmatch(r"\d{4}", year):
                return year
    return "n.d."


def _crossref_type_label(work_type: Any) -> str:
    """Return a human-readable Crossref work type."""
    text = sanitize_tsv_field(work_type)
    if not text:
        return "Reference"
    return text.replace("-", " ").capitalize()


def _fetch_crossref_work(doi: str) -> Dict[str, Any]:
    """Fetch a Crossref work metadata message for a DOI."""
    normalized_doi = _normalize_doi(doi)
    bare_doi = normalized_doi.removeprefix("doi:")
    try:
        response = requests.get(
            f"{CROSSREF_WORKS_URL}/{quote(bare_doi, safe='')}",
            headers={"User-Agent": CROSSREF_USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise ValueError(
            f"Crossref API request failed: {exc.__class__.__name__}"
        ) from exc
    if response.status_code != 200:
        raise ValueError(f"Crossref API returned HTTP {response.status_code}")

    try:
        payload = response.json()
    except ValueError as exc:
        raise ValueError("Crossref API returned invalid JSON") from exc

    message = payload.get("message")
    if not isinstance(message, dict):
        raise ValueError("Crossref response did not contain work metadata")
    return message


def generate_crossref_data_citation(
    message: Dict[str, Any],
    *,
    doi: Optional[str] = None,
    access_date: Optional[str] = None,
    access_method: str = DEFAULT_CROSSREF_ACCESS_METHOD,
) -> str:
    """Generate a citation-shaped reference from Crossref work metadata."""
    if not isinstance(message, dict):
        raise ValueError("Crossref metadata must be a dictionary.")

    access_date_value = _validate_access_date(access_date)
    access_method_value = sanitize_tsv_field(access_method)
    if not access_method_value:
        raise ValueError("access_method must not be blank.")

    authors = [
        name
        for name in (
            _citation_person_name(person)
            for person in _as_list(message.get("author"))
        )
        if name
    ]
    author_text = " ; ".join(authors) if authors else "Unknown author"
    year = _crossref_publication_year(message)
    title = _first_text(message.get("title"))
    if not title:
        raise ValueError("Crossref response did not contain a title.")

    source = (
        _first_text(message.get("container-title"))
        or sanitize_tsv_field(message.get("publisher"))
        or "Crossref"
    )
    work_type = _crossref_type_label(message.get("type"))
    raw_doi = sanitize_tsv_field(message.get("DOI")) or sanitize_tsv_field(doi)
    if not _looks_like_doi_identifier(raw_doi):
        raise ValueError("Crossref response did not contain a DOI.")
    citation_doi = _normalize_doi(raw_doi)

    return (
        f"{author_text} ({year}): {title}. {source}. {work_type}. "
        f"{citation_doi} accessed via {access_method_value} on {access_date_value}"
    )


def _validate_access_date(access_date: Optional[str]) -> str:
    """Return an ISO access date, defaulting to the server's current date."""
    if access_date is None:
        return date.today().isoformat()

    value = sanitize_tsv_field(access_date)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("access_date must use YYYY-MM-DD format.")
    return value


def _ensure_repository_clause(citation: str) -> str:
    """Add the ESS-DIVE repository clause to an existing ESS-DIVE citation."""
    if "ESS-DIVE repository" in citation:
        return citation.rstrip(".")
    return re.sub(
        r"\.\s+Dataset\.\s+(doi:10\.)",
        r", ESS-DIVE repository. Dataset. \1",
        citation.rstrip("."),
        count=1,
    )


def generate_essdive_data_citation(
    metadata: Dict[str, Any],
    *,
    access_date: Optional[str] = None,
    access_method: str = DEFAULT_ESSDIVE_ACCESS_METHOD,
) -> str:
    """Generate a consistent ESS-DIVE data citation from package metadata."""
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a dictionary.")

    dataset = metadata.get("dataset")
    if not isinstance(dataset, dict):
        dataset = metadata

    access_date_value = _validate_access_date(access_date)
    access_method_value = sanitize_tsv_field(access_method)
    if not access_method_value:
        raise ValueError("access_method must not be blank.")

    existing_citation = sanitize_tsv_field(metadata.get("citation"))
    if existing_citation:
        base_citation = _ensure_repository_clause(existing_citation)
        return (
            f"{base_citation} accessed via {access_method_value} "
            f"on {access_date_value}"
        )

    creators = [
        name
        for name in (
            _citation_person_name(person)
            for person in _as_list(dataset.get("creator"))
        )
        if name
    ]
    title = sanitize_tsv_field(dataset.get("name"))
    doi = _citation_doi(dataset, metadata)

    if creators and title and doi:
        year = _citation_publication_year(dataset, metadata)
        provider_name = _citation_provider_name(dataset.get("provider"))
        if not provider_name:
            provider_name = _citation_provider_name(dataset.get("publisher"))
        if not provider_name:
            # Dataset-search results expose the canonical provider as a plain
            # ``providerName`` string instead of a full ``provider`` object.
            provider_name = sanitize_tsv_field(dataset.get("providerName"))
        repository_clause = "ESS-DIVE repository"
        if provider_name:
            repository_clause = f"{provider_name}, {repository_clause}"

        return (
            f"{' ; '.join(creators)} ({year}): {title}. "
            f"{repository_clause}. Dataset. {doi} "
            f"accessed via {access_method_value} on {access_date_value}"
        )

    missing = []
    if not creators:
        missing.append("dataset.creator")
    if not title:
        missing.append("dataset.name")
    if not doi:
        missing.append("dataset.@id or dataset.doi")
    raise ValueError(
        "Dataset metadata is missing fields required for a data citation: "
        + ", ".join(missing)
    )


def _metadata_dataset(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Return nested dataset metadata when present, otherwise the metadata itself."""
    dataset = metadata.get("dataset")
    if isinstance(dataset, dict):
        return dataset
    return metadata


def _metadata_citation_entries(metadata: Any) -> List[Dict[str, Any]]:
    """Return package metadata entries from a package, package list, or result array."""
    if isinstance(metadata, list):
        return [item for item in metadata if isinstance(item, dict)]

    if not isinstance(metadata, dict):
        return []

    results = metadata.get("result")
    if isinstance(results, list):
        return [item for item in results if isinstance(item, dict)]

    return [metadata]


def _metadata_lookup_identifier(metadata: Dict[str, Any]) -> Optional[str]:
    """Return the best identifier to use for an ESS-DIVE package metadata lookup."""
    identifier = sanitize_tsv_field(metadata.get("id"))
    if identifier:
        return identifier

    dataset = _metadata_dataset(metadata)
    doi = _citation_doi(dataset, metadata)
    if doi:
        return doi

    return None


def _metadata_lookup_keys(metadata: Dict[str, Any]) -> List[str]:
    """Return normalized keys that can match provided identifiers to metadata."""
    keys: List[str] = []
    for value in (
        metadata.get("id"),
        metadata.get("@id"),
        metadata.get("doi"),
        metadata.get("DOI"),
    ):
        text = sanitize_tsv_field(value)
        if text:
            keys.append(text)

    dataset = _metadata_dataset(metadata)
    for value in (
        dataset.get("@id"),
        dataset.get("doi"),
        dataset.get("DOI"),
    ):
        text = sanitize_tsv_field(value)
        if text:
            keys.append(text)

    normalized_keys: List[str] = []
    for key in keys:
        normalized_keys.append(key)
        if _looks_like_doi_identifier(key):
            normalized_keys.append(_normalize_doi(key))

    unique_keys: List[str] = []
    seen = set()
    for key in normalized_keys:
        if key not in seen:
            seen.add(key)
            unique_keys.append(key)
    return unique_keys


def _metadata_index_by_identifier(metadata: Any) -> Dict[str, Dict[str, Any]]:
    """Index package metadata entries by ESS-DIVE IDs and DOI variants."""
    indexed: Dict[str, Dict[str, Any]] = {}
    for item in _metadata_citation_entries(metadata):
        for key in _metadata_lookup_keys(item):
            indexed.setdefault(key, item)
    return indexed


def _identifier_lookup_keys(identifier: str) -> List[str]:
    """Return identifier variants for looking up supplied metadata entries."""
    key = sanitize_tsv_field(identifier)
    if not key:
        return []
    keys = [key]
    if _looks_like_doi_identifier(key):
        keys.append(_normalize_doi(key))
    return keys


async def generate_data_citation_for_metadata(
    metadata: Dict[str, Any],
    *,
    access_date: Optional[str] = None,
    access_method: str = DEFAULT_ESSDIVE_ACCESS_METHOD,
) -> tuple[str, List[str]]:
    """Generate a citation from provided metadata while preserving source clarity."""
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a dictionary.")

    dataset = _metadata_dataset(metadata)
    doi = _citation_doi(dataset, metadata)

    if doi and not _is_essdive_doi(doi):
        warnings = [
            f"{doi} is not an ESS-DIVE DOI; provided metadata was not treated "
            "as ESS-DIVE metadata."
        ]
        if metadata.get("DOI") or dataset.get("DOI"):
            crossref_message = metadata
        else:
            crossref_message = await asyncio.to_thread(_fetch_crossref_work, doi)

        return (
            generate_crossref_data_citation(
                crossref_message,
                doi=doi,
                access_date=access_date,
                access_method=_crossref_access_method(access_method),
            ),
            warnings,
        )

    return (
        generate_essdive_data_citation(
            metadata,
            access_date=access_date,
            access_method=access_method,
        ),
        [],
    )


async def generate_data_citation_for_search_item(
    client: "ESSDiveClient",
    metadata: Dict[str, Any],
    *,
    access_date: Optional[str] = None,
    access_method: str = DEFAULT_ESSDIVE_ACCESS_METHOD,
) -> tuple[str, List[str]]:
    """Generate a citation for a search/list item, fetching detail only if needed."""
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a dictionary.")

    if sanitize_tsv_field(metadata.get("citation")):
        return await generate_data_citation_for_metadata(
            metadata,
            access_date=access_date,
            access_method=access_method,
        )

    identifier = _metadata_lookup_identifier(metadata)
    if identifier:
        return await generate_data_citation_for_identifier(
            client,
            identifier,
            access_date=access_date,
            access_method=access_method,
        )

    return await generate_data_citation_for_metadata(
        metadata,
        access_date=access_date,
        access_method=access_method,
    )


async def generate_data_citations_for_metadata(
    client: "ESSDiveClient",
    metadata: Any,
    *,
    access_date: Optional[str] = None,
    access_method: str = DEFAULT_ESSDIVE_ACCESS_METHOD,
) -> tuple[List[str], List[str]]:
    """Generate one or more citations from package metadata or search/list results."""
    entries = _metadata_citation_entries(metadata)
    if not entries:
        raise ValueError("metadata must be a package object, result list, or search response.")

    is_search_response = isinstance(metadata, list) or (
        isinstance(metadata, dict) and isinstance(metadata.get("result"), list)
    )
    citations: List[str] = []
    warnings: List[str] = []

    for item in entries:
        if is_search_response:
            citation, item_warnings = await generate_data_citation_for_search_item(
                client,
                item,
                access_date=access_date,
                access_method=access_method,
            )
        else:
            citation, item_warnings = await generate_data_citation_for_metadata(
                item,
                access_date=access_date,
                access_method=access_method,
            )

        citations.append(citation)
        warnings.extend(item_warnings)

    return citations, warnings


async def generate_data_citation_for_identifier(
    client: "ESSDiveClient",
    identifier: str,
    *,
    access_date: Optional[str] = None,
    access_method: str = DEFAULT_ESSDIVE_ACCESS_METHOD,
) -> tuple[str, List[str]]:
    """Generate a citation from an identifier with Crossref fallback for DOIs."""
    warnings: List[str] = []
    normalized_doi = (
        _normalize_doi(identifier) if _looks_like_doi_identifier(identifier) else None
    )

    if normalized_doi and not _is_essdive_doi(normalized_doi):
        crossref_message = await asyncio.to_thread(
            _fetch_crossref_work, normalized_doi
        )
        warnings.append(
            f"{normalized_doi} is not an ESS-DIVE DOI; citation was generated "
            "from Crossref metadata and may not describe an ESS-DIVE dataset."
        )
        return (
            generate_crossref_data_citation(
                crossref_message,
                doi=normalized_doi,
                access_date=access_date,
                access_method=_crossref_access_method(access_method),
            ),
            warnings,
        )

    try:
        metadata = await client.get_dataset(identifier)
        return (
            generate_essdive_data_citation(
                metadata,
                access_date=access_date,
                access_method=access_method,
            ),
            warnings,
        )
    except Exception as essdive_exc:
        if not normalized_doi:
            raise

        try:
            crossref_message = await asyncio.to_thread(
                _fetch_crossref_work, normalized_doi
            )
        except Exception as crossref_exc:
            raise ValueError(
                f"Failed to retrieve citation metadata for {normalized_doi} "
                "from ESS-DIVE or Crossref. "
                f"ESS-DIVE error: {essdive_exc}. Crossref error: {crossref_exc}"
            ) from crossref_exc

        warnings.append(
            f"{normalized_doi} could not be retrieved from ESS-DIVE; citation "
            "was generated from Crossref metadata and may not describe an "
            "ESS-DIVE dataset."
        )
        return (
            generate_crossref_data_citation(
                crossref_message,
                doi=normalized_doi,
                access_date=access_date,
                access_method=_crossref_access_method(access_method),
            ),
            warnings,
        )


async def generate_data_citations_for_identifiers(
    client: "ESSDiveClient",
    identifiers: List[str],
    *,
    dataset_metadata: Any = None,
    access_date: Optional[str] = None,
    access_method: str = DEFAULT_ESSDIVE_ACCESS_METHOD,
) -> tuple[List[str], List[str]]:
    """Generate citations for identifiers, reusing supplied metadata citations first."""
    if not identifiers:
        raise ValueError("ids must contain at least one identifier.")

    metadata_index = _metadata_index_by_identifier(dataset_metadata)
    citations: List[str] = []
    warnings: List[str] = []

    for identifier in identifiers:
        item = None
        for key in _identifier_lookup_keys(identifier):
            item = metadata_index.get(key)
            if item is not None:
                break

        if item is not None and sanitize_tsv_field(item.get("citation")):
            citation, item_warnings = await generate_data_citation_for_metadata(
                item,
                access_date=access_date,
                access_method=access_method,
            )
        else:
            citation, item_warnings = await generate_data_citation_for_identifier(
                client,
                identifier,
                access_date=access_date,
                access_method=access_method,
            )

        citations.append(citation)
        warnings.extend(item_warnings)

    return citations, warnings


async def generate_data_citations_for_search(
    client: "ESSDiveClient",
    *,
    search_kwargs: Dict[str, Any],
    local_filters: Optional[Dict[str, List[str]]] = None,
    access_date: Optional[str] = None,
    access_method: str = DEFAULT_ESSDIVE_ACCESS_METHOD,
) -> tuple[List[str], List[str]]:
    """Run a dataset search and return citations for the result page."""
    result = await _execute_dataset_search_request(
        client,
        search_kwargs=search_kwargs,
        local_filters=local_filters or {},
    )
    return await generate_data_citations_for_metadata(
        client,
        result,
        access_date=access_date,
        access_method=access_method,
    )


def _format_citation_output(citation: str, warnings: List[str]) -> str:
    """Render citation output with agent-visible warning lines."""
    if not warnings:
        return citation
    warning_text = "\n".join(f"WARNING: {warning}" for warning in warnings)
    return f"{warning_text}\n\n{citation}"


def _format_citations_output(citations: List[str], warnings: List[str]) -> str:
    """Render one or more citations with any agent-visible warnings."""
    if not citations:
        raise ValueError("No citations were generated.")

    citation_text = "\n".join(citations)
    if not warnings:
        return citation_text
    warning_text = "\n".join(f"WARNING: {warning}" for warning in warnings)
    return f"{warning_text}\n\n{citation_text}"


def _norm_header_key(h: str) -> str:
    """Normalize a CSV header key for matching regardless of case/spacing/punct."""
    if not isinstance(h, str):
        h = str(h)
    return re.sub(r"[^a-z0-9]", "", h.lower())


def _bbox_from_points(points: List[List[float]]) -> List[float]:
    """Return [min_lat, min_lon, max_lat, max_lon] from a list of [lat, lon] points."""
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    return [min(lats), min(lons), max(lats), max(lons)]


def _geojson_for_points(points: List[List[float]]) -> Dict[str, Any]:
    """Build a GeoJSON FeatureCollection for points (input points are [lat, lon])."""
    features = []
    for lat, lon in points:
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
                "properties": {},
            }
        )
    return {"type": "FeatureCollection", "features": features}


def _geojson_for_bbox(bbox: List[float]) -> Dict[str, Any]:
    """Build a GeoJSON Polygon for bbox [min_lat, min_lon, max_lat, max_lon]."""
    min_lat, min_lon, max_lat, max_lon = bbox
    coordinates = [
        [min_lon, min_lat],
        [min_lon, max_lat],
        [max_lon, max_lat],
        [max_lon, min_lat],
        [min_lon, min_lat],
    ]
    return {"type": "Polygon", "coordinates": [coordinates]}


def _geojson_io_link(geojson_obj: Dict[str, Any]) -> str:
    """Return a geojson.io link that loads the provided GeoJSON."""
    encoded = url_quote(json.dumps(geojson_obj, separators=(",", ":")))
    return f"https://geojson.io/#data=data:application/json,{encoded}"


def _osm_bbox_link(bbox: List[float]) -> str:
    """Return an OpenStreetMap link that frames the provided bbox."""
    min_lat, min_lon, max_lat, max_lon = bbox
    return (
        "https://www.openstreetmap.org/"
        f"?minlon={min_lon}&minlat={min_lat}&maxlon={max_lon}&maxlat={max_lat}"
    )


def _google_maps_center_link(
    center: List[float], zoom: Optional[int] = None
) -> str:
    """Return a Google Maps link centered on a point."""
    lat, lon = center
    params = f"api=1&map_action=map&center={lat},{lon}"
    if zoom is not None:
        params += f"&zoom={zoom}"
    return f"https://www.google.com/maps/@?{params}"


def _kml_document(name: str, placemarks: List[str]) -> str:
    """Return a KML document string with the provided placemarks."""
    inner = "\n".join(placemarks)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2">\n'
        "  <Document>\n"
        f"    <name>{name}</name>\n"
        f"{inner}\n"
        "  </Document>\n"
        "</kml>"
    )


def _kml_point_placemark(name: str, lat: float, lon: float) -> str:
    """Return a KML placemark for a single point."""
    return (
        "    <Placemark>\n"
        f"      <name>{name}</name>\n"
        "      <Point>\n"
        f"        <coordinates>{lon},{lat},0</coordinates>\n"
        "      </Point>\n"
        "    </Placemark>"
    )


def _kml_bbox_placemark(name: str, bbox: List[float]) -> str:
    """Return a KML placemark for a bounding box polygon."""
    min_lat, min_lon, max_lat, max_lon = bbox
    coords = " ".join(
        [
            f"{min_lon},{min_lat},0",
            f"{min_lon},{max_lat},0",
            f"{max_lon},{max_lat},0",
            f"{max_lon},{min_lat},0",
            f"{min_lon},{min_lat},0",
        ]
    )
    return (
        "    <Placemark>\n"
        f"      <name>{name}</name>\n"
        "      <Polygon>\n"
        "        <outerBoundaryIs>\n"
        "          <LinearRing>\n"
        f"            <coordinates>{coords}</coordinates>\n"
        "          </LinearRing>\n"
        "        </outerBoundaryIs>\n"
        "      </Polygon>\n"
        "    </Placemark>"
    )


def _kml_data_uri(kml: str) -> str:
    """Return a data URI containing KML content."""
    encoded = url_quote(kml)
    return f"data:application/vnd.google-earth.kml+xml,{encoded}"


def parse_flmd_file(content: str) -> Dict[str, str]:
    """Parse an FLMD (File Level Metadata) file and return a mapping of filename -> description.

    Examples:
        >>> parse_flmd_file("filename,file_description\\nfile1.csv,Soil moisture\\n")
        {'file1.csv': 'Soil moisture'}

    Args:
        content: The FLMD file content as a string

    Returns:
        Dictionary mapping filename to file description
    """
    if not isinstance(content, str):
        raise ValueError("Invalid FLMD CSV content: content must be a string")

    file_descriptions = {}
    try:
        reader = csv.DictReader(StringIO(content))
        if not reader.fieldnames:
            return file_descriptions

        # Find the columns for file name and description (case insensitive)
        filename_col = None
        description_col = None

        for field in reader.fieldnames:
            norm_field = _norm_header_key(field)
            if norm_field in ["filename", "file_name", "name"]:
                filename_col = field
            elif norm_field in ["filedescription", "file_description", "description"]:
                description_col = field

        if not filename_col or not description_col:
            return file_descriptions

        # Parse the rows
        for row in reader:
            filename = sanitize_tsv_field(row.get(filename_col, ""))
            description = sanitize_tsv_field(row.get(description_col, ""))

            if filename and description:
                file_descriptions[filename] = description

    except Exception as exc:
        raise ValueError(f"Invalid FLMD CSV content: {exc}") from exc

    return file_descriptions


class ESSDiveClient:
    """Client for interacting with the ESS-DIVE Dataset API."""

    BASE_URL = "https://api.ess-dive.lbl.gov"

    def __init__(self, api_token: Optional[str] = None):
        """
        Initialize the ESS-DIVE API client.

        Args:
            api_token: Optional API token for authenticated requests
        """
        self.api_token = _normalize_api_token(api_token)
        self.headers = {}
        if self.api_token:
            self.headers["Authorization"] = f"Bearer {self.api_token}"

    def _get_headers(self) -> Dict[str, str]:
        """Get headers for API requests."""
        return self.headers

    def _package_url(self, identifier: str, suffix: str = "") -> str:
        """Build a package endpoint URL for a dataset identifier.

        The API finds a DOI only in its doi:10.xxxx/... form, so DOIs written
        any other way are converted first. ESS-DIVE IDs pass through unchanged.
        """
        if _looks_like_doi_identifier(identifier):
            identifier = _normalize_doi(identifier)
        encoded_identifier = quote(identifier, safe="")
        return f"{self.BASE_URL}/packages/{encoded_identifier}{suffix}"

    async def _get_json(self, url: str) -> Dict[str, Any]:
        """Fetch a JSON response from the ESS-DIVE API."""
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers=self._get_headers())
            response.raise_for_status()
            return response.json()

    async def search_datasets(
        self,
        row_start: Optional[int] = None,
        page_size: Optional[int] = None,
        cursor: Optional[str] = None,
        is_public: Optional[bool] = None,
        creator: Optional[str] = None,
        provider_name: Optional[str] = None,
        text: Optional[str] = None,
        date_published: Optional[str] = None,
        begin_date: Optional[str] = None,
        end_date: Optional[str] = None,
        keywords: Optional[List[str]] = None,
        sort: Optional[str] = None,
        bbox: Optional[Union[str, List[float]]] = None,
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        radius: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Search for datasets using the ESS-DIVE API.

        Args:
            row_start: Legacy row number to start on (for pagination)
            page_size: Number of results per page (max 100)
            cursor: Opaque cursor for follow-up pages of search results
            is_public: If True, only return public packages
            creator: Filter by dataset creator
            provider_name: Filter by dataset project/provider
            text: Full-text search across metadata fields; see _normalize_search_text
            date_published: Filter by publication date
            begin_date: Filter by temporal coverage window start date
            end_date: Filter by temporal coverage window end date
            keywords: Search for datasets with specific keywords
            sort: Sort order such as "name:asc" or "dateUploaded:desc,authorLastName:asc"
            bbox: Bounding box filter as "min_lat,min_lon,max_lat,max_lon" or [min_lat, min_lon, max_lat, max_lon]
            lat: Latitude for point-based nearby search
            lon: Longitude for point-based nearby search
            radius: Search radius in meters for point-based nearby search

        Returns:
            API response containing search results

        Examples:
            await client.search_datasets(text="soil carbon", page_size=5, is_public=True)
            await client.search_datasets(provider_name="NGEE Arctic", row_start=1, page_size=10)
            await client.search_datasets(text="soil carbon", cursor="opaque-cursor")
            await client.search_datasets(begin_date="2020", end_date="2021-06")
            await client.search_datasets(text="soil carbon", sort="name:asc")
            await client.search_datasets(bbox=[34.0, -119.0, 35.0, -117.0])
        """
        params: Dict[str, Any] = {}
        effective_row_start = 1 if row_start is None else row_start
        effective_page_size = 25 if page_size is None else page_size
        applied_text = _normalize_search_text(text) if text else None
        normalized_bbox = _validate_dataset_search_spatial_params(
            bbox=bbox,
            lat=lat,
            lon=lon,
            radius=radius,
        )

        # Cursor pagination supersedes legacy rowStart pagination.
        if cursor:
            params["cursor"] = cursor
            if page_size is not None:
                params["pageSize"] = page_size
        else:
            params["rowStart"] = effective_row_start
            params["pageSize"] = effective_page_size

        # Add optional parameters if provided
        if is_public is not None:
            params["isPublic"] = str(is_public).lower()
        if creator:
            params["creator"] = creator
        if provider_name:
            params["providerName"] = _quote_exact_search_phrase(provider_name)
        if applied_text:
            params["text"] = applied_text
        if date_published:
            params["datePublished"] = date_published
        if begin_date:
            params["beginDate"] = begin_date
        if end_date:
            params["endDate"] = end_date
        if keywords:
            params["keywords"] = keywords
        if sort:
            params["sort"] = sort
        if normalized_bbox:
            params["bbox"] = normalized_bbox
        if lat is not None:
            params["lat"] = lat
        if lon is not None:
            params["lon"] = lon
        if radius is not None:
            params["radius"] = radius

        url = f"{self.BASE_URL}/packages"
        LOGGER.debug("ESS-DIVE search request url=%s params=%s", url, params)

        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.get(url, params=params, headers=self._get_headers())
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                if _is_essdive_empty_search_response(response):
                    LOGGER.debug(
                        "ESS-DIVE search returned 404 with no matching datasets; "
                        "converting to an empty result set"
                    )
                    empty_result = _empty_dataset_search_result(
                        row_start=None if cursor else effective_row_start,
                        page_size=page_size if cursor else effective_page_size,
                        cursor=cursor,
                        is_public=is_public,
                        creator=creator,
                        provider_name=provider_name,
                        text=applied_text,
                        date_published=date_published,
                        begin_date=begin_date,
                        end_date=end_date,
                        keywords=keywords,
                        sort=sort,
                        bbox=normalized_bbox,
                        lat=lat,
                        lon=lon,
                        radius=radius,
                    )
                    return _record_applied_text(empty_result, text, applied_text)
                raise
            result = response.json()
            LOGGER.debug(
                "ESS-DIVE search response total=%s count=%s",
                result.get("total"),
                len(result.get("result", [])) if isinstance(
                    result, dict) else "n/a",
            )
            return _record_applied_text(result, text, applied_text)

    async def get_dataset(self, identifier: str) -> Dict[str, Any]:
        """
        Get detailed information about a specific dataset.

        Args:
            identifier: The ESS-DIVE unique identifier

        Returns:
            API response containing dataset details

        Examples:
            await client.get_dataset("ess-dive-9ea5fe57db73c90-20241024T093714082510")
            await client.get_dataset("doi:10.15485/2453885")
        """
        url = self._package_url(identifier)
        LOGGER.debug("ESS-DIVE get dataset request url=%s", url)

        result = await self._get_json(url)
        LOGGER.debug("ESS-DIVE get dataset response id=%s",
                     result.get("id"))
        return result

    async def get_dataset_versions(
        self,
        identifier: str,
        page_size: Optional[int] = None,
        cursor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        List visible versions of a dataset from newest to oldest.

        Args:
            identifier: The ESS-DIVE unique identifier or DOI
            page_size: Optional number of versions to return (API default: 10, max: 10)
            cursor: Optional opaque cursor from a previous versions response

        Returns:
            API response containing dataset versions and pagination cursors

        Examples:
            await client.get_dataset_versions("doi:10.15485/2453885", page_size=5)
            await client.get_dataset_versions(
                "ess-dive-9ea5fe57db73c90-20241024T093714082510",
                cursor="opaque-cursor",
            )
        """
        params: Dict[str, Any] = {}
        if page_size is not None:
            params["pageSize"] = page_size
        if cursor:
            params["cursor"] = cursor

        url = self._package_url(identifier, "/versions")
        LOGGER.debug(
            "ESS-DIVE get dataset versions request url=%s params=%s", url, params)

        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.get(
                url,
                params=params or None,
                headers=self._get_headers(),
            )
            response.raise_for_status()
            result = response.json()

        LOGGER.debug(
            "ESS-DIVE get dataset versions response total=%s count=%s",
            result.get("total"),
            len(result.get("result", [])) if isinstance(
                result, dict) else "n/a",
        )
        return result

    async def get_dataset_status(self, identifier: str) -> Dict[str, Any]:
        """
        Get the status of a dataset (DOI minting, publication, visibility).

        Args:
            identifier: The ESS-DIVE unique identifier

        Returns:
            API response containing dataset status information

        Examples:
            await client.get_dataset_status("ess-dive-9ea5fe57db73c90-20241024T093714082510")
        """
        url = self._package_url(identifier, "/status")
        LOGGER.debug("ESS-DIVE get dataset status request url=%s", url)

        result = await self._get_json(url)
        LOGGER.debug(
            "ESS-DIVE get dataset status response keys=%s", list(result.keys()))
        return result

    async def get_dataset_permissions(self, identifier: str) -> Dict[str, Any]:
        """
        Get sharing permissions for a dataset.

        Args:
            identifier: The ESS-DIVE unique identifier

        Returns:
            API response containing dataset permissions information

        Examples:
            await client.get_dataset_permissions("ess-dive-9ea5fe57db73c90-20241024T093714082510")
        """
        url = self._package_url(identifier, "/share")
        LOGGER.debug("ESS-DIVE get dataset permissions request url=%s", url)

        result = await self._get_json(url)
        LOGGER.debug(
            "ESS-DIVE get dataset permissions response keys=%s", list(result.keys()))
        return result

    def format_results(
        self, results: Dict[str, Any], format_type: str = "summary"
    ) -> Union[str, Dict[str, Any]]:
        """
        Format search results into a more readable format.

        Args:
            results: The API response to format
            format_type: Type of formatting ('summary', 'detailed', 'raw')

        Returns:
            Formatted results as string or dict
        """
        if format_type == "raw":
            return results

        if "result" not in results:
            return "No results found or invalid response format."

        datasets = results["result"]
        total = results.get("total", 0)
        filtering = results.get("filtering")
        query = results.get("query", {}) if isinstance(
            results.get("query"), dict) else {}
        sort_value = query.get("sort")
        user_note = _format_result_user_note(results.get("user"))

        if filtering:
            native_total = filtering.get("native_total")
            scanned_results = filtering.get("scanned_results")
            if filtering.get("complete", True):
                header = (
                    f"Found {total} datasets after local metadata filtering. "
                    f"Scanned {scanned_results} API results"
                )
                if native_total is not None:
                    header += f" from {native_total} native matches"
                header += ":\n\n"
            else:
                header = (
                    f"Showing {len(datasets)} matches from a partial scan after "
                    f"local metadata filtering. Scanned {scanned_results} API "
                    "results in this request"
                )
                if native_total is not None:
                    header += f" of {native_total} native matches"
                header += ", so the total number of matches is not known:\n\n"
        else:
            header = f"Found {total} datasets. Showing {len(datasets)} results:\n\n"

        applied_text = results.get("appliedText")
        if applied_text:
            header += f"Search text sent to ESS-DIVE: {applied_text}\n\n"
        if sort_value:
            header += f"Sort: {sort_value}\n\n"
        if user_note:
            header += f"{user_note}\n\n"

        if format_type == "summary":
            summary = header

            for i, dataset in enumerate(datasets, 1):
                ds_data = dataset.get("dataset", {})
                summary += f"{i}. {ds_data.get('name', 'Untitled')}\n"
                summary += f"   ID: {dataset.get('id', 'Unknown')}\n"
                if _should_show_is_public(dataset.get("isPublic"), results.get("user")):
                    summary += f"   isPublic: {dataset.get('isPublic')}\n"
                summary += f"   Published: {ds_data.get('datePublished', 'Unknown')}\n"
                provider_name = _search_result_provider_name(ds_data)
                if provider_name:
                    summary += f"   Provider: {provider_name}\n"
                links = [
                    _markdown_link("View dataset", dataset.get("viewUrl")),
                    _markdown_link("API record", dataset.get("url")),
                    _markdown_link("Previous version", dataset.get("previous")),
                    _markdown_link("Next version", dataset.get("next")),
                ]
                links = [link for link in links if link]
                if links:
                    summary += f"   Links: {' | '.join(links)}\n"
                if i < len(datasets):
                    summary += "\n"

            summary += _pagination_tool_note(
                results,
                next_tool="next-search-page",
                previous_tool="previous-search-page",
            )
            return summary

        elif format_type == "detailed":
            detailed = header

            for i, dataset in enumerate(datasets, 1):
                ds_data = dataset.get("dataset", {})
                detailed += f"{i}. {ds_data.get('name', 'Untitled')}\n"
                detailed += f"   ID: {dataset.get('id', 'Unknown')}\n"
                if _should_show_is_public(dataset.get("isPublic"), results.get("user")):
                    detailed += f"   isPublic: {dataset.get('isPublic')}\n"
                if dataset.get("dateUploaded"):
                    detailed += f"   dateUploaded: {dataset.get('dateUploaded')}\n"
                if dataset.get("dateModified"):
                    detailed += f"   dateModified: {dataset.get('dateModified')}\n"
                detailed += f"   Published: {ds_data.get('datePublished', 'Unknown')}\n"
                links = [
                    _markdown_link("View dataset", dataset.get("viewUrl")),
                    _markdown_link("API record", dataset.get("url")),
                    _markdown_link("Previous version", dataset.get("previous")),
                    _markdown_link("Next version", dataset.get("next")),
                ]
                links = [link for link in links if link]
                if links:
                    detailed += f"   Links: {' | '.join(links)}\n"

                # Add description if available
                description = ds_data.get("description", "")
                if isinstance(description, list):
                    description = " ".join(description)
                if description:
                    detailed += f"   Description: {description[:300]}{'...' if len(description) > 300 else ''}\n"

                # Add keywords if available
                keywords = ds_data.get("keywords", [])
                if keywords:
                    if isinstance(keywords, str):
                        keywords = [keywords]
                    detailed += f"   Keywords: {', '.join(keywords)}\n"

                alternate_names = _as_string_list(ds_data.get("alternateName"))
                if alternate_names:
                    detailed += f"   Alternate Names: {', '.join(alternate_names)}\n"

                temporal_coverage = _summarize_temporal_coverage(
                    ds_data.get("temporalCoverage")
                )
                if temporal_coverage:
                    detailed += f"   Temporal Coverage: {temporal_coverage}\n"

                spatial_coverage = _summarize_spatial_coverage(
                    ds_data.get("spatialCoverage")
                )
                if spatial_coverage:
                    detailed += (
                        f"   Spatial Coverage: {'; '.join(spatial_coverage[:2])}\n"
                    )

                variables = _as_string_list(ds_data.get("variableMeasured"))
                if variables:
                    detailed += f"   Variables Measured: {', '.join(variables[:6])}\n"

                techniques = _as_string_list(
                    ds_data.get("measurementTechnique"))
                if techniques:
                    detailed += (
                        f"   Measurement Techniques: "
                        f"{'; '.join(_truncate_text(item, 160) for item in techniques[:2])}\n"
                    )

                funders = []
                for funder in _as_list(ds_data.get("funder")):
                    if isinstance(funder, dict):
                        funders.extend(_as_string_list(funder.get("name")))
                    else:
                        funders.extend(_as_string_list(funder))
                if funders:
                    detailed += f"   Funders: {', '.join(funders)}\n"

                license_value = ds_data.get("license")
                if license_value:
                    detailed += f"   License: {license_value}\n"

                provider_name = _search_result_provider_name(ds_data)
                if provider_name:
                    detailed += f"   Provider: {provider_name}\n"
                else:
                    providers = _summarize_provider(ds_data.get("provider"))
                    if providers:
                        detailed += f"   Provider: {'; '.join(providers)}\n"

                awards = _as_string_list(ds_data.get("award"))
                if awards:
                    detailed += f"   Award: {', '.join(awards)}\n"

                citation = dataset.get("citation")
                if citation:
                    detailed += f"   citation: {citation}\n"

                if i < len(datasets):
                    detailed += "\n"

            detailed += _pagination_tool_note(
                results,
                next_tool="next-search-page",
                previous_tool="previous-search-page",
            )
            return detailed

        return results

    def format_dataset(
        self, result: Dict[str, Any], format_type: str = "detailed"
    ) -> Union[str, Dict[str, Any]]:
        """
        Format a single dataset record into a readable summary.

        Args:
            result: The API response from GET /packages/{identifier}
            format_type: Type of formatting ('summary', 'detailed', 'raw')

        Returns:
            Formatted dataset metadata as string or dict
        """
        if format_type == "raw":
            return result

        dataset = result.get("dataset")
        if not isinstance(dataset, dict):
            return "No dataset found or invalid response format."

        name = dataset.get("name", "Untitled")
        description = dataset.get("description", "")
        if isinstance(description, list):
            description = " ".join(description)

        doi = dataset.get("@id") or dataset.get("doi")
        content = f"# {name}\n\n"
        content += f"**id**: {result.get('id', 'Unknown')}\n"
        if doi:
            content += f"**doi**: {doi}\n"
        links = [
            _markdown_link("View dataset", result.get("viewUrl")),
            _markdown_link("API record", result.get("url")),
            _markdown_link("Previous version", result.get("previous")),
            _markdown_link("Next version", result.get("next")),
        ]
        links = [link for link in links if link]
        if links:
            content += f"**links**: {' | '.join(links)}\n"
        if result.get("dateUploaded"):
            content += f"**dateUploaded**: {result.get('dateUploaded')}\n"
        if result.get("dateModified"):
            content += f"**dateModified**: {result.get('dateModified')}\n"
        if "isPublic" in result:
            content += f"**isPublic**: {result.get('isPublic')}\n"
        if dataset.get("datePublished"):
            content += f"**datePublished**: {dataset.get('datePublished')}\n"
        if result.get("citation"):
            content += f"**citation**: {result.get('citation')}\n"
        content += "\n"

        if format_type == "summary":
            if description:
                content += f"## Description\n{description}\n"
            return content.rstrip()

        if description:
            content += f"## Description\n{description}\n\n"

        creators = dataset.get("creator", [])
        if not isinstance(creators, list):
            creators = [creators]

        if creators:
            content += "## Creators\n"
            for creator in creators:
                given_name = creator.get("givenName", "")
                family_name = creator.get("familyName", "")
                creator_name = f"{given_name} {family_name}".strip()
                affiliation = creator.get("affiliation", "")

                content += f"- {creator_name}"
                if affiliation:
                    content += f" ({affiliation})"
                content += "\n"
            content += "\n"

        keywords = dataset.get("keywords", [])
        if not isinstance(keywords, list):
            keywords = [keywords]

        if keywords:
            content += "## Keywords\n"
            content += ", ".join(keywords)
            content += "\n\n"

        alternate_names = _as_string_list(dataset.get("alternateName"))
        if alternate_names:
            content += "## Alternate Names / Identifiers\n"
            content += ", ".join(alternate_names)
            content += "\n\n"

        temporal_coverage = _summarize_temporal_coverage(
            dataset.get("temporalCoverage")
        )
        if temporal_coverage:
            content += "## Temporal Coverage\n"
            content += f"{temporal_coverage}\n\n"

        spatial_coverage = _summarize_spatial_coverage(
            dataset.get("spatialCoverage")
        )
        if spatial_coverage:
            content += "## Spatial Coverage\n"
            for location in spatial_coverage:
                content += f"- {location}\n"
            content += "\n"

        variables_measured = _as_string_list(dataset.get("variableMeasured"))
        if variables_measured:
            content += "## Variables Measured\n"
            content += ", ".join(variables_measured)
            content += "\n\n"

        measurement_techniques = _as_string_list(
            dataset.get("measurementTechnique")
        )
        if measurement_techniques:
            content += "## Measurement Techniques\n"
            for technique in measurement_techniques:
                content += f"- {_truncate_text(technique, 500)}\n"
            content += "\n"

        funders = []
        for funder in _as_list(dataset.get("funder")):
            if isinstance(funder, dict):
                funder_name = ", ".join(_organization_search_strings(funder))
                if funder_name:
                    funders.append(funder_name)
            else:
                funders.extend(_as_string_list(funder))
        if funders:
            content += "## Funders\n"
            for funder in funders:
                content += f"- {funder}\n"
            content += "\n"

        editor = dataset.get("editor")
        if isinstance(editor, dict):
            editor_details = _person_search_strings(editor)
            if editor_details:
                content += "## Contact\n"
                content += f"- {', '.join(editor_details)}\n\n"

        license_value = dataset.get("license")
        if license_value:
            content += "## License\n"
            content += f"{license_value}\n\n"

        providers = _summarize_provider(dataset.get("provider"))
        if not providers:
            provider_name = _search_result_provider_name(dataset)
            if provider_name:
                providers = [provider_name]
        if providers:
            content += "## Provider\n"
            for provider in providers:
                content += f"- {provider}\n"
            content += "\n"

        awards = _as_string_list(dataset.get("award"))
        if awards:
            content += "## Award\n"
            for award in awards:
                content += f"- {award}\n"
            content += "\n"

        distribution = dataset.get("distribution", [])
        if distribution:
            content += "## Data Files\n"
            for file in distribution:
                file_name = file.get("name", "Unknown")
                file_size = file.get("contentSize", 0)
                file_format = file.get("encodingFormat", "Unknown")
                file_url = file.get("contentUrl", "Unknown")
                file_id = file.get("identifier", "Unknown")
                content += (
                    f"- {file_name} ({file_size} KB, {file_format}) "
                    f"URL: {file_url} ID: {file_id}\n"
                )

        return content

    def format_dataset_versions(
        self, results: Dict[str, Any], format_type: str = "summary"
    ) -> Union[str, Dict[str, Any]]:
        """
        Format dataset version history into a readable summary.

        Args:
            results: The API response to format
            format_type: Type of formatting ('summary', 'detailed', 'raw')

        Returns:
            Formatted version history as string or dict
        """
        if format_type == "raw":
            return results

        if "result" not in results:
            return "No version history found or invalid response format."

        versions = results["result"]
        total = results.get("total", 0)
        user_note = _format_result_user_note(results.get("user"))
        header = (
            f"Found {total} visible dataset versions. "
            f"Showing {len(versions)} results from newest to oldest:\n"
        )
        if user_note:
            header += f"{user_note}\n"

        if format_type == "summary":
            summary = f"{header}\n"

            for i, version in enumerate(versions, 1):
                dataset = version.get("dataset", {})
                doi = dataset.get("@id") or dataset.get("doi")
                summary += f"{i}. {dataset.get('name', 'Untitled')}\n"
                summary += f"   ID: {version.get('id', 'Unknown')}\n"
                if doi:
                    summary += f"   DOI: {doi}\n"
                if _should_show_is_public(version.get("isPublic"), results.get("user")):
                    summary += f"   isPublic: {version.get('isPublic')}\n"
                summary += f"   dateUploaded: {version.get('dateUploaded', 'Unknown')}\n"
                summary += f"   Published: {dataset.get('datePublished', 'Unknown')}\n"
                links = [
                    _markdown_link("View dataset", version.get("viewUrl")),
                    _markdown_link("API record", version.get("url")),
                    _markdown_link("Previous version", version.get("previous")),
                    _markdown_link("Next version", version.get("next")),
                ]
                links = [link for link in links if link]
                if links:
                    summary += f"   Links: {' | '.join(links)}\n"
                if i < len(versions):
                    summary += "\n"

            summary += _pagination_tool_note(
                results,
                next_tool="next-dataset-versions-page",
                previous_tool="previous-dataset-versions-page",
            )
            return summary

        if format_type == "detailed":
            detailed = f"{header}\n"

            for i, version in enumerate(versions, 1):
                dataset = version.get("dataset", {})
                doi = dataset.get("@id") or dataset.get("doi")
                detailed += f"{i}. {dataset.get('name', 'Untitled')}\n"
                detailed += f"   ID: {version.get('id', 'Unknown')}\n"
                if doi:
                    detailed += f"   DOI: {doi}\n"
                detailed += f"   dateUploaded: {version.get('dateUploaded', 'Unknown')}\n"
                detailed += f"   dateModified: {version.get('dateModified', 'Unknown')}\n"
                detailed += f"   Published: {dataset.get('datePublished', 'Unknown')}\n"
                if _should_show_is_public(version.get("isPublic"), results.get("user")):
                    detailed += f"   isPublic: {version.get('isPublic', 'Unknown')}\n"
                links = [
                    _markdown_link("View dataset", version.get("viewUrl")),
                    _markdown_link("API record", version.get("url")),
                    _markdown_link("Previous version", version.get("previous")),
                    _markdown_link("Next version", version.get("next")),
                ]
                links = [link for link in links if link]
                if links:
                    detailed += f"   Links: {' | '.join(links)}\n"

                description = dataset.get("description", "")
                if isinstance(description, list):
                    description = " ".join(description)
                if description:
                    detailed += (
                        f"   Description: {description[:300]}"
                        f"{'...' if len(description) > 300 else ''}\n"
                    )

                citation = version.get("citation")
                if citation:
                    detailed += f"   citation: {citation}\n"

                if version.get("next"):
                    detailed += f"   Newer Version URL: {version['next']}\n"
                if version.get("previous"):
                    detailed += f"   Older Version URL: {version['previous']}\n"

                if i < len(versions):
                    detailed += "\n"

            detailed += _pagination_tool_note(
                results,
                next_tool="next-dataset-versions-page",
                previous_tool="previous-dataset-versions-page",
            )
            return detailed

        return results


# Helper functions for identifier conversion
def _normalize_doi(identifier: str) -> str:
    """Normalize a DOI to the standard format (doi:10.xxxx/...).

    Args:
        identifier: A DOI in any common format

    Returns:
        Normalized DOI in the format doi:10.xxxx/...

    Examples:
        >>> _normalize_doi("10.15485/2453885")
        'doi:10.15485/2453885'
        >>> _normalize_doi("https://doi.org/10.15485/2453885")
        'doi:10.15485/2453885'
    """
    identifier = identifier.strip()
    lowered = identifier.lower()

    # Remove common DOI URL prefixes
    for prefix in DOI_URL_PREFIXES:
        if lowered.startswith(prefix):
            identifier = identifier[len(prefix):]
            break

    # Add doi: prefix if not present
    if identifier.lower().startswith("doi:"):
        identifier = f"doi:{identifier[4:]}"
    else:
        identifier = f"doi:{identifier}"

    return identifier


def doi_to_essdive_id(doi: str, api_token: Optional[str] = None) -> str:
    """Convert a DOI to an ESS-DIVE dataset ID by querying the ESS-DIVE API.

    Args:
        doi: A DOI in any common format (with or without doi: prefix or URLs)
        api_token: Optional API token for authenticated requests

    Returns:
        The ESS-DIVE dataset ID

    Examples:
        >>> doi_to_essdive_id("10.15485/2453885", api_token="TOKEN")
        'ess-dive-...'

    Raises:
        ValueError: If the DOI is not found or API call fails
    """
    # Normalize the DOI
    normalized_doi = _normalize_doi(doi)
    LOGGER.debug(
        "Converting DOI to ESS-DIVE ID doi=%s normalized=%s", doi, normalized_doi)

    # Create client and fetch dataset metadata
    client = ESSDiveClient(api_token=api_token)

    try:
        result = _run_in_new_event_loop(client.get_dataset(normalized_doi))
        essdive_id = result.get("id")
        if not essdive_id:
            raise ValueError(
                f"No dataset ID found in response for DOI: {doi}")
        return essdive_id
    except Exception as e:
        raise ValueError(
            f"Failed to convert DOI {doi} to ESS-DIVE ID: {str(e)}") from e


def essdive_id_to_doi(essdive_id: str, api_token: Optional[str] = None) -> str:
    """Convert an ESS-DIVE dataset ID to a DOI by querying the ESS-DIVE API.

    Args:
        essdive_id: An ESS-DIVE dataset identifier
        api_token: Optional API token for authenticated requests

    Returns:
        The DOI in the format doi:10.xxxx/...

    Examples:
        >>> essdive_id_to_doi("ess-dive-9ea5fe57db73c90-20241024T093714082510", api_token="TOKEN")
        'doi:10.15485/2453885'

    Raises:
        ValueError: If the ESS-DIVE ID is not found or API call fails
    """
    client = ESSDiveClient(api_token=api_token)
    LOGGER.debug("Converting ESS-DIVE ID to DOI essdive_id=%s", essdive_id)

    try:
        result = _run_in_new_event_loop(client.get_dataset(essdive_id))
        dataset_meta = result.get("dataset", {})
        # ESS-DIVE currently returns DOI in dataset["@id"]; keep "doi" as fallback.
        doi = dataset_meta.get("@id") or dataset_meta.get("doi")
        if not doi:
            raise ValueError(
                f"No DOI found in metadata for ESS-DIVE ID: {essdive_id}")
        # Normalize the DOI
        return _normalize_doi(doi)
    except Exception as e:
        raise ValueError(
            f"Failed to convert ESS-DIVE ID {essdive_id} to DOI: {str(e)}") from e


# ESS-DeepDive API functions
ESS_DEEPDIVE_BASE_URL = "https://fusion.ess-dive.lbl.gov/api/v1/deepdive"
DEEPDIVE_MAX_PAGE_SIZE = 100


def search_ess_deepdive(
    field_name: Optional[str] = None,
    field_definition: Optional[str] = None,
    field_value_text: Optional[str] = None,
    field_value_numeric: Optional[Union[int, float]] = None,
    field_value_date: Optional[str] = None,
    record_count_min: Optional[int] = None,
    record_count_max: Optional[int] = None,
    doi: Optional[List[str]] = None,
    row_start: int = 1,
    page_size: int = 25,
) -> Dict[str, Any]:
    """
    Search the ESS-DeepDive fusion database for data fields and values.

    Args:
        field_name: Search for a specific field name (max 100 chars)
        field_definition: Search field definitions (max 100 chars)
        field_value_text: Search for text field values (case insensitive)
        field_value_numeric: Filter by numeric value (between min and max summary values)
        field_value_date: Filter by date value (yyyy-mm-dd or yyyy-mm-ddTHH:MM:SS)
        record_count_min: Filter by minimum record count
        record_count_max: Filter by maximum record count
        doi: Filter by one or more DOIs (up to 100)
        row_start: The starting row for pagination (default: 1)
        page_size: Number of results per page (max: 100, default: 25)

    Returns:
        API response containing search results with field metadata

    Examples:
        >>> search_ess_deepdive(field_name="temperature", record_count_min=100)
        {...}
    """
    params: Dict[str, Any] = {
        "rowStart": row_start,
        "pageSize": min(page_size, DEEPDIVE_MAX_PAGE_SIZE),
    }

    if field_name:
        params["fieldName"] = field_name
    if field_definition:
        params["fieldDefinition"] = field_definition
    if field_value_text:
        params["fieldValueText"] = field_value_text
    if field_value_numeric is not None:
        params["fieldValueNumeric"] = field_value_numeric
    if field_value_date:
        params["fieldValueDate"] = field_value_date
    if record_count_min is not None:
        params["recordCountMin"] = record_count_min
    if record_count_max is not None:
        params["recordCountMax"] = record_count_max
    if doi:
        # The API matches only the doi: form and returns nothing for the others.
        params["doi"] = [_normalize_doi(item) for item in doi[:100]]

    LOGGER.debug("ESS-DeepDive search request url=%s params=%s",
                 ESS_DEEPDIVE_BASE_URL, params)
    response = requests.get(
        ESS_DEEPDIVE_BASE_URL,
        params=params,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    result = response.json()
    LOGGER.debug(
        "ESS-DeepDive search response pageCount=%s count=%s",
        result.get("pageCount"),
        len(result.get("results", [])) if isinstance(result, dict) else "n/a",
    )
    return result


def _run_deepdive_search(
    search_kwargs: Dict[str, Any],
    *,
    row_start: int,
    page_size: int,
    max_pages: Optional[int],
) -> Dict[str, Any]:
    """Run a DeepDive search over one or more pages and describe what is left.

    The API's `pageCount` is the number of rows on the current page, not the
    number of pages, and it gives no overall total. Its `next` link is set on
    any full page, even the last one, so it means only that more may exist.
    """
    rows_per_page = min(page_size, DEEPDIVE_MAX_PAGE_SIZE)

    if not max_pages or max_pages <= 1:
        result = search_ess_deepdive(
            **search_kwargs, row_start=row_start, page_size=page_size
        )
        if result.get("next"):
            result["pagination_info"] = {
                "page_size": rows_per_page,
                "results_on_page": len(result.get("results", [])),
                "next_row_start": row_start + rows_per_page,
                "note": (
                    "More results may be available. Use max_pages to fetch "
                    "several pages, or row_start to continue."
                ),
            }
        return result

    all_results: List[Dict[str, Any]] = []
    current_row = row_start
    pages_fetched = 0
    more_available = True

    while more_available and pages_fetched < max_pages:
        LOGGER.debug(
            "search-ess-deepdive pagination loop page_index=%s current_row=%s",
            pages_fetched + 1,
            current_row,
        )
        result = search_ess_deepdive(
            **search_kwargs, row_start=current_row, page_size=page_size
        )
        page_results = result.get("results", [])
        if not page_results:
            more_available = False
            break
        all_results.extend(page_results)
        pages_fetched += 1
        more_available = bool(result.get("next"))
        current_row += rows_per_page

    collected: Dict[str, Any] = {
        "results": all_results,
        "total_results_fetched": len(all_results),
        "pages_fetched": pages_fetched,
    }
    if more_available:
        collected["next_row_start"] = current_row
        collected["note"] = (
            f"Fetched {pages_fetched} pages and more results may be available. "
            "Raise max_pages or use next_row_start as row_start to continue."
        )
    else:
        collected["note"] = f"Fetched all remaining results in {pages_fetched} pages."
    return collected


def get_ess_deepdive_dataset(doi: str, file_path: str) -> Dict[str, Any]:
    """
    Get detailed field information for a specific dataset file in ESS-DeepDive.

    Args:
        doi: The DOI of the dataset, as 10.xxxx/..., doi:10.xxxx/..., or a
            https://doi.org/ link
        file_path: The dataset file path

    Returns:
        API response containing detailed field information

    Examples:
        >>> get_ess_deepdive_dataset("10.15485/2453885", "dataset.zip/data.csv")
        {...}
    """
    # The API accepts only the doi:10.xxxx/... form in the path.
    doi = _normalize_doi(doi)

    # Construct the URL with the doi:file_path format
    url = f"{ESS_DEEPDIVE_BASE_URL}/{doi}:{file_path}"
    LOGGER.debug("ESS-DeepDive dataset request url=%s", url)

    response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    result = response.json()
    LOGGER.debug(
        "ESS-DeepDive dataset response doi=%s fields=%s",
        result.get("doi") if isinstance(result, dict) else "n/a",
        len(result.get("fields", [])) if isinstance(result, dict) else "n/a",
    )
    return result


def get_ess_deepdive_file(doi: str, file_path: str) -> Dict[str, Any]:
    """
    Retrieve detailed information about a specific file from ESS-DeepDive (Get-Dataset-File endpoint).

    This is an alias for get_ess_deepdive_dataset and returns the same information,
    including all field metadata and download URLs for the file.

    Args:
        doi: The DOI of the dataset (with or without 'doi:' prefix)
        file_path: The file path within the dataset

    Returns:
        API response containing file information, fields, and download metadata

    Examples:
        >>> get_ess_deepdive_file("doi:10.15485/2453885", "dataset.zip/data.csv")
        {...}
    """
    return get_ess_deepdive_dataset(doi, file_path)


def _summarize_essdeepdive_file_response(result: Dict[str, Any]) -> Dict[str, Any]:
    """Build a normalized summary view for ESS-DeepDive file responses."""
    summary = {
        "doi": result.get("doi"),
        # Current API uses data_file; keep legacy key fallback.
        "file_name": result.get("data_file") or result.get("file_name"),
        # Current API commonly returns data_file; keep explicit file_path fallback.
        "file_path": result.get("file_path") or result.get("data_file"),
    }

    fields = result.get("fields")
    if isinstance(fields, list):
        summary["total_fields"] = len(fields)
        # Current API uses field_name; keep the older fieldName as a fallback.
        summary["field_names"] = [
            f.get("field_name") or f.get("fieldName") for f in fields
        ]

    download = result.get("data_download")
    if isinstance(download, dict):
        summary["download_info"] = {
            # The API reports contentSize in kilobytes, not bytes.
            "content_size_kb": download.get("contentSize"),
            "encoding_format": download.get("encodingFormat")
            or download.get("encoding_format"),
            "content_url": download.get("contentUrl")
            or download.get("contentURL"),
        }

    return summary


def get_api_key(
    api_key: Optional[str] = None, token_file: Optional[str] = None
) -> Optional[str]:
    """
    Get an optional ESS-DIVE API token from a parameter, token file, or environment.

    Args:
        api_key: Optional API key provided directly.
        token_file: Optional path to a file containing the API key.

    Returns:
        The API key string, or None when no token is configured.
    """
    api_key = _normalize_api_token(api_key)

    if api_key is None and token_file:
        try:
            with open(token_file, "r", encoding="utf-8") as handle:
                api_key = _normalize_api_token(handle.read())
        except OSError as exc:
            raise ValueError(
                f"Could not read ESS-DIVE token file: {token_file}"
            ) from exc

    if not api_key:
        api_key = _normalize_api_token(os.getenv("ESSDIVE_API_TOKEN"))

    return api_key


def _resolve_startup_api_token(
    api_key: Optional[str] = None,
    token_file: Optional[str] = None,
) -> Optional[str]:
    """Resolve startup auth config, falling back to anonymous mode on file errors."""
    try:
        return get_api_key(api_key, token_file=token_file)
    except ValueError as exc:
        LOGGER.warning(
            "%s Starting without ESS-DIVE auth; public dataset reads will still work.",
            exc,
        )
        return None


def main():
    """Main entry point for the MCP server."""
    global _SINGLE_CLIENT_SESSION_KEY, _TRUST_TRANSPORT_SESSION_ID

    parser = _build_arg_parser()
    args = parser.parse_args()
    runtime_config = _resolve_runtime_config(args)
    _SINGLE_CLIENT_SESSION_KEY = (
        "stdio" if runtime_config.transport == "stdio" else None
    )
    # Stateless mode makes the transport pass the session id through without
    # checking it, leaving a header the caller picks as the state partition key.
    _TRUST_TRANSPORT_SESSION_ID = not runtime_config.stateless_http

    verbose_mode = args.verbose or _is_truthy(os.getenv("ESSDIVE_MCP_VERBOSE"))
    _configure_logging(verbose_mode)

    api_token = _resolve_startup_api_token(args.token, token_file=args.token_file)

    LOGGER.info(
        "Starting ESS-DIVE MCP server (transport=%s, verbose=%s, authenticated=%s)",
        runtime_config.transport,
        verbose_mode,
        bool(api_token),
    )
    if runtime_config.transport != "stdio":
        LOGGER.info(
            "HTTP transport settings host=%s port=%s path=%s stateless_http=%s json_response=%s",
            runtime_config.host,
            runtime_config.port,
            runtime_config.path,
            runtime_config.stateless_http,
            runtime_config.json_response,
        )

    # Create a client for the ESS-DIVE API with the provided token
    client = ESSDiveClient(api_token=api_token)
    pagination_store = PaginationStateStore()

    # stdio and streamable HTTP enter the lifespan once for the whole process,
    # but SSE enters it again per client connection. Refcount it so a single
    # client hanging up neither wipes state its peers still own nor leaves a
    # second pruning task running behind it.
    live_connections = 0
    cleanup_task: Optional[asyncio.Task] = None

    @asynccontextmanager
    async def server_lifespan(_: MCPServer):
        nonlocal live_connections, cleanup_task

        if live_connections == 0:
            cleanup_task = asyncio.create_task(
                _run_pagination_state_cleanup(pagination_store)
            )
        live_connections += 1
        try:
            yield {}
        finally:
            live_connections -= 1
            if live_connections == 0 and cleanup_task is not None:
                cleanup_task.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup_task
                cleanup_task = None
                pagination_store.clear_all()

    # Create the MCP server
    server = MCPServer("essdive_mcp", version=__version__, lifespan=server_lifespan)

    def register_tool(
        name: str, annotations: ToolAnnotations = EXTERNAL_READ_ONLY
    ) -> Callable[[Callable], Callable]:
        """Register a tool whose cleaned docstring is its client-facing description.

        The MCP library sends a raw __doc__, which keeps source indentation on
        Python versions before 3.13.
        """

        def decorate(fn: Callable) -> Callable:
            return server.tool(
                name=name,
                description=inspect.getdoc(fn),
                annotations=annotations,
            )(fn)

        return decorate

    # Register tool functions
    @server.tool(
        name="search-datasets",
        description=SEARCH_DATASETS_DESCRIPTION,
        annotations=EXTERNAL_READ_ONLY,
    )
    async def search_datasets(
        query: SearchQueryParam = None,
        creator: SearchCreatorParam = None,
        provider_name: SearchProviderParam = None,
        date_published: SearchDatePublishedParam = None,
        begin_date: SearchBeginDateParam = None,
        end_date: SearchEndDateParam = None,
        keywords: SearchKeywordsParam = None,
        sort: SearchSortParam = None,
        bbox: Annotated[Optional[Union[str, List[float]]], Field(description=(
            "Bounding box in LATITUDE-FIRST order: "
            "'min_lat,min_lon,max_lat,max_lon' or the same as a list. This is "
            "not GeoJSON order. Boxes cannot cross the 180 degree meridian; "
            "search each side separately."
        ))] = None,
        lat: Annotated[Optional[float], Field(description=(
            "Latitude for a point search. Requires lon and radius."
        ))] = None,
        lon: Annotated[Optional[float], Field(description=(
            "Longitude for a point search. Requires lat and radius."
        ))] = None,
        radius: Annotated[Optional[float], Field(description=(
            "Point search radius in METERS, not kilometers: 100 km is 100000."
        ))] = None,
        creator_affiliation: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"Creator affiliation text. {LOCAL_FILTER_NOTE}"
        )] = None,
        variable_measured: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"variableMeasured values. {LOCAL_FILTER_NOTE}"
        )] = None,
        measurement_technique: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"measurementTechnique text. {LOCAL_FILTER_NOTE}"
        )] = None,
        funder: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"Funder names or IDs. {LOCAL_FILTER_NOTE}"
        )] = None,
        license: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"Dataset license text or URL. {LOCAL_FILTER_NOTE}"
        )] = None,
        alternate_name: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"alternateName values. {LOCAL_FILTER_NOTE}"
        )] = None,
        editor: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"Dataset contact/editor metadata. {LOCAL_FILTER_NOTE}"
        )] = None,
        file_format: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"File encodingFormat values. {LOCAL_FILTER_NOTE}"
        )] = None,
        file_name: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"File names. {LOCAL_FILTER_NOTE}"
        )] = None,
        file_url: Annotated[Optional[Union[str, List[str]]], Field(
            description=f"File content URLs. {LOCAL_FILTER_NOTE}"
        )] = None,
        cursor: Annotated[Optional[str], Field(description=(
            "Opaque cursor for a follow-up page. Prefer next-search-page."
        ))] = None,
        row_start: SearchRowStartParam = None,
        page_size: Annotated[Optional[int], Field(description=(
            "Results per page, maximum 100. Omit on cursor follow-ups unless "
            "it matches the cursor."
        ))] = None,
        format: ResultFormatParam = "summary",
        ctx: Context = None,
    ) -> str:
        """Search for datasets; clients see SEARCH_DATASETS_DESCRIPTION instead."""
        LOGGER.debug(
            "Tool search-datasets called query=%r creator=%r provider_name=%r begin_date=%r end_date=%r sort=%r cursor=%r bbox=%r lat=%r lon=%r radius=%r local_filters=%r row_start=%s page_size=%s format=%s",
            query,
            creator,
            provider_name,
            begin_date,
            end_date,
            sort,
            cursor,
            bbox,
            lat,
            lon,
            radius,
            {
                "creator_affiliation": creator_affiliation,
                "variable_measured": variable_measured,
                "measurement_technique": measurement_technique,
                "funder": funder,
                "license": license,
                "alternate_name": alternate_name,
                "editor": editor,
                "file_format": file_format,
                "file_name": file_name,
                "file_url": file_url,
            },
            row_start,
            page_size,
            format,
        )
        try:
            # Convert keywords to list if it's a string
            keywords_list = None
            if keywords:
                if isinstance(keywords, str):
                    keywords_list = [keywords]
                else:
                    keywords_list = keywords

            local_filters = {
                "creator_affiliation": _normalize_local_filter_values(creator_affiliation),
                "variable_measured": _normalize_local_filter_values(variable_measured),
                "measurement_technique": _normalize_local_filter_values(measurement_technique),
                "funder": _normalize_local_filter_values(funder),
                "license": _normalize_local_filter_values(license),
                "alternate_name": _normalize_local_filter_values(alternate_name),
                "editor": _normalize_local_filter_values(editor),
                "file_format": _normalize_local_filter_values(file_format),
                "file_name": _normalize_local_filter_values(file_name),
                "file_url": _normalize_local_filter_values(file_url),
            }

            # If query is provided but no specific text search parameter,
            # use query as the text search string.
            text = query if query else None

            search_kwargs = {
                "row_start": row_start,
                "page_size": page_size,
                "cursor": cursor,
                "is_public": _default_dataset_search_is_public(client.api_token),
                "creator": creator,
                "provider_name": provider_name,
                "text": text,
                "date_published": date_published,
                "begin_date": begin_date,
                "end_date": end_date,
                "keywords": keywords_list,
                "sort": sort,
                "bbox": bbox,
                "lat": lat,
                "lon": lon,
                "radius": radius,
            }
            result = await _execute_dataset_search_request(
                client,
                search_kwargs=search_kwargs,
                local_filters=local_filters,
            )
            handle = pagination_store.new_handle("search")
            pagination_store.save_search(
                session_id=_mcp_context_session_id(ctx),
                state_id=handle,
                search_kwargs=search_kwargs,
                local_filters=local_filters,
                format_type=format,
                result=result,
            )
            result["handle"] = handle

            # Format the results
            formatted = client.format_results(result, format)
            return _render_formatted_output(formatted, format)

        except Exception as exc:
            _raise_tool_error(
                "search-datasets",
                exc,
                verbose=verbose_mode,
                context=_context_without_none(
                    {
                        "query": query,
                        "creator": creator,
                        "provider_name": provider_name,
                        "date_published": date_published,
                        "begin_date": begin_date,
                        "end_date": end_date,
                        "sort": sort,
                        "cursor": cursor,
                        "bbox": bbox,
                        "lat": lat,
                        "lon": lon,
                        "radius": radius,
                        "creator_affiliation": creator_affiliation,
                        "variable_measured": variable_measured,
                        "measurement_technique": measurement_technique,
                        "funder": funder,
                        "license": license,
                        "alternate_name": alternate_name,
                        "editor": editor,
                        "file_format": file_format,
                        "file_name": file_name,
                        "file_url": file_url,
                        "row_start": row_start,
                        "page_size": page_size,
                        "format": format,
                    }
                ),
            )

    @register_tool("next-search-page")
    async def next_search_page(
        handle: SearchHandleParam = None,
        format: FormatOverrideParam = None,
        ctx: Context = None,
    ) -> str:
        """
        Show the next page of a dataset search.

        Use this for user requests like more, next page, continue, or show more
        results after search-datasets; do not repeat the original search. Pass
        the handle from the search result. It reuses that search's filters and
        paging context, so callers do not manage pagination cursors directly.

        Returns:
            Formatted next page of dataset search results
        """
        LOGGER.debug("Tool next-search-page called handle=%r format=%s", handle, format)
        try:
            state_id, search_kwargs, local_filters, format_type = (
                pagination_store.get_search_followup(
                    None if handle else _mcp_context_session_id(ctx),
                    "next",
                    format_override=format,
                    handle=handle,
                )
            )
            result = await _execute_dataset_search_request(
                client,
                search_kwargs=search_kwargs,
                local_filters=local_filters,
            )
            pagination_store.record_search_page(
                state_id, format_type=format_type, result=result
            )
            result["handle"] = state_id
            formatted = client.format_results(result, format_type)
            return _render_formatted_output(formatted, format_type)
        except Exception as exc:
            _raise_tool_error(
                "next-search-page",
                exc,
                verbose=verbose_mode,
                context=_context_without_none({"handle": handle, "format": format}),
            )

    @register_tool("previous-search-page")
    async def previous_search_page(
        handle: SearchHandleParam = None,
        format: FormatOverrideParam = None,
        ctx: Context = None,
    ) -> str:
        """
        Show the previous page of a dataset search.

        Use this when the user asks to go back, previous page, or show earlier
        results from a search. Pass the handle from the search result. It reuses
        that search's filters and paging context, so callers do not manage
        pagination cursors directly.

        Returns:
            Formatted previous page of dataset search results
        """
        LOGGER.debug("Tool previous-search-page called handle=%r format=%s", handle, format)
        try:
            state_id, search_kwargs, local_filters, format_type = (
                pagination_store.get_search_followup(
                    None if handle else _mcp_context_session_id(ctx),
                    "previous",
                    format_override=format,
                    handle=handle,
                )
            )
            result = await _execute_dataset_search_request(
                client,
                search_kwargs=search_kwargs,
                local_filters=local_filters,
            )
            pagination_store.record_search_page(
                state_id, format_type=format_type, result=result
            )
            result["handle"] = state_id
            formatted = client.format_results(result, format_type)
            return _render_formatted_output(formatted, format_type)
        except Exception as exc:
            _raise_tool_error(
                "previous-search-page",
                exc,
                verbose=verbose_mode,
                context=_context_without_none({"handle": handle, "format": format}),
            )

    @register_tool("get-dataset")
    async def get_dataset(id: DatasetIdParam, format: ResultFormatParam = "detailed") -> str:
        """
        Get detailed information about a specific dataset.

        Examples:
            get-dataset with id="ess-dive-9ea5fe57db73c90-20241024T093714082510"
            get-dataset with id="doi:10.15485/2529445" and format="raw"

        Returns:
            Formatted dataset information
        """
        LOGGER.debug("Tool get-dataset called id=%s format=%s", id, format)
        try:
            result = await client.get_dataset(id)
            formatted = client.format_dataset(result, format)
            if format == "raw":
                return json.dumps(formatted, indent=2)
            if isinstance(formatted, dict):
                return json.dumps(formatted, indent=2)
            return str(formatted)

        except Exception as exc:
            _raise_tool_error(
                "get-dataset",
                exc,
                verbose=verbose_mode,
                context=_context_without_none({"id": id, "format": format}),
            )

    @register_tool("generate-data-citation")
    async def generate_data_citation(
        id: Annotated[Optional[str], Field(description=(
            f"Dataset to cite. {DATASET_ID_FORMAT} Ignored if ids, "
            "dataset_metadata, or any search parameter is also given."
        ))] = None,
        ids: Annotated[Optional[List[str]], Field(description=(
            "Dataset IDs or DOIs to cite, in order. Same formats as id."
        ))] = None,
        dataset_metadata: Annotated[
            Optional[Union[Dict[str, Any], List[Dict[str, Any]]]],
            Field(description=(
                "Raw package metadata, search response, or result list, such as "
                "format=\"raw\" output from get-dataset or search-datasets."
            )),
        ] = None,
        query: SearchQueryParam = None,
        creator: SearchCreatorParam = None,
        provider_name: SearchProviderParam = None,
        date_published: SearchDatePublishedParam = None,
        begin_date: SearchBeginDateParam = None,
        end_date: SearchEndDateParam = None,
        keywords: SearchKeywordsParam = None,
        sort: SearchSortParam = None,
        cursor: Annotated[Optional[str], Field(
            description="Opaque cursor for a follow-up page of search results."
        )] = None,
        row_start: SearchRowStartParam = None,
        page_size: Annotated[Optional[int], Field(description=(
            "Number of search results to cite, maximum 100. Giving this alone "
            "runs a search, so do not combine it with id."
        ))] = None,
        access_date: Annotated[Optional[str], Field(description=(
            "Access date in YYYY-MM-DD format. Defaults to today."
        ))] = None,
        access_method: Annotated[str, Field(description=(
            "Phrase that follows \"accessed via\" in the citation."
        ))] = DEFAULT_ESSDIVE_ACCESS_METHOD,
    ) -> str:
        """
        Generate a consistent data citation with MCP/API access details.

        Choose one way to name the datasets. If several are given, the first
        that applies wins, in this order:

        1. `ids`, for multiple identifiers.
        2. `dataset_metadata`, such as raw output from `get-dataset`,
           `search-datasets`, `next-search-page`, or `previous-search-page`,
           which cites all result items.
        3. Search parameters such as `query` or `provider_name`, which cite one
           page of search results. Unlike `search-datasets`, this tool has no
           bbox, point, or metadata post-filters.
        4. `id`, for a single dataset.

        Existing `citation` fields are reused when available; missing
        search-result citations are filled by fetching `/packages/{identifier}`.
        When an identifier is a DOI outside ESS-DIVE, the tool warns and tries
        Crossref.

        Examples:
            generate-data-citation with id="doi:10.15485/3014404"
            generate-data-citation with ids=["doi:10.15485/3014404", "ess-dive-example"]
            generate-data-citation with query="BIONTE" and page_size=10
            generate-data-citation with dataset_metadata=<raw search-datasets output>
            generate-data-citation with id="doi:10.15485/3014404" and access_date="2026-05-06"

        Returns:
            One or more formatted ESS-DIVE data citation strings
        """
        LOGGER.debug(
            "Tool generate-data-citation called id=%s ids_count=%s metadata_provided=%s query=%r cursor=%r page_size=%s access_date=%s",
            id,
            len(ids) if ids is not None else None,
            dataset_metadata is not None,
            query,
            cursor,
            page_size,
            access_date,
        )
        try:
            search_requested = any(
                value is not None
                for value in (
                    query,
                    creator,
                    provider_name,
                    date_published,
                    begin_date,
                    end_date,
                    keywords,
                    sort,
                    cursor,
                    row_start,
                    page_size,
                )
            )

            if ids is not None:
                citations, warnings = await generate_data_citations_for_identifiers(
                    client,
                    ids,
                    dataset_metadata=dataset_metadata,
                    access_date=access_date,
                    access_method=access_method,
                )
                return _format_citations_output(citations, warnings)
            elif dataset_metadata is not None:
                citations, warnings = await generate_data_citations_for_metadata(
                    client,
                    dataset_metadata,
                    access_date=access_date,
                    access_method=access_method,
                )
                return _format_citations_output(citations, warnings)
            elif search_requested:
                keywords_list = None
                if keywords:
                    if isinstance(keywords, str):
                        keywords_list = [keywords]
                    else:
                        keywords_list = keywords

                search_kwargs = {
                    "row_start": row_start,
                    "page_size": page_size,
                    "cursor": cursor,
                    "is_public": _default_dataset_search_is_public(client.api_token),
                    "creator": creator,
                    "provider_name": provider_name,
                    "text": query if query else None,
                    "date_published": date_published,
                    "begin_date": begin_date,
                    "end_date": end_date,
                    "keywords": keywords_list,
                    "sort": sort,
                }
                citations, warnings = await generate_data_citations_for_search(
                    client,
                    search_kwargs=search_kwargs,
                    access_date=access_date,
                    access_method=access_method,
                )
                return _format_citations_output(citations, warnings)
            elif id:
                citation, warnings = await generate_data_citation_for_identifier(
                    client,
                    id,
                    access_date=access_date,
                    access_method=access_method,
                )
                return _format_citation_output(citation, warnings)
            else:
                raise ValueError("Provide id, ids, or dataset_metadata.")
        except Exception as exc:
            _raise_tool_error(
                "generate-data-citation",
                exc,
                verbose=verbose_mode,
                context=_context_without_none(
                    {
                        "id": id,
                        "ids_count": len(ids) if ids is not None else None,
                        "dataset_metadata_provided": dataset_metadata is not None,
                        "query": query,
                        "creator": creator,
                        "provider_name": provider_name,
                        "date_published": date_published,
                        "begin_date": begin_date,
                        "end_date": end_date,
                        "sort": sort,
                        "cursor": cursor,
                        "row_start": row_start,
                        "page_size": page_size,
                        "access_date": access_date,
                        "access_method": access_method,
                    }
                ),
            )

    @register_tool("get-dataset-status")
    async def get_dataset_status_tool(
        id: Annotated[str, Field(
            description="ESS-DIVE dataset identifier (ess-dive-...)."
        )],
    ) -> str:
        """
        Get publication/workflow status information for a specific dataset.

        Use this tool when the user explicitly asks for a dataset's status rather
        than its general metadata. For multiple datasets, call the tool once per
        identifier. This endpoint requires an ESS-DIVE API token, even for public
        datasets, and appropriate dataset access.

        Examples:
            get-dataset-status with id="ess-dive-f78cb03d11550da-20260309T160313214"

        Returns:
            JSON string containing the dataset status response
        """
        LOGGER.debug("Tool get-dataset-status called id=%s", id)
        try:
            result = await client.get_dataset_status(id)
            return json.dumps(result, indent=2)
        except Exception as exc:
            _raise_tool_error(
                "get-dataset-status",
                exc,
                verbose=verbose_mode,
                context={"id": id},
            )

    @register_tool("get-dataset-versions")
    async def get_dataset_versions_tool(
        id: DatasetIdParam,
        page_size: Annotated[Optional[int], Field(description=(
            "Number of versions to return, maximum 10. Larger values are "
            "rejected. The API default is 10."
        ))] = None,
        cursor: Annotated[Optional[str], Field(description=(
            "Opaque cursor from a previous versions response. Prefer "
            "next-dataset-versions-page."
        ))] = None,
        format: ResultFormatParam = "summary",
        ctx: Context = None,
    ) -> str:
        """
        List visible versions of a specific dataset from newest to oldest.

        Results with more pages end with a handle. When the user asks for more
        versions, the next page, the previous page, or to continue this same
        version history, call `next-dataset-versions-page` or
        `previous-dataset-versions-page` with that handle instead of repeating
        this request. Handles expire after 30 minutes without use.

        Examples:
            get-dataset-versions with id="doi:10.15485/2529445"
            get-dataset-versions with id="doi:10.15485/2529445" and page_size=2
            get-dataset-versions with id="doi:10.15485/2529445" and cursor="opaque-cursor"

        Returns:
            Formatted dataset version history
        """
        LOGGER.debug(
            "Tool get-dataset-versions called id=%s page_size=%s cursor=%r format=%s",
            id,
            page_size,
            cursor,
            format,
        )
        try:
            result = await client.get_dataset_versions(
                id,
                page_size=page_size,
                cursor=cursor,
            )
            handle = pagination_store.new_handle("versions")
            pagination_store.save_versions(
                session_id=_mcp_context_session_id(ctx),
                state_id=handle,
                identifier=id,
                format_type=format,
                result=result,
            )
            result["handle"] = handle
            formatted = client.format_dataset_versions(result, format)
            return _render_formatted_output(formatted, format)

        except Exception as exc:
            _raise_tool_error(
                "get-dataset-versions",
                exc,
                verbose=verbose_mode,
                context=_context_without_none(
                    {
                        "id": id,
                        "page_size": page_size,
                        "cursor": cursor,
                        "format": format,
                    }
                ),
            )

    @register_tool("next-dataset-versions-page")
    async def next_dataset_versions_page(
        handle: VersionsHandleParam = None,
        format: FormatOverrideParam = None,
        ctx: Context = None,
    ) -> str:
        """
        Show the next page of a dataset's version history.

        Use this for more, next page, or continue requests after
        get-dataset-versions. Pass the handle from that result. It reuses the
        stored paging context, so callers do not manage pagination cursors
        directly.

        Returns:
            Formatted next page of dataset version history
        """
        LOGGER.debug(
            "Tool next-dataset-versions-page called handle=%r format=%s",
            handle,
            format,
        )
        try:
            state_id, identifier, cursor_value, format_type = (
                pagination_store.get_versions_followup(
                    None if handle else _mcp_context_session_id(ctx),
                    "next",
                    format_override=format,
                    handle=handle,
                )
            )
            result = await client.get_dataset_versions(
                identifier,
                cursor=cursor_value,
            )
            pagination_store.record_versions_page(
                state_id, format_type=format_type, result=result
            )
            result["handle"] = state_id
            formatted = client.format_dataset_versions(result, format_type)
            return _render_formatted_output(formatted, format_type)
        except Exception as exc:
            _raise_tool_error(
                "next-dataset-versions-page",
                exc,
                verbose=verbose_mode,
                context=_context_without_none({"handle": handle, "format": format}),
            )

    @register_tool("previous-dataset-versions-page")
    async def previous_dataset_versions_page(
        handle: VersionsHandleParam = None,
        format: FormatOverrideParam = None,
        ctx: Context = None,
    ) -> str:
        """
        Show the previous page of a dataset's version history.

        Use this when the user asks to go back or show earlier version-history
        results. Pass the handle from the get-dataset-versions result. It reuses
        the stored paging context, so callers do not manage pagination cursors
        directly.

        Returns:
            Formatted previous page of dataset version history
        """
        LOGGER.debug(
            "Tool previous-dataset-versions-page called handle=%r format=%s",
            handle,
            format,
        )
        try:
            state_id, identifier, cursor_value, format_type = (
                pagination_store.get_versions_followup(
                    None if handle else _mcp_context_session_id(ctx),
                    "previous",
                    format_override=format,
                    handle=handle,
                )
            )
            result = await client.get_dataset_versions(
                identifier,
                cursor=cursor_value,
            )
            pagination_store.record_versions_page(
                state_id, format_type=format_type, result=result
            )
            result["handle"] = state_id
            formatted = client.format_dataset_versions(result, format_type)
            return _render_formatted_output(formatted, format_type)
        except Exception as exc:
            _raise_tool_error(
                "previous-dataset-versions-page",
                exc,
                verbose=verbose_mode,
                context=_context_without_none({"handle": handle, "format": format}),
            )

    @register_tool("parse-flmd-file", LOCAL_READ_ONLY)
    async def parse_flmd_file_tool(
        content: Annotated[str, Field(description=(
            "The full text of the FLMD CSV file, including its header row, not "
            "a file path or URL."
        ))],
    ) -> str:
        """
        Parse a File Level Metadata (FLMD) CSV file and extract file descriptions.

        FLMD files are CSV files that contain metadata about data files, with
        columns for filename and file description. This tool normalizes the CSV
        headers and extracts the filename-description mapping.

        Returns:
            JSON string mapping filenames to their descriptions
        """
        content_length = len(content) if isinstance(content, str) else None
        LOGGER.debug(
            "Tool parse-flmd-file called content_length=%s", content_length)
        try:
            file_descriptions = parse_flmd_file(content)
            return json.dumps(file_descriptions, indent=2)
        except Exception as exc:
            _raise_tool_error(
                "parse-flmd-file",
                exc,
                verbose=verbose_mode,
                context={"content_length": content_length},
            )

    @register_tool("get-dataset-permissions")
    async def get_dataset_permissions_tool(
        id: Annotated[str, Field(
            description="ESS-DIVE dataset identifier (ess-dive-...)."
        )],
    ) -> str:
        """
        Get sharing permissions for a specific dataset.

        This returns who has access to a dataset and what permissions they have.
        This endpoint requires an ESS-DIVE API token, even for public datasets.

        Examples:
            get-dataset-permissions with id="ess-dive-9ea5fe57db73c90-20241024T093714082510"

        Returns:
            JSON string containing the dataset permissions
        """
        LOGGER.debug("Tool get-dataset-permissions called id=%s", id)
        try:
            result = await client.get_dataset_permissions(id)
            return json.dumps(result, indent=2)
        except Exception as exc:
            _raise_tool_error(
                "get-dataset-permissions",
                exc,
                verbose=verbose_mode,
                context={"id": id},
            )

    @register_tool("lookup-project-portal", LOCAL_READ_ONLY)
    def lookup_project_portal_tool(
        query: Annotated[Optional[str], Field(description=(
            "Project acronym, name, or alias. Omit to list projects up to limit."
        ))] = None,
        limit: Annotated[int, Field(description=(
            "Maximum number of matches to return. Must be greater than 0."
        ))] = 10,
    ) -> str:
        """
        Look up ESS-DIVE-related project names, acronyms, descriptions, and portal URLs.

        This is useful when users mention an acronym or project name, such as CHESS,
        and the agent needs a quick expansion plus a URL for more context.

        Examples:
            lookup-project-portal with query="CHESS"
            lookup-project-portal with query="COMPASS-FME"
            lookup-project-portal with query="East River"

        Returns:
            JSON string containing matching project reference entries
        """
        LOGGER.debug(
            "Tool lookup-project-portal called query=%r limit=%s", query, limit)
        try:
            result = search_projects(query=query, limit=limit)
            return json.dumps(result, indent=2)
        except Exception as exc:
            _raise_tool_error(
                "lookup-project-portal",
                exc,
                verbose=verbose_mode,
                context=_context_without_none(
                    {"query": query, "limit": limit}),
            )

    @register_tool("coords-to-map-links", LOCAL_READ_ONLY)
    def coords_to_map_links(
        points: Annotated[Optional[List[List[float]]], Field(description=(
            "List of points in LATITUDE-FIRST order, each [lat, lon], e.g. "
            "[[38.92, -106.95], [38.93, -106.94]]. Provide points, bbox, or both."
        ))] = None,
        bbox: Annotated[Optional[List[float]], Field(description=(
            "Bounding box in LATITUDE-FIRST order: "
            "[min_lat, min_lon, max_lat, max_lon]. This is not GeoJSON order."
        ))] = None,
        zoom: Annotated[Optional[int], Field(description=(
            "Map zoom level for the center view links."
        ))] = None,
    ) -> str:
        """
        Convert points or a bounding box to map links.

        Links cover geojson.io, OpenStreetMap, Google Maps, and Google Earth KML.

        Examples:
            coords-to-map-links with points=[[38.9219, -106.9490]]
            coords-to-map-links with bbox=[38.9187, -106.9532, 38.9263, -106.9451]

        Returns:
            JSON string with map links, derived geometry info, and KML data URIs
        """
        points_count = len(points) if isinstance(points, list) else None
        LOGGER.debug(
            "Tool coords-to-map-links called points_count=%s bbox=%s zoom=%s",
            points_count,
            bbox,
            zoom,
        )
        try:
            if not points and not bbox:
                raise ValueError("Provide either points or bbox.")

            if points and any(len(p) != 2 for p in points):
                raise ValueError("Each point must be [lat, lon].")

            derived_bbox = bbox
            if not derived_bbox and points:
                derived_bbox = _bbox_from_points(points)

            if derived_bbox and len(derived_bbox) != 4:
                raise ValueError(
                    "bbox must be [min_lat, min_lon, max_lat, max_lon].")

            features: List[Dict[str, Any]] = []
            if points:
                features.extend(_geojson_for_points(points)["features"])
            if derived_bbox:
                features.append(
                    {
                        "type": "Feature",
                        "geometry": _geojson_for_bbox(derived_bbox),
                        "properties": {"type": "bbox"},
                    }
                )

            geojson_obj: Dict[str, Any] = {
                "type": "FeatureCollection",
                "features": features,
            }

            response: Dict[str, Any] = {
                "geojson": geojson_obj,
                "links": {
                    "geojson_io": _geojson_io_link(geojson_obj),
                },
            }

            if derived_bbox:
                response["bbox"] = derived_bbox
                response["links"]["openstreetmap_bbox"] = _osm_bbox_link(
                    derived_bbox)
                center_lat = (derived_bbox[0] + derived_bbox[2]) / 2
                center_lon = (derived_bbox[1] + derived_bbox[3]) / 2
                response["center"] = [center_lat, center_lon]
                response["links"]["google_maps_center"] = _google_maps_center_link(
                    response["center"], zoom=zoom
                )
                if zoom is not None:
                    response["links"]["geojson_io_center"] = (
                        f"https://geojson.io/#map={zoom}/{center_lat}/{center_lon}"
                    )

                center_kml = _kml_document(
                    "Center",
                    [_kml_point_placemark("Center", center_lat, center_lon)],
                )
                response["links"]["google_earth_kml_center"] = _kml_data_uri(
                    center_kml)

            if derived_bbox:
                bbox_kml = _kml_document(
                    "Bounding Box",
                    [_kml_bbox_placemark("Bounding Box", derived_bbox)],
                )
                response["links"]["google_earth_kml_bbox"] = _kml_data_uri(
                    bbox_kml)

            if points:
                point_placemarks = [
                    _kml_point_placemark(f"Point {idx + 1}", lat, lon)
                    for idx, (lat, lon) in enumerate(points)
                ]
                points_kml = _kml_document("Points", point_placemarks)
                response["links"]["google_earth_kml_points"] = _kml_data_uri(
                    points_kml)

            return json.dumps(response, indent=2)
        except Exception as exc:
            _raise_tool_error(
                "coords-to-map-links",
                exc,
                verbose=verbose_mode,
                context={
                    "points_count": points_count,
                    "bbox_provided": bbox is not None,
                    "zoom": zoom,
                },
            )

    @register_tool("doi-to-essdive-id")
    def doi_to_essdive_id_tool(
        doi: Annotated[str, Field(description=(
            "A DOI in any common format: doi:10.xxxx/..., 10.xxxx/..., or "
            "https://doi.org/10.xxxx/..."
        ))],
    ) -> str:
        """
        Convert a Digital Object Identifier (DOI) to an ESS-DIVE dataset ID.

        This queries the ESS-DIVE API for the dataset metadata for a DOI and
        returns the corresponding ESS-DIVE dataset identifier. Use it when you
        have a DOI but need a tool that requires the ESS-DIVE dataset ID.

        Examples:
            doi-to-essdive-id with doi="10.15485/2453885"
            doi-to-essdive-id with doi="https://doi.org/10.15485/2453885"

        Returns:
            JSON string containing the ESS-DIVE dataset ID
        """
        LOGGER.debug("Tool doi-to-essdive-id called doi=%s", doi)
        try:
            essdive_id = doi_to_essdive_id(doi, api_token=api_token)
            return json.dumps(
                {
                    "doi": doi,
                    "essdive_id": essdive_id,
                },
                indent=2,
            )
        except Exception as exc:
            _raise_tool_error(
                "doi-to-essdive-id",
                exc,
                verbose=verbose_mode,
                context={"doi": doi},
            )

    @register_tool("essdive-id-to-doi")
    def essdive_id_to_doi_tool(
        essdive_id: Annotated[str, Field(
            description="An ESS-DIVE dataset identifier (ess-dive-...)."
        )],
    ) -> str:
        """
        Convert an ESS-DIVE dataset ID to a Digital Object Identifier (DOI).

        This queries the ESS-DIVE API for the dataset metadata for an ESS-DIVE ID
        and returns the corresponding DOI, normalized to doi:10.xxxx/... Use it
        when a tool or service requires the DOI instead.

        Examples:
            essdive-id-to-doi with essdive_id="ess-dive-9ea5fe57db73c90-20241024T093714082510"

        Returns:
            JSON string containing the DOI
        """
        LOGGER.debug("Tool essdive-id-to-doi called essdive_id=%s", essdive_id)
        try:
            doi = essdive_id_to_doi(essdive_id, api_token=api_token)
            return json.dumps(
                {
                    "essdive_id": essdive_id,
                    "doi": doi,
                },
                indent=2,
            )
        except Exception as exc:
            _raise_tool_error(
                "essdive-id-to-doi",
                exc,
                verbose=verbose_mode,
                context={"essdive_id": essdive_id},
            )

    @register_tool("search-ess-deepdive")
    def search_ess_deepdive_tool(
        field_name: Annotated[Optional[str], Field(description=(
            "Part of a field name, matched case-insensitively, max 100 "
            "characters. 'temp' finds HOBO_Temp_C. Spaces are matched "
            "literally, so 'soil temperature' does not find "
            "Soil_Temperature; use one word or the underscore."
        ))] = None,
        field_definition: Annotated[Optional[str], Field(description=(
            "Words in a field definition, max 100 characters. Words must appear "
            "in this order. Common terms such as 'soil' can fail with a server "
            "error; if so, use a more specific term or add a doi filter."
        ))] = None,
        field_value_text: Annotated[Optional[str], Field(
            description="Text field value, matched case-insensitively."
        )] = None,
        field_value_numeric: Annotated[Optional[Union[int, float]], Field(description=(
            "Number that falls between a field's minimum and maximum values."
        ))] = None,
        field_value_date: Annotated[Optional[str], Field(description=(
            "Date value as yyyy-mm-dd or yyyy-mm-ddTHH:MM:SS."
        ))] = None,
        record_count_min: Annotated[Optional[int], Field(
            description="Minimum record count for a field."
        )] = None,
        record_count_max: Annotated[Optional[int], Field(
            description="Maximum record count for a field."
        )] = None,
        doi: Annotated[Optional[str], Field(description=(
            "DOI filter in any common format, comma-separated for multiple, up "
            "to 100."
        ))] = None,
        row_start: Annotated[int, Field(
            description="Row to start on, counting from 1."
        )] = 1,
        page_size: Annotated[int, Field(
            description="Results per page. Values above 100 are reduced to 100."
        )] = 25,
        max_pages: Annotated[Optional[int], Field(description=(
            "Maximum number of pages to fetch and combine in this one call. "
            "Omit to fetch a single page. The API gives no overall total, so "
            "the result only says whether more may be available."
        ))] = None,
    ) -> str:
        """
        Search the ESS-DeepDive fusion database for data fields and values.

        The ESS-DeepDive database contains raw data from many ESS-DIVE datasets.
        Search by field names, definitions, values, or record counts. Each result
        is one field in one file; its `doi` and `data_file` values can be passed
        to `get-ess-deepdive-file`. Not every ESS-DIVE dataset is included.

        Examples:
            search-ess-deepdive with field_name="temperature" and record_count_min=100
            search-ess-deepdive with doi="doi:10.15485/2587853" and field_definition="soil"

        Returns:
            JSON string containing search results with field metadata and pagination info.
            If results span multiple pages and max_pages is set, collects results across pages.
        """
        LOGGER.debug(
            "Tool search-ess-deepdive called field_name=%r doi=%r row_start=%s page_size=%s max_pages=%s",
            field_name,
            doi,
            row_start,
            page_size,
            max_pages,
        )
        try:
            doi_list = None
            if doi:
                doi_list = [item.strip() for item in doi.split(",") if item.strip()]

            result = _run_deepdive_search(
                {
                    "field_name": field_name,
                    "field_definition": field_definition,
                    "field_value_text": field_value_text,
                    "field_value_numeric": field_value_numeric,
                    "field_value_date": field_value_date,
                    "record_count_min": record_count_min,
                    "record_count_max": record_count_max,
                    "doi": doi_list,
                },
                row_start=row_start,
                page_size=page_size,
                max_pages=max_pages,
            )
            return json.dumps(result, indent=2)
        except Exception as exc:
            _raise_tool_error(
                "search-ess-deepdive",
                exc,
                verbose=verbose_mode,
                context=_context_without_none(
                    {
                        "field_name": field_name,
                        "field_definition": field_definition,
                        "field_value_text": field_value_text,
                        "field_value_numeric": field_value_numeric,
                        "field_value_date": field_value_date,
                        "record_count_min": record_count_min,
                        "record_count_max": record_count_max,
                        "doi": doi,
                        "row_start": row_start,
                        "page_size": page_size,
                        "max_pages": max_pages,
                    }
                ),
            )

    @register_tool("get-ess-deepdive-dataset")
    def get_ess_deepdive_dataset_tool(
        doi: DeepDiveDoiParam,
        file_path: DeepDiveFilePathParam,
    ) -> str:
        """
        Get detailed field information for a specific dataset file in ESS-DeepDive.

        This retrieves all fields and their definitions for a specific file in the
        ESS-DeepDive fusion database.

        Examples:
            get-ess-deepdive-dataset with doi="10.15485/2587853" and file_path="NExpt_ESSDIVE_Datafile.csv"

        Returns:
            JSON string containing detailed field information
        """
        LOGGER.debug(
            "Tool get-ess-deepdive-dataset called doi=%s file_path=%s",
            doi,
            file_path,
        )
        try:
            result = get_ess_deepdive_dataset(doi=doi, file_path=file_path)
            return json.dumps(result, indent=2)
        except Exception as exc:
            _raise_tool_error(
                "get-ess-deepdive-dataset",
                exc,
                verbose=verbose_mode,
                context={"doi": doi, "file_path": file_path},
            )

    @register_tool("get-ess-deepdive-file")
    def get_ess_deepdive_file_tool(
        doi: DeepDiveDoiParam,
        file_path: DeepDiveFilePathParam,
    ) -> str:
        """
        Retrieve detailed information about a specific file from ESS-DeepDive.

        This returns comprehensive information about a data file, including:
        - All field names and their definitions
        - Data types and summary statistics for each field
        - File metadata and download information
        - Record counts and value ranges

        Use this after finding a file of interest from search-ess-deepdive results
        to get complete field-level metadata before downloading.

        Examples:
            get-ess-deepdive-file with doi="doi:10.15485/2587853" and file_path="NExpt_ESSDIVE_Datafile.csv"

        Returns:
            JSON string containing file information with all field metadata and download URLs
        """
        LOGGER.debug(
            "Tool get-ess-deepdive-file called doi=%s file_path=%s",
            doi,
            file_path,
        )
        try:
            result = get_ess_deepdive_file(doi=doi, file_path=file_path)

            # Extract relevant information for user-friendly display
            if isinstance(result, dict):
                summary = _summarize_essdeepdive_file_response(result)

                # Return complete result with helpful summary
                return json.dumps(
                    {
                        "summary": summary,
                        "complete_response": result,
                    },
                    indent=2,
                )

            return json.dumps(result, indent=2)
        except Exception as exc:
            _raise_tool_error(
                "get-ess-deepdive-file",
                exc,
                verbose=verbose_mode,
                context={"doi": doi, "file_path": file_path},
            )

    # Run the server
    if runtime_config.transport == "stdio":
        asyncio.run(server.run_stdio_async())
    elif runtime_config.transport == "sse":
        asyncio.run(
            server.run_sse_async(
                host=runtime_config.host,
                port=runtime_config.port,
                sse_path=runtime_config.path,
            )
        )
    else:
        asyncio.run(
            server.run_streamable_http_async(
                host=runtime_config.host,
                port=runtime_config.port,
                streamable_http_path=runtime_config.path,
                json_response=runtime_config.json_response,
                stateless_http=runtime_config.stateless_http,
            )
        )


if __name__ == "__main__":
    main()
