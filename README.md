# Federal Contractor Diligence Dossier MCP (`gov-contractor-dossier-mcp`)

[![gov-contractor-dossier MCP connector](https://glama.ai/mcp/connectors/io.github.jmee8392-prog/gov-contractor-dossier/badges/score.svg)](https://glama.ai/mcp/connectors/io.github.jmee8392-prog/gov-contractor-dossier)

Zero-cookie, pure-HTTP **Federal Contractor Diligence Dossier** MCP Server & Apify Actor joining:

1. **USAspending.gov REST API v2** (100% free, zero API key): trailing contract obligations, top awarding agencies, top NAICS codes, hydrated top awards + recipient UEI, and optional federal grants (`includeGrants: true`).
2. **SEC EDGAR Normalized XBRL Snapshot** (100% free, zero API key): CIK, ticker, latest 10-K revenue, YoY growth %, Free Cash Flow, and deterministic **`federal_awards_to_revenue_pct`** concentration metric.
3. **SAM.gov Open Opportunities v2** (optional BYOK): runtime-only `samApiKey` enrichment for active solicitations matching the contractor's primary NAICS code (cleanly skipped with `sam_status: "skipped_no_api_key"` when omitted).

- **Glama Connector:** [io.github.jmee8392-prog/gov-contractor-dossier](https://glama.ai/mcp/connectors/io.github.jmee8392-prog/gov-contractor-dossier)
- **Apify Store:** [steadyedgar/gov-contractor-dossier-mcp](https://apify.com/steadyedgar/gov-contractor-dossier-mcp)
- **Official MCP Registry:** `io.github.jmee8392-prog/gov-contractor-dossier`

## Quick Connect

### Claude Code
```bash
claude mcp add --transport http steadyedgar-gov-contractor \
  https://steadyedgar--gov-contractor-dossier-mcp.apify.actor/mcp \
  --header "Authorization: Bearer <APIFY_TOKEN>"
```

### Cursor / Claude Desktop (`mcp.json`)
```json
{
  "mcpServers": {
    "steadyedgar-gov-contractor": {
      "type": "streamable-http",
      "url": "https://steadyedgar--gov-contractor-dossier-mcp.apify.actor/mcp",
      "headers": {
        "Authorization": "Bearer <APIFY_TOKEN>"
      }
    }
  }
}
```

### OpenAI Codex (`~/.codex/config.toml`)
```toml
[mcp_servers.steadyedgar_gov_contractor]
url = "https://steadyedgar--gov-contractor-dossier-mcp.apify.actor/mcp"
bearer_token_env_var = "APIFY_TOKEN"
```

### Local Self-Host (`uv run`)
Requires Python 3.11+ and a compliant SEC `User-Agent` containing a contact email address:
```bash
git clone https://github.com/jmee8392-prog/gov-contractor-dossier-mcp.git
cd gov-contractor-dossier-mcp
APIFY_META_ORIGIN=STANDBY \
  SEC_USER_AGENT="MyApp/1.0 (ops@example.com)" \
  ACTOR_WEB_SERVER_PORT=8080 \
  uv run python -m src.main
```
Local MCP endpoint: `http://127.0.0.1:8080/mcp` (optional `X402_PAY_TO=0x...` enables sovereign `x402` v2 Base USDC gating).

## Pay-Per-Event Pricing

| Event | Condition | Price (USD) |
| --- | --- | --- |
| `contractor-dossier` | `status in {"ok", "partial"}` and `billable == True` | `$0.02` |
| Validation / Unknown / Empty Upstream | `billable == False` or HTTP `400` | `$0.00` (unbilled) |
| Readiness / Discovery | `GET /`, `GET /health`, MCP `initialize` / `tools/list` | `$0.00` (free) |

Tool exposed: `get_contractor_dossiers(companies: list[str], lookbackDays: int = 365, maxAwardsPerCompany: int = 10, includeGrants: bool = false, samApiKey?: str)`.

## Local Tests

```bash
uv venv .venv && source .venv/bin/activate
uv pip install -e ".[dev]"
export SEC_USER_AGENT="SteadyEdgar/1.0 (ops@example.com)"
pytest -v
```
