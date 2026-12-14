# MCP Server

The buyer agent exposes a FastMCP server that allows AI assistants --- Claude Desktop, ChatGPT, Cursor, Windsurf, and others --- to call buyer operations as structured tools. This is distinct from the buyer's outbound MCP client, which calls seller agents.

!!! info "Two MCP roles"
    The buyer agent is both an **MCP client** (calling sellers via `IABMCPClient`) and an **MCP server** (serving AI assistants via `FastMCP`). These are independent: the client speaks to seller endpoints; the server speaks to AI assistants connected by users.

    | Direction | Component | Purpose |
    |-----------|-----------|---------|
    | Outbound | `IABMCPClient` | Buyer calls seller MCP servers to browse inventory and book deals |
    | Inbound | FastMCP server | AI assistants call the buyer's MCP server to operate the buyer agent |

---

## Mounting

The MCP server mounts two transports on the main FastAPI process:

```
FastAPI (port 8001)
  POST /bookings
  GET  /bookings/{job_id}
  GET  /health
  ...
  MOUNT /mcp        <-- FastMCP Streamable HTTP app (canonical, MCP standard 2025-06-18)
  MOUNT /mcp-sse    <-- FastMCP SSE app (legacy fallback for older MCP clients)
```

The mount is a single call in `interfaces/api/main.py`:

```python
from ad_buyer.interfaces.mcp_server import mount_mcp
mount_mcp(app)  # Creates /mcp (Streamable HTTP) and /mcp-sse (legacy SSE)
```

`mount_mcp` calls `mcp.streamable_http_app()` (canonical) and `mcp.sse_app()` (legacy fallback).
The canonical client URL is `http://<host>:8001/mcp/`. For legacy SSE clients, use `http://<host>:8001/mcp-sse/sse`.

### Auth note (operator keys)

MCP tools over Streamable HTTP / SSE require an **operator** API key via `Authorization: Bearer <key>` or `X-Api-Key: <key>` (same credential as the REST control plane). Bootstrap the first key with `ad-buyer create-operator-key` (CLI only — no HTTP bootstrap). Local stdio MCP access is trusted like the CLI. The `health_check` tool remains ungated; all other tools enforce operator auth over HTTP.

---

## Tool Categories

The server exposes 14 tool categories implemented in `interfaces/mcp_server.py`.

| Category | Tools | Description |
|----------|-------|-------------|
| Foundation | `get_setup_status`, `health_check`, `get_config` | System health and configuration |
| Setup Wizard | `run_setup_wizard`, `get_wizard_step`, `complete_wizard_step`, `skip_wizard_step` | 8-step onboarding wizard |
| Campaign Management | `list_campaigns`, `get_campaign_status`, `check_pacing`, `review_budgets` | Campaign status and budget pacing |
| Deal Library | `list_deals`, `search_deals`, `inspect_deal`, `import_deals_csv`, `create_deal_manual`, `get_portfolio_summary` | Deal CRUD and portfolio analytics |
| Seller Discovery | `discover_sellers`, `get_seller_media_kit`, `compare_sellers` | IAB AAMP registry and seller media kits |
| Quote and Book | `request_quotes`, `book_deals` | Seller quotes and real bookings through the multi-seller orchestrator |
| Negotiation | `start_negotiation`, `get_negotiation_status`, `list_active_negotiations` | Local negotiation records (no seller call; use `book_deals` to book) |
| Orders | `list_orders`, `get_order_status`, `transition_order` | Order management and state transitions |
| Approvals | `list_pending_approvals`, `approve_or_reject` | Approval gate management |
| API Keys | `list_api_keys`, `create_api_key`, `revoke_api_key` | Seller API credential management |
| SSP Connectors | `list_ssp_connectors`, `import_deals_ssp`, `test_ssp_connection` | SSP deal import and connectivity checks |
| Templates | `list_templates`, `create_template`, `instantiate_from_template` | Deal and supply path templates |
| Reporting | `get_deal_performance`, `get_campaign_report`, `get_pacing_report` | Deal, campaign, and pacing reports |
| Contextual Enrichment | `classify_content`, `check_brand_safety`, `contextual_search` | Mixpeek-backed IAB classification, brand safety, and inventory search |

See the [auto-generated inventory](../reference/mcp-tools.md) for the byte-exact 45-tool catalog.

---

## Tool Registration Pattern

All tools are registered on a module-level `FastMCP` instance using the `@mcp.tool()` decorator:

```python
mcp = FastMCP(
    name="ad-buyer-agent",
    instructions="...",
)

@mcp.tool()
def list_deals(status: str | None = None, ...) -> str:
    """List deals in the portfolio..."""
    store = _get_deal_store()
    ...
    return json.dumps(result, indent=2)
```

All tools return JSON strings. The MCP client deserializes them as tool results. Async tools (e.g., `discover_sellers`, `get_seller_media_kit`) use `async def` and are supported by FastMCP's SSE transport.

---

## Store Accessor Pattern

Each tool calls a module-level accessor function rather than using a global store instance. This pattern makes tools testable by injection:

```python
_deal_store_override: DealStore | None = None

def _get_deal_store() -> DealStore:
    if _deal_store_override is not None:
        return _deal_store_override  # Injected by tests
    settings = _get_settings()
    store = DealStore(settings.database_url)
    store.connect()
    return store

def _set_deal_store(store: DealStore | None) -> None:
    global _deal_store_override
    _deal_store_override = store
```

Tests inject an in-memory `DealStore("sqlite:///:memory:")` via `_set_deal_store()`. Production code uses the settings-based singleton. The same pattern applies to `CampaignStore`, `PacingStore`, `OrderStore`, and `ApiKeyStore`.

---

## Architecture Diagram

```mermaid
graph TB
    AI["AI Assistant<br/>(Claude Desktop / ChatGPT / Cursor)"]

    subgraph BuyerAgent["Ad Buyer Agent (port 8001)"]
        FastAPI["FastAPI"]
        StreamableHTTP["/mcp<br/>(FastMCP Streamable HTTP — canonical)"]
        SSE["/mcp-sse/sse<br/>(FastMCP SSE — legacy fallback)"]
        Tools["MCP Tool Functions<br/>(14 categories, 45 tools)"]
        Stores["Store Accessors<br/>DealStore / CampaignStore / OrderStore"]
        DB[(SQLite)]
    end

    SellerMCP["Seller MCP Server<br/>(outbound, separate path)"]

    AI -->|"Streamable HTTP (current)"| StreamableHTTP
    AI -.->|"SSE (legacy clients)"| SSE
    StreamableHTTP --> FastAPI
    SSE --> FastAPI
    FastAPI -->|"route to tools"| Tools
    Tools --> Stores
    Stores --> DB
    Tools -.->|"NOT the same path"| SellerMCP
```

---

## Related

- [Tools Reference](tools.md) --- CrewAI tools the buyer uses when calling sellers (outbound)
- [Deal Library](deal-library.md) --- Architecture of the deal library surfaced by the Deal Library tool category
- Deal Store (`storage/deal_store.py`) --- SQLite persistence layer that MCP tools read and write
- AI Assistant tooling (see `ai-assistant/mcp-tools.md` and `ai-assistant/developer-setup.md`) --- How to connect Claude Desktop or other clients to this server
