> **V2 — Active Development**

# IAB Tech Lab — Buyer Agent

An AI-powered media buying system for **DSPs, agencies, and advertisers** to automate programmatic direct purchases using IAB OpenDirect 2.1 standards.

**[Full Documentation →](https://iabtechlab.github.io/buyer-agent/)**

## What This Does

- **Browse seller media kits** with public (price ranges) or authenticated (exact pricing) access
- **Automate deal negotiations** with configurable strategies (target CPM, max CPM, concession limits)
- **Book deals programmatically** via IAB OpenDirect 2.1 protocol
- **Obtain Deal IDs for DSP activation** in The Trade Desk, DV360, Amazon DSP, and other platforms
- **Present buyer identity** (seat, agency, advertiser) to unlock tiered pricing from sellers
- **Aggregate inventory** across multiple sellers in parallel

## Who Should Use This

- **Media agencies** automating programmatic direct buying with identity-based pricing
- **Advertisers** with in-house teams seeking direct seller relationships
- **DSP operators** discovering inventory and obtaining Deal IDs for activation
- **Trading desks** scaling deal operations across multiple sellers

## Access Methods

The buyer agent communicates with sellers via three protocols:

| Interface | Use Case |
|-----------|----------|
| **MCP Client** | Primary — structured tool calls to seller MCP servers |
| **A2A Client** | Conversational — JSON-RPC 2.0 for natural language queries |
| **REST Client** | Direct — HTTP calls for admin and OpenDirect operations |

→ [Protocol Documentation](https://iabtechlab.github.io/buyer-agent/api/protocols/)

## Architecture

```
Campaign Brief ──→ Portfolio Manager (Opus)
                         │
          ┌──────────────┼──────────────┐
          ▼              ▼              ▼
    Channel Specialists (Sonnet)
    Branding │ CTV │ Mobile │ Performance │ Deals
          │              │              │
          ▼              ▼              ▼
    Functional Agents (Sonnet)
    Research │ Execution │ Reporting │ Audience
                         │
          ┌──────────────┼──────────────┐
          ▼              ▼              ▼
    MediaKitClient  NegotiationClient  OpenDirectClient
    (browse sellers) (multi-turn deals) (book orders)
          │              │              │
          ▼              ▼              ▼
                   Seller Agents
              (MCP / A2A / REST)
```

→ [Architecture Documentation](https://iabtechlab.github.io/buyer-agent/architecture/overview/)

## Key Features

### Media Kit Discovery
Browse seller inventory catalogs. Unauthenticated access shows price ranges; authenticate with an API key for exact pricing, placements, and audience segments. Aggregate across multiple sellers in parallel.

```python
from ad_buyer.media_kit import MediaKitClient

async with MediaKitClient(api_key="your-key") as client:
    kit = await client.get_media_kit("http://seller.example.com:8000")
    for pkg in kit.featured:
        print(f"{pkg.name}: ${pkg.price_range}")
```

→ [Media Kit Documentation](https://iabtechlab.github.io/buyer-agent/api/media-kit/)

### Negotiation

Pluggable strategy pattern for multi-turn price negotiation. Auto-negotiate or drive step-by-step.

```python
from ad_buyer.negotiation.client import NegotiationClient
from ad_buyer.negotiation.strategies.simple_threshold import SimpleThresholdStrategy

strategy = SimpleThresholdStrategy(
    target_cpm=20.0,       # Opening offer
    max_cpm=30.0,          # Accept anything at or below
    concession_step=2.0,   # Concede $2/round
    max_rounds=5,          # Walk away after 5 rounds
)

client = NegotiationClient(api_key="your-key")
result = await client.auto_negotiate(seller_url, proposal_id, strategy)
print(f"Outcome: {result.outcome}, Price: ${result.final_price}")
```

| Strategy | Status | Description |
|----------|--------|-------------|
| SimpleThresholdStrategy | **Available** | Fixed thresholds + linear concession |
| AdaptiveStrategy | Planned | Adjusts based on seller patterns |
| CompetitiveStrategy | Planned | Multi-seller competitive bidding |

→ [Negotiation Guide](https://iabtechlab.github.io/buyer-agent/guides/negotiation/)

### Identity-Based Tiered Pricing

Reveal buyer identity progressively to unlock better pricing from sellers:

| Tier | Identity Required | Typical Discount | Negotiation |
|------|-------------------|:----------------:|:-----------:|
| **Public** | None | 0% (range only) | — |
| **Seat** | API key | ~5% | — |
| **Agency** | Agency ID | ~10% | Yes |
| **Advertiser** | Advertiser ID | ~15% | Yes |

→ [Authentication Guide](https://iabtechlab.github.io/buyer-agent/api/authentication/)

### Vendor Approval Gating (optional)

Plug in an [IAB Diligence Platform](https://safeguardprivacy.com) tenant to keep unapproved sellers out of the buyer-agent workflow. Consults the `iabBuyerAgentApproval` flag via SGP's integration API. When `SGP_ENFORCE=true`, the canonical booking pipeline (`DealBookingFlow` / `MultiSellerOrchestrator`) excludes NOT APPROVED sellers at the discovery stage, before quoting or booking, and emits one `sgp.vendor_gate` event per decision. The gate fails closed: if the SGP API is unreachable while enforcing — or `SGP_ENFORCE` is set without an `SGP_API_KEY` — no seller passes, with a causeful reason on the event trail. Unknown vendors (not in your SGP portfolio) follow `SGP_UNKNOWN_VENDOR_POLICY` (`block` default / `warn` / `allow`). The example `DiscoverInventoryTool` / `RequestDealTool` apply the same checks. Off by default — with `SGP_ENFORCE` unset there are zero SGP calls and booking behavior is unchanged.

→ [IAB Diligence Platform Approval](https://iabtechlab.github.io/buyer-agent/integration/iab-diligence-platform/)

## Quick Start

### Install

```bash
git clone https://github.com/IABTechLab/buyer-agent.git
cd buyer-agent
uv sync --locked        # installs into .venv from uv.lock (same install CI uses)
```

No [uv](https://docs.astral.sh/uv/)? `pip install -e .` in a virtualenv of your
choice still works — but `uv sync --locked` is what CI runs, so it is the
reproducible path.

### Configure

```bash
cp .env.example .env
```

Key settings:

```bash
# LLM — set the API key for your chosen provider
ANTHROPIC_API_KEY=sk-ant-api03-xxxxx        # For Anthropic (default)
# OPENAI_API_KEY=sk-xxxxx                   # For OpenAI / Azure
# GOOGLE_API_KEY=xxxxx                      # For Gemini

# LLM model (uses provider/model format — native Anthropic, OpenAI, Gemini, Azure, Bedrock)
DEFAULT_LLM_MODEL=anthropic/claude-sonnet-5-5
# DEFAULT_LLM_MODEL=openai/gpt-4o          # OpenAI example

# Any OpenAI-wire-compatible endpoint (NVIDIA NIM, Ollama, HuggingFace TGI, vLLM, ...)
# pins routing to the native OpenAI client via a custom base URL, regardless
# of the model id's shape:
# OPENAI_COMPATIBLE_LLM_API_BASE_URL=http://localhost:11434/v1   # Local Ollama example
# DEFAULT_LLM_MODEL=llama3

# Seller connection (comma-separated seller endpoint URLs)
SELLER_ENDPOINTS=http://localhost:8000

# Storage
DATABASE_URL=sqlite:///./ad_buyer.db
```

> **LLM Provider Flexibility:** CrewAI supports native integrations with Anthropic (default), OpenAI, Google Gemini, Azure OpenAI, and AWS Bedrock. Set `DEFAULT_LLM_MODEL` and `MANAGER_LLM_MODEL` using `provider/model-name` format (e.g., `anthropic/claude-sonnet-5-5`) and provide the matching API key. Install the matching extra: `pip install "crewai[anthropic]"`. For any other OpenAI-wire-compatible endpoint (NVIDIA NIM, Ollama, HuggingFace TGI, vLLM, LM Studio, ...), set `OPENAI_COMPATIBLE_LLM_API_BASE_URL` alongside `DEFAULT_LLM_MODEL`/`MANAGER_LLM_MODEL` (using the raw model id the endpoint expects) — see [`.env.example`](.env.example) for provider-specific examples. See the [Quickstart Guide](https://iabtechlab.github.io/buyer-agent/getting-started/quickstart/) for details.

→ [Full Configuration](https://iabtechlab.github.io/buyer-agent/getting-started/quickstart/)

### Run

```bash
# Bootstrap the first operator key (CLI only — same DATABASE_URL as the server)
uv run ad-buyer create-operator-key --label "Primary operator"

uv run python -m ad_buyer.interfaces.api.main
# Server runs at http://localhost:8001
```

This is equivalent to running the ASGI app directly with uvicorn:

```bash
uv run uvicorn ad_buyer.interfaces.api.main:app --host 0.0.0.0 --port 8001
```

(If you installed with `pip install -e .` instead of `uv sync`, drop the
`uv run` prefix and run the same commands in your activated environment.)

`ANTHROPIC_API_KEY` is optional to *start* the server (the API boots without it);
it is only required once you run CrewAI-backed booking flows. Protected REST
and MCP-over-HTTP routes require the operator key from
`ad-buyer create-operator-key` — there is no keyless mode.

> **Upgrading from v2.4.x?** Operator keys replace the shared `API_KEY`, and the
> buyer's default listen port moved from `8000` to `8001` (sellers own `8000`).
> See the [v2.5.0 upgrade guide](https://iabtechlab.github.io/buyer-agent/guides/upgrade-v2.5.0/).

> **This quickstart is tested.** `tests/smoke/test_quickstart_smoke.py` boots the app at
> the exact module path documented above (`ad_buyer.interfaces.api.main:app`) through its
> real startup lifecycle and asserts `/health` and `/bookings` respond — no network or LLM
> calls. Run it with `ANTHROPIC_API_KEY=test uv run --locked pytest tests/smoke/test_quickstart_smoke.py`
> (needs the `dev` extra — see [Development](#development)).
> If it fails, the entrypoint above is wrong.

### Verify

```bash
# Health check (public — no auth)
curl http://localhost:8001/health

# List bookings (requires operator key)
curl -H "Authorization: Bearer <operator_api_key>" http://localhost:8001/bookings
```

The next two calls reach *outward* to a seller agent / OpenDirect backend, so they
only work once a seller agent is running (see the [Seller Agent](https://github.com/IABTechLab/seller-agent)
and `SELLER_ENDPOINTS` in `.env`):

```bash
# Browse a seller's media kit (requires a seller agent on :8000)
curl http://localhost:8000/media-kit

# Search products across sellers (requires a reachable seller/OpenDirect backend)
curl -X POST http://localhost:8001/products/search \
  -H "Content-Type: application/json" \
  -d '{"channel": "ctv", "limit": 5}'
```

→ [Quickstart Guide](https://iabtechlab.github.io/buyer-agent/getting-started/quickstart/)

### Two-Agent Demo (`run-demo.sh`)

`./run-demo.sh` starts a locally checked-out [seller agent](https://github.com/IABTechLab/seller-agent)
on `:8000` and the buyer agent on `:8001`, so you can exercise the cross-agent
flow from the Verify section above. Two layouts are supported:

- **Side-by-side clones** — the seller checkout lives next to this repo. The
  script looks for, in order: a `SELLER_DIR` environment override, then
  `../seller-agent` (public clone), then `../ad_seller_system` (legacy layout):

  ```bash
  # ~/aamp-lab/buyer-agent and ~/aamp-lab/seller-agent, each pip-installed
  cd ~/aamp-lab/buyer-agent
  ./run-demo.sh                                  # auto-detects ../seller-agent
  SELLER_DIR=/path/to/seller-agent ./run-demo.sh # or point anywhere explicitly
  ./run-demo.sh --dry-run                        # show resolved paths, start nothing
  ```

  Each repo needs its dependencies installed (`uv sync --locked` or
  `pip install -e .`, in a repo-local `.venv`/`venv` or any active environment). The seller checkout also needs
  `ANTHROPIC_API_KEY` available — via its `.env` (see the seller's
  `.env.example`) or exported in your shell. Any placeholder value boots the
  seller; a real key is only needed for LLM-backed flows. The script checks
  this up front and exits with instructions instead of letting the seller die
  mid-startup. `SELLER_PORT` / `BUYER_PORT` override the default ports;
  Ctrl-C — or a `SIGTERM` from supervising tooling — stops both agents and
  frees both ports.

- **Docker Compose** — no second checkout needed; see [Docker](#docker) below
  (`infra/docker/docker-compose.yml`).

If no seller checkout is found, the script exits with instructions rather than
starting anything.

### Campaign Automation Demo

A self-contained, browser-based walkthrough of the campaign automation flow (budget
allocation → pacing → reporting). It runs entirely in-process — no seller agent or
external services required — and needs Flask, which ships in the `dev` extra:

```bash
uv sync --locked --extra dev
uv run python -m demo.campaign_demo
# Opens at http://localhost:5055 (override with CAMPAIGN_DEMO_PORT)
```

### Docker

Run in a container with Docker Compose:

```bash
cd infra/docker
docker compose up
```

→ [Deployment Guide](https://iabtechlab.github.io/buyer-agent/guides/deployment-ops-guide/)

## API Reference

18 endpoints across 7 groups:

| Group | Endpoints | Description |
|-------|-----------|-------------|
| Health | 1 | Service health check |
| Authentication | 4 | Operator API key lifecycle (mint, list, get, revoke) |
| Bookings | 5 | Create, list, poll, and approve bookings |
| Products | 1 | Search seller product catalog |
| Events | 2 | Query the in-memory event bus |
| Reporting | 3 | Campaign reports and Meta campaign/report passthrough |
| Buyer Orders | 2 | Order records and status-transition audit trail |

→ [Full API Reference](https://iabtechlab.github.io/buyer-agent/api/overview/)

## Client Libraries

| Client | Purpose | Docs |
|--------|---------|------|
| `MediaKitClient` | Browse seller inventory catalogs | [Media Kit](https://iabtechlab.github.io/buyer-agent/api/media-kit/) |
| `NegotiationClient` | Multi-turn price negotiation | [Negotiation](https://iabtechlab.github.io/buyer-agent/guides/negotiation/) |
| `OpenDirectClient` | OpenDirect 2.1 booking operations | [Seller Integration](https://iabtechlab.github.io/buyer-agent/integration/seller-agent/) |
| `IABMCPClient` | MCP tool calls to seller agents | [MCP Client](https://iabtechlab.github.io/buyer-agent/api/mcp-client/) |
| `A2AClient` | Conversational JSON-RPC with sellers | [A2A Client](https://iabtechlab.github.io/buyer-agent/api/a2a-client/) |

## Development

CI installs straight from `uv.lock` (`uv sync --locked`) and never re-resolves,
so use the same locked commands locally:

```bash
# Install dev dependencies (the exact install CI uses)
uv sync --locked --extra dev

# Run tests
ANTHROPIC_API_KEY=test uv run --locked pytest tests/ -v

# Lint + format (CI enforces both)
uv run --locked ruff check src/ tests/
uv run --locked ruff format --check src/ tests/

# Build docs locally
uv sync --locked --extra docs
uv run --locked mkdocs serve
```

Changing dependencies in `pyproject.toml`? Re-resolve the lockfile and commit it
alongside your change — otherwise CI fails with a stale-lockfile error:

```bash
uv lock
```

## Related

- [Seller Agent](https://github.com/IABTechLab/seller-agent) — Publisher/SSP-side agent
- [Seller Agent Docs](https://iabtechlab.github.io/seller-agent/) — Seller documentation
- [agentic-direct](https://github.com/InteractiveAdvertisingBureau/agentic-direct) — IAB Tech Lab reference implementation

## License

Apache 2.0

**Disclaimer**

THE STANDARDS, THE SPECIFICATIONS, THE MEASUREMENT GUIDELINES, AND ANY OTHER MATERIALS OR SERVICES PROVIDED TO OR USED BY YOU HEREUNDER (THE "PRODUCTS AND SERVICES") ARE PROVIDED "AS IS" AND "AS AVAILABLE," AND IAB TECHNOLOGY LABORATORY, INC. ("TECH LAB") MAKES NO WARRANTY WITH RESPECT TO THE SAME AND HEREBY DISCLAIMS ANY AND ALL EXPRESS, IMPLIED, OR STATUTORY WARRANTIES, INCLUDING, WITHOUT LIMITATION, ANY WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE, AVAILABILITY, ERROR-FREE OR UNINTERRUPTED OPERATION, AND ANY WARRANTIES ARISING FROM A COURSE OF DEALING, COURSE OF PERFORMANCE, OR USAGE OF TRADE. TO THE EXTENT THAT TECH LAB MAY NOT AS A MATTER OF APPLICABLE LAW DISCLAIM ANY IMPLIED WARRANTY, THE SCOPE AND DURATION OF SUCH WARRANTY WILL BE THE MINIMUM PERMITTED UNDER SUCH LAW. THE PRODUCTS AND SERVICES DO NOT CONSTITUTE BUSINESS OR LEGAL ADVICE. TECH LAB DOES NOT WARRANT THAT THE PRODUCTS AND SERVICES PROVIDED TO OR USED BY YOU HEREUNDER SHALL CAUSE YOU AND/OR YOUR PRODUCTS OR SERVICES TO BE IN COMPLIANCE WITH ANY APPLICABLE LAWS, REGULATIONS, OR SELF-REGULATORY FRAMEWORKS, AND YOU ARE SOLELY RESPONSIBLE FOR COMPLIANCE WITH THE SAME, INCLUDING, BUT NOT LIMITED TO, DATA PROTECTION LAWS, SUCH AS THE PERSONAL INFORMATION PROTECTION AND ELECTRONIC DOCUMENTS ACT (CANADA), THE DATA PROTECTION DIRECTIVE (EU), THE E-PRIVACY DIRECTIVE (EU), THE GENERAL DATA PROTECTION REGULATION (EU), AND THE E-PRIVACY REGULATION (EU) AS AND WHEN THEY BECOME EFFECTIVE
