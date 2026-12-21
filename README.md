# Federal Contractor Diligence Dossier MCP (`gov-contractor-dossier-mcp`)

Zero-cookie, pure-HTTP **Federal Contractor Diligence Dossier** MCP Server & Apify Actor joining:

1. **USAspending.gov REST API v2** (100% free, zero API key): trailing contract obligations, top awarding agencies, top NAICS codes, hydrated top awards + recipient UEI, and optional federal grants (`includeGrants: true`).
2. **SEC EDGAR Normalized XBRL Snapshot** (100% free, zero API key): CIK, ticker, latest 10-K revenue, YoY growth %, Free Cash Flow, and deterministic **`federal_awards_to_revenue_pct`** concentration metric.
3. **SAM.gov Open Opportunities v2** (optional BYOK): runtime-only `samApiKey` enrichment for active solicitations matching the contractor's primary NAICS code (cleanly skipped with `sam_status: "skipped_no_api_key"` when omitted).

## Pay-Per-Event Pricing

| Event | Condition | Price (USD) |
| --- | --- | --- |
| `contractor-dossier` | `status in {"ok", "partial"}` and `billable == True` | `$0.02` |
| Validation / Unknown / Empty Upstream | `billable == False` or HTTP `400` | `$0.00` (unbilled) |
| Readiness / Discovery | `GET /`, `GET /health`, MCP `initialize` / `tools/list` | `$0.00` (free) |

## MCP Client Configuration

```json
{
  "mcpServers": {
    "gov-contractor-dossier": {
      "type": "streamable-http",
      "url": "https://steadyedgar--gov-contractor-dossier-mcp.apify.actor/mcp",
      "headers": {
        "Authorization": "Bearer <APIFY_TOKEN>"
      }
    }
  }
}
```

Tool exposed: `get_contractor_dossiers(companies: list[str], lookbackDays: int = 365, maxAwardsPerCompany: int = 10, includeGrants: bool = false, samApiKey?: str)`.

## Local Development & Tests

```bash
uv venv .venv
source .venv/bin/activate
uv pip install -e ".[dev]"

export SEC_USER_AGENT="SteadyEdgar/1.0 (ops@example.com)"
pytest -v
```
