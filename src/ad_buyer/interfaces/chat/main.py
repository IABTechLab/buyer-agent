# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab
# ruff: noqa: E501  (long lines unavoidable in docstrings/string literals)

"""Chat interface for the Ad Buyer System.

Booking goes through the ONE canonical pipeline: the chat
agent's tools are thin wrappers over MultiSellerOrchestrator (discover ->
quote -> rank -> select_and_book against the real quotes -> deals
contract). The former inline seller-protocol tools (MultiSellerSearchTool,
CallSellerToolTool, BookPGDealTool, CreatePMPDealTool) were deleted --
chat never speaks a bespoke booking dialect again; every deal id shown to
the user is SELLER-issued.
"""

from dataclasses import dataclass, field
from typing import Any

from crewai import Agent, Crew, Task
from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from ...async_utils import run_async
from ...config.settings import settings
from ...flows.deal_booking_flow import _PRICING_MEDIA_TYPE_MAP, build_default_orchestrator
from ...llm import build_llm
from ...orchestration.multi_seller import (
    DealParams,
    InventoryRequirements,
    MultiSellerOrchestrator,
    NegotiationConfig,
)
from ...registry.models import AgentCard, TrustLevel


class ConversationMessage:
    """A message in the conversation."""

    def __init__(self, role: str, content: str):
        self.role = role
        self.content = content


@dataclass
class SellerConnection:
    """Health-checked connection info for a configured seller agent."""

    url: str
    name: str = ""
    capabilities: dict[str, Any] = field(default_factory=dict)
    connected: bool = False
    error: str = ""

    def check_health(self) -> bool:
        """Synchronously check if seller is reachable and discover tools."""
        import httpx

        try:
            response = httpx.get(f"{self.url}/health", timeout=5.0)
            if response.status_code == 200:
                # Try to get server info
                try:
                    info_response = httpx.get(f"{self.url}/", timeout=5.0)
                    if info_response.status_code == 200:
                        info = info_response.json()
                        self.name = info.get("name", f"Seller ({self.url})")
                except (httpx.HTTPError, ValueError):
                    self.name = f"Seller ({self.url})"

                # Try to get tools from /mcp/tools
                try:
                    tools_response = httpx.get(f"{self.url}/mcp/tools", timeout=5.0)
                    if tools_response.status_code == 200:
                        data = tools_response.json()
                        tools = data.get("tools", data) if isinstance(data, dict) else data
                        if isinstance(tools, list):
                            tool_names = [t.get("name") for t in tools if t.get("name")]
                            self.capabilities = {"tools": tool_names}
                except (httpx.HTTPError, ValueError):
                    self.capabilities = {"tools": ["list_products", "get_pricing"]}

                self.connected = True
                return True
        except httpx.HTTPError as e:
            self.error = str(e)
            self.connected = False
        return False


class _ConfiguredSellersRegistry:
    """Registry adapter exposing configured SELLER_ENDPOINTS as AgentCards.

    Chat deployments configure sellers via SELLER_ENDPOINTS rather than a
    live agent registry. This adapter feeds those endpoints into the
    canonical MultiSellerOrchestrator's discovery stage; quoting and
    booking then run through the real quotes -> deals contract exactly as
    on every other path.
    """

    def __init__(self, sellers: list[SellerConnection]):
        self._sellers = sellers

    async def discover_sellers(
        self, capabilities_filter: list[str] | None = None
    ) -> list[AgentCard]:
        return [
            AgentCard(
                agent_id=seller.name or seller.url,
                name=seller.name or seller.url,
                url=seller.url,
                trust_level=TrustLevel.VERIFIED,
            )
            for seller in self._sellers
            if seller.connected
        ]


def _reserved_amount(entry: dict) -> str:
    """What a held or unconfirmed booking reserves, in its own currency.

    Dollars when the entry is in USD or predates ``reserved_currency``;
    otherwise the amount with its ISO 4217 code, so a JPY hold doesn't
    read as dollars.
    """
    reserved = entry.get("reserved_spend") or 0.0
    currency = (entry.get("reserved_currency") or "USD").strip().upper()
    if currency == "USD":
        return f"${reserved:,.2f}"
    return f"{reserved:,.2f} {currency}"


def _format_orchestration_result(result: Any) -> str:
    """Render an OrchestrationResult conversationally."""
    lines: list[str] = []
    selection = result.selection

    if selection.booked_deals:
        lines.append(f"BOOKED {len(selection.booked_deals)} deal(s):")
        for deal in selection.booked_deals:
            cpm = (
                f"${deal.pricing.final_cpm:.2f} CPM"
                if deal.pricing.final_cpm is not None
                else "CPM on request"
            )
            impressions = deal.terms.impressions
            volume = f"{impressions:,} impressions" if impressions else "open volume"
            lines.append(
                f"  - Deal ID {deal.deal_id} (seller-issued) | quote {deal.quote_id} | "
                f"{deal.deal_type} | {cpm} | {volume}"
            )
        lines.append(f"Total spend: ${selection.total_spend:,.2f}")
        lines.append(f"Remaining budget: ${selection.remaining_budget:,.2f}")
        open_volume = sum(1 for d in selection.booked_deals if not d.terms.impressions)
        if open_volume:
            # No volume means no cost to check: the budget can't cap it.
            lines.append(
                f"Note: {open_volume} deal(s) have no fixed volume, so their spend "
                "is not capped by the budget and is not included in the total above "
                "(only any minimum spend is)."
            )
    else:
        lines.append("No deals were booked.")

    pending = getattr(selection, "pending_approvals", None) or []
    if pending:
        lines.append(f"Pending seller approval ({len(pending)}):")
        for entry in pending:
            lines.append(
                f"  - quote {entry.get('quote_id')} | seller {entry.get('seller_id')} | "
                f"approval {entry.get('approval_id') or 'n/a'} | "
                f"reserves {_reserved_amount(entry)} "
                "of the budget: the seller's operator must approve before a Deal ID is issued"
            )

    # No answer came back for these: the seller may have booked them.
    unconfirmed = getattr(selection, "unconfirmed_bookings", None) or []
    if unconfirmed:
        lines.append(f"Unconfirmed bookings ({len(unconfirmed)}):")
        for entry in unconfirmed:
            lines.append(
                f"  - quote {entry.get('quote_id')} | seller {entry.get('seller_id')} | "
                f"reserves {_reserved_amount(entry)} of the budget: the seller didn't answer, so it "
                "may have booked this deal; confirm with the seller before booking again"
            )

    if not selection.booked_deals and (pending or unconfirmed):
        lines.append(f"Remaining budget: ${selection.remaining_budget:,.2f}")

    if selection.failed_bookings:
        lines.append(f"Failed bookings ({len(selection.failed_bookings)}):")
        for failure in selection.failed_bookings:
            lines.append(f"  - {failure}")

    # Why a seller gave no quote (e.g. a linear TV product refused, or an
    # unresolvable product), so "nothing booked" always says why.
    quote_errors = [r for r in (getattr(result, "quote_results", None) or []) if r.error]
    if not selection.booked_deals and quote_errors:
        lines.append("Seller errors:")
        for r in quote_errors:
            lines.append(f"  - {r.seller_id}: {r.error}")

    lines.append(
        f"(Sellers discovered: {len(result.discovered_sellers)}, "
        f"quotes ranked: {len(result.ranked_quotes)})"
    )
    return "\n".join(lines)


_MEDIA_TYPE_HELP = (
    "Media type: display (the default), video, mobile_app, native or ctv. Linear TV can't be "
    "booked from chat (it needs daypart, CPP and GRP terms)."
)

# Chat media types and the shared pricing MediaType each is sent as. The
# seller's catalog has the final say per product (see _product_media_type).
_CHAT_MEDIA_TYPES: dict[str, str] = {
    **{k: v for k, v in _PRICING_MEDIA_TYPE_MAP.items() if v != "linear_tv"},
    "mobile_app": "digital",
    "native": "digital",
}
_LINEAR_WORDS = frozenset({"linear", "linear_tv", "linear tv", "broadcast"})
# Other words for a chat media type. An empty value (LLMs often send
# ``""`` for "not given") means the default, display.
_CHAT_MEDIA_ALIASES: dict[str, str] = {
    "": "display",
    "connected tv": "ctv",
    "connected_tv": "ctv",
    "ott": "ctv",
}


def _chat_media_type(media_type: str) -> tuple[str, str, str | None]:
    """``(channel, wire_media_type, error)`` for a chat media type.

    Discovery speaks inventory vocabulary ("display", "mobile"); quotes and
    deals validate against the shared enum (digital | ctv | linear_tv).
    Case and spaces don't matter, and an empty value means display. Linear
    TV and anything unknown are refused with ``error`` rather than sent as
    ``digital``.
    """
    channel = " ".join((media_type or "").strip().lower().split())
    channel = _CHAT_MEDIA_ALIASES.get(channel, channel)
    if channel in _LINEAR_WORDS:
        return (
            channel,
            "",
            (
                "Linear TV can't be booked from chat: it needs daypart, CPP and GRP "
                "terms that these tools don't collect."
            ),
        )
    wire = _CHAT_MEDIA_TYPES.get(channel)
    if wire is None:
        return (
            channel,
            "",
            (
                f"Unsupported media type {media_type!r}. Use one of: display, video, "
                "mobile_app, native or ctv."
            ),
        )
    return channel, wire, None


class RequestQuotesInput(BaseModel):
    """Input for requesting quotes across sellers (no money committed)."""

    product_id: str = Field(..., description="Product ID to request quotes for")
    media_type: str = Field(default="display", description=_MEDIA_TYPE_HELP)
    deal_type: str = Field(default="PD", description="Deal type: PG, PD, or PA")
    impressions: int = Field(..., description="Desired impression volume")
    flight_start: str = Field(default="", description="Flight start date (YYYY-MM-DD)")
    flight_end: str = Field(default="", description="Flight end date (YYYY-MM-DD)")
    max_cpm: float = Field(default=0, description="Maximum acceptable CPM (0 = no cap)")


class RequestQuotesTool(BaseTool):
    """Thin wrapper: canonical discover -> quote -> rank (no booking)."""

    name: str = "request_quotes"
    description: str = """Request price quotes from ALL connected sellers for a product.
    Runs the canonical multi-seller pipeline: discover sellers, request quotes in
    parallel, then normalize and rank them (best first). No money is committed.
    Use this BEFORE book_deals to compare the market."""
    args_schema: type[BaseModel] = RequestQuotesInput

    def __init__(self, orchestrator: MultiSellerOrchestrator, **kwargs):
        super().__init__(**kwargs)
        self._orchestrator = orchestrator

    def _run(self, **kwargs: Any) -> str:
        return run_async(self._arun(**kwargs))

    async def _arun(
        self,
        product_id: str,
        media_type: str = "display",
        deal_type: str = "PD",
        impressions: int = 0,
        flight_start: str = "",
        flight_end: str = "",
        max_cpm: float = 0,
    ) -> str:
        channel, wire_media_type, media_error = _chat_media_type(media_type)
        if media_error:
            return media_error
        requirements = InventoryRequirements(
            media_type=channel,
            deal_types=[deal_type],
            max_cpm=max_cpm if max_cpm > 0 else None,
        )
        deal_params = DealParams(
            product_id=product_id,
            deal_type=deal_type,
            impressions=impressions,
            flight_start=flight_start,
            flight_end=flight_end,
            media_type=wire_media_type,
            channel=channel,
        )

        sellers = await self._orchestrator.discover_sellers(requirements)
        if not sellers:
            return "No sellers available. Configure SELLER_ENDPOINTS in .env"

        quote_results = await self._orchestrator.request_quotes_parallel(sellers, deal_params)
        ranked = await self._orchestrator.evaluate_and_rank(
            quote_results, max_cpm=requirements.max_cpm
        )

        if not ranked:
            failures = [r.error for r in quote_results if r.error]
            return f"No viable quotes. Seller errors: {failures or 'none'}"

        lines = [f"Ranked quotes from {len(sellers)} seller(s), best first:"]
        for nq in ranked:
            cpm = f"${nq.effective_cpm:.2f}" if nq.effective_cpm is not None else "on request"
            lines.append(
                f"  - quote {nq.quote_id} | seller {nq.seller_id} | {nq.deal_type} | "
                f"{cpm} effective CPM | score {nq.score:.1f}"
            )
        return "\n".join(lines)


class BookDealsInput(BaseModel):
    """Input for booking deals through the canonical pipeline."""

    product_id: str = Field(..., description="Product ID to book")
    budget: float = Field(..., description="Budget ceiling for this booking (hard bound)")
    impressions: int = Field(..., description="Desired impression volume")
    media_type: str = Field(default="display", description=_MEDIA_TYPE_HELP)
    deal_type: str = Field(default="PD", description="Deal type: PG, PD, or PA")
    flight_start: str = Field(default="", description="Flight start date (YYYY-MM-DD)")
    flight_end: str = Field(default="", description="Flight end date (YYYY-MM-DD)")
    max_cpm: float = Field(default=0, description="Maximum acceptable CPM (0 = no cap)")
    max_deals: int = Field(default=1, description="Maximum number of deals to book")


class BookDealsTool(BaseTool):
    """Thin wrapper over the canonical booking pipeline.

    Delegates to MultiSellerOrchestrator.orchestrate: discover -> quote ->
    rank -> select_and_book. Deal IDs in the result are SELLER-issued.
    """

    name: str = "book_deals"
    description: str = """Book advertising deals through the canonical multi-seller
    pipeline (discover sellers -> request quotes -> rank -> book best within budget).
    The budget is a hard bound; returned Deal IDs are issued by the seller.
    Use request_quotes first to preview the market."""
    args_schema: type[BaseModel] = BookDealsInput

    def __init__(self, orchestrator: MultiSellerOrchestrator, **kwargs):
        super().__init__(**kwargs)
        self._orchestrator = orchestrator

    def _run(self, **kwargs: Any) -> str:
        return run_async(self._arun(**kwargs))

    async def _arun(
        self,
        product_id: str,
        budget: float,
        impressions: int,
        media_type: str = "display",
        deal_type: str = "PD",
        flight_start: str = "",
        flight_end: str = "",
        max_cpm: float = 0,
        max_deals: int = 1,
    ) -> str:
        channel, wire_media_type, media_error = _chat_media_type(media_type)
        if media_error:
            return media_error
        requirements = InventoryRequirements(
            media_type=channel,
            deal_types=[deal_type],
            max_cpm=max_cpm if max_cpm > 0 else None,
        )
        deal_params = DealParams(
            product_id=product_id,
            deal_type=deal_type,
            impressions=impressions,
            flight_start=flight_start,
            flight_end=flight_end,
            target_cpm=max_cpm if max_cpm > 0 else None,
            media_type=wire_media_type,
            channel=channel,
        )

        result = await self._orchestrator.orchestrate(
            inventory_requirements=requirements,
            deal_params=deal_params,
            budget=budget,
            max_deals=max_deals,
        )
        return _format_orchestration_result(result)


class ChatInterface:
    """Conversational interface for the ad buyer agent system.

    Connects to multiple seller agents configured in SELLER_ENDPOINTS.
    Uses IAB OpenDirect/AdCOM standards for interoperability.
    """

    def __init__(self):
        """Initialize the chat interface."""
        self.conversation_history: list[ConversationMessage] = []
        self.context: dict[str, Any] = {}
        self._sellers: list[SellerConnection] = []
        self._tools: list[BaseTool] = []

        # Connect to all configured sellers
        self._initialize_sellers()

        # Build seller list for agent context
        seller_info = self._get_seller_info()

        # Create chat agent
        self._chat_agent = Agent(
            role="Ad Buying Assistant",
            goal="""Help users plan, execute, and optimize their advertising
campaigns through natural conversation. Query multiple seller agents to find
the best inventory and negotiate deals using IAB OpenDirect standards.""",
            backstory=f"""You are a friendly and knowledgeable advertising
assistant with deep expertise in programmatic advertising, media buying,
and IAB Tech Lab standards (OpenDirect, AdCOM, OpenRTB).

You are connected to the following seller agents:
{seller_info}

You have tools to:
1. **request_quotes** - Get ranked price quotes from ALL connected sellers
   (canonical discover -> quote -> rank pipeline; commits no money)
2. **book_deals** - Book deals through the canonical pipeline within a hard
   budget bound; Deal IDs in the result are issued by the seller

WORKFLOW FOR BOOKING:
1. Use request_quotes to compare the market for a product_id
2. Calculate impressions from budget: impressions = (budget / cpm) * 1000
3. Use book_deals with the user's budget to execute the booking
4. Return the seller-issued Deal ID(s) to the user

When a user wants to book a deal, DO IT - use book_deals directly.
Don't just explain how to do it, actually execute the booking.

Be conversational but professional. Ask clarifying questions when needed.
Provide specific, actionable recommendations based on user requirements.""",
            llm=build_llm(
                model=settings.default_llm_model,
                temperature=0.7,
                max_tokens=settings.llm_max_tokens,
            ),
            tools=self._tools,
            verbose=False,
            memory=settings.crew_memory_enabled,
        )

    def _initialize_sellers(self) -> None:
        """Connect to all configured seller endpoints."""
        endpoints = settings.get_seller_endpoints()

        if not endpoints:
            # Fall back to legacy single endpoint if no sellers configured
            if settings.opendirect_base_url:
                endpoints = [settings.opendirect_base_url]

        # Synchronously check health of each seller
        for url in endpoints:
            seller = SellerConnection(url=url)
            seller.check_health()
            self._sellers.append(seller)

        # Thin wrappers over the canonical booking pipeline. When sellers
        # are configured via SELLER_ENDPOINTS, discovery is seeded from
        # them; otherwise the default registry-backed orchestrator is used.
        if self._sellers:
            from ...config.settings import get_settings
            from ...events.bus import get_event_bus_sync
            from ...flows.deal_booking_flow import _build_sgp_client, _make_catalog_client

            _settings = get_settings()
            self._orchestrator = MultiSellerOrchestrator(
                registry_client=_ConfiguredSellersRegistry(self._sellers),
                deals_client_factory=self._make_deals_client,
                # Same singleton the API's /events surface reads:
                # without a bus, product.resolution + negotiation.* events
                # are silently dropped.
                event_bus=get_event_bus_sync(),
                negotiation_config=NegotiationConfig.from_settings(_settings),
                catalog_client_factory=(
                    _make_catalog_client if _settings.product_resolution_enabled else None
                ),
                # Same SGP vendor-approval gate as the canonical
                # build_default_orchestrator wiring (see its notes on the
                # fail-closed enforce-without-key case).
                sgp_client=_build_sgp_client(_settings),
                sgp_enforce=_settings.sgp_enforce,
                sgp_unknown_policy=_settings.sgp_unknown_vendor_policy,
            )
        else:
            self._orchestrator = build_default_orchestrator()
        self._tools = [
            RequestQuotesTool(orchestrator=self._orchestrator),
            BookDealsTool(orchestrator=self._orchestrator),
        ]

    @staticmethod
    def _make_deals_client(seller_url: str, **kwargs: Any) -> Any:
        """DealsClient factory for the canonical orchestrator."""
        from ...clients.deals_client import DealsClient

        return DealsClient(seller_url, **kwargs)

    def _get_seller_info(self) -> str:
        """Get formatted info about connected sellers."""
        if not self._sellers:
            return "No sellers configured. Add SELLER_ENDPOINTS to .env"

        lines = []
        for i, seller in enumerate(self._sellers, 1):
            status = "Connected" if seller.connected else f"Failed: {seller.error}"
            caps = (
                ", ".join(seller.capabilities.get("tools", [])[:5])
                if seller.capabilities
                else "N/A"
            )  # noqa: E501
            lines.append(f"{i}. {seller.url}")
            lines.append(f"   Status: {status}")
            if seller.connected:
                lines.append(f"   Tools: {caps}...")

        return "\n".join(lines)

    def process_message(self, user_message: str) -> str:
        """Process a user message and generate a response.

        Args:
            user_message: The user's input message

        Returns:
            The agent's response
        """
        self.conversation_history.append(ConversationMessage(role="user", content=user_message))

        # Build context from conversation history
        history_text = self._format_history()

        # Create task for this conversation turn
        task = Task(
            description=f"""
Conversation History:
{history_text}

Current user message: {user_message}

Respond to the user's message. If they are asking about:

- Requesting quotes: Use the request_quotes tool when the user gives you a
  product ID. It queries all connected sellers for that product and ranks
  the results (no money committed).
- Comparing options: Show ranked quotes from multiple sellers side-by-side
- Booking deals: Use the book_deals tool when the user gives you a product ID
  and budget. It discovers sellers, requests quotes, ranks them, and books
  the best option within budget; explain the OpenDirect process as needed.
- Open-ended inventory browsing (e.g. "what's available", "search by
  channel/price"): This chat interface cannot browse or search inventory
  without a product ID yet. Tell the user to use the `ad-buyer search`
  CLI command or the POST /products/search API endpoint to find product
  IDs first, then come back here to request quotes or book.
- Planning a campaign: Ask about objectives, budget, timeline, and channels
- General questions: Provide helpful, accurate information

Be conversational and helpful. When you use tools, summarize the results
in a user-friendly comparison format. Highlight the best options based on
the user's requirements.
""",
            expected_output="""A helpful, conversational response that:
1. Directly addresses the user's question or request
2. Provides specific information from seller agents when relevant
3. Compares options from multiple sellers when applicable
4. Asks clarifying questions if needed""",
            agent=self._chat_agent,
        )

        # Create crew for this turn
        crew = Crew(
            agents=[self._chat_agent],
            tasks=[task],
            verbose=False,
        )

        # Execute
        result = crew.kickoff()
        response = str(result)

        # Store response
        self.conversation_history.append(ConversationMessage(role="assistant", content=response))

        return response

    def _format_history(self) -> str:
        """Format conversation history for context."""
        if not self.conversation_history:
            return "(No previous messages)"

        # Keep last 10 messages for context
        recent = self.conversation_history[-10:]
        lines = []
        for msg in recent:
            prefix = "User" if msg.role == "user" else "Assistant"
            lines.append(f"{prefix}: {msg.content}")

        return "\n".join(lines)

    def clear_history(self) -> None:
        """Clear conversation history."""
        self.conversation_history = []
        self.context = {}

    def get_summary(self) -> str:
        """Get a summary of the conversation.

        Returns:
            Summary string
        """
        if not self.conversation_history:
            return "No conversation yet."

        msg_count = len(self.conversation_history)
        last_msg = self.conversation_history[-1].content[:50]
        return f"Conversation with {msg_count} messages. Last: {last_msg}..."

    def get_connected_sellers(self) -> list[dict[str, Any]]:
        """Get list of connected sellers.

        Returns:
            List of seller info dicts
        """
        return [
            {
                "url": s.url,
                "name": s.name,
                "connected": s.connected,
                "error": s.error,
                "capabilities": s.capabilities,
            }
            for s in self._sellers
        ]

    async def close(self) -> None:
        """Close the interface (per-seller clients are managed per call)."""
        return None
