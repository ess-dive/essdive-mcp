---
name: essdive-identifiers
description: Convert between ESS-DIVE dataset IDs and DOIs, and generate ESS-DIVE data citations from either identifier via MCP tools.
---

# Setup (once)

This skill uses the tools of the ESS-DIVE MCP server. If you installed the
`essdive` plugin, the server comes with it and nothing more is needed.

Otherwise, add the server to your agent as a stdio MCP server. It needs `uv`
(https://docs.astral.sh/uv/). For example, in Claude Code:

```bash
claude mcp add --transport stdio essdive-mcp -- uvx --from git+https://github.com/ess-dive/essdive-mcp essdive-mcp
```

Public datasets need no token. For authenticated/private-data access, give the
server an ESS-DIVE API token in the environment variable `ESSDIVE_API_TOKEN`
(no underscore between ESS and DIVE), or pass `--token-file /path/to/token.txt`.
The plugin asks for the token when you install it in Claude Code or Gemini CLI.

# Tools

- `doi-to-essdive-id`
- `essdive-id-to-doi`
- `generate-data-citation`
- `lookup-project-portal`
- `coords-to-map-links`

## Usage examples

Convert a DOI to an ESS-DIVE ID:

```
doi-to-essdive-id with doi="10.15485/2453885"
```

Convert an ESS-DIVE ID to a DOI:

```
essdive-id-to-doi with essdive_id="ess-dive-9ea5fe57db73c90-20241024T093714082510"
```

Generate a data citation directly from a DOI or ESS-DIVE ID:

```
generate-data-citation with id="doi:10.15485/3014404" and access_date="2026-05-06"
```

Generate citations for multiple identifiers in one call:

```
generate-data-citation with ids=["doi:10.15485/3014404", "ess-dive-example-id"] and access_date="2026-05-06"
```

Look up a project acronym and its portal details:

```
lookup-project-portal with query="CHESS"
```

Create map links for a point (geojson.io + Google Maps + Google Earth KML):

```
coords-to-map-links with points=[[38.9219, -106.9490]] and zoom=12
```

## Notes

- DOI inputs can include prefixes or URLs (e.g., `doi:10.15485/...` or `https://doi.org/...`).
- Outputs return a normalized DOI format.
- Prefer `generate-data-citation` when the user asks for a citable reference rather than just an identifier conversion.
- `generate-data-citation` can fetch citation metadata directly from either a package ID or DOI, so do not add a separate conversion step unless the user also wants the converted identifier.
- Use `ids` on `generate-data-citation` when the user gives a set of identifiers. If you also have raw search/list metadata for those datasets, pass it as `dataset_metadata` so the tool can reuse existing `citation` strings and only fetch missing entries.
- If `generate-data-citation` warns that a DOI is not from ESS-DIVE, preserve that warning in the final answer.
- For project names, acronyms, aliases, Mule IDs, and URLs, consult `../references/essdive_projects.yaml`. It combines curated portal entries with projects imported from the ESS-DIVE Mule project registry.

## Fallback (no MCP server)

If the MCP server is unavailable, resolve identifiers by first fetching dataset metadata from the ESS-DIVE API and extracting the DOI field:

```bash
curl -sG "https://api.ess-dive.lbl.gov/packages/REPLACE_WITH_PACKAGE_ID" \
  -H "Accept: application/json" \
  -H "User-Agent: Mozilla/5.0" \
  -H "Range: bytes=0-1000" \
  --data-urlencode "isPublic=true"
```
