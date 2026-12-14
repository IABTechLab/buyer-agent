# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Tests for the chat interface's thin canonical booking wrappers.

The chat agent's booking tools must be thin calls into the canonical
MultiSellerOrchestrator pipeline — no bespoke seller-protocol dialect,
no locally minted deal ids. The four former inline tools
(MultiSellerSearchTool, CallSellerToolTool, BookPGDealTool,
CreatePMPDealTool) are deleted and must stay dead.
"""

import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from ad_buyer.interfaces.chat import main as chat_main
from ad_buyer.interfaces.chat.main import (
    BookDealsTool,
    ChatInterface,
    RequestQuotesTool,
    SellerConnection,
    _ConfiguredSellersRegistry,
)
from ad_buyer.models.deals import DealResponse, PricingInfo, ProductInfo, TermsInfo
from ad_buyer.orchestration.multi_seller import (
    DealSelection,
    MultiSellerOrchestrator,
    OrchestrationResult,
)
from ad_buyer.registry.models import TrustLevel

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seller_deal(deal_id: str = "SLR-DEAL-CHAT-01") -> DealResponse:
    return DealResponse(
        deal_id=deal_id,
        deal_type="PD",
        status="active",
        quote_id="SLR-QUOTE-CHAT-01",
        product=ProductInfo(product_id="prod-1", name="Prod 1"),
        pricing=PricingInfo(base_cpm=12.0, final_cpm=12.0),
        terms=TermsInfo(impressions=250_000),
    )


def _orchestration_result() -> OrchestrationResult:
    return OrchestrationResult(
        discovered_sellers=[MagicMock(agent_id="seller-1")],
        quote_results=[],
        ranked_quotes=[],
        selection=DealSelection(
            booked_deals=[_seller_deal()],
            failed_bookings=[],
            total_spend=3_000.0,
            remaining_budget=0.0,
        ),
    )


@pytest.fixture
def mock_orchestrator() -> AsyncMock:
    orch = AsyncMock(spec=MultiSellerOrchestrator)
    orch.orchestrate.return_value = _orchestration_result()
    return orch


# ---------------------------------------------------------------------------
# BookDealsTool: thin delegate to orchestrator.orchestrate
# ---------------------------------------------------------------------------


class TestBookDealsTool:
    @pytest.mark.asyncio
    async def test_delegates_to_canonical_orchestrator(self, mock_orchestrator):
        tool = BookDealsTool(orchestrator=mock_orchestrator)

        result = await tool._arun(
            product_id="prod-1",
            budget=3_000.0,
            impressions=250_000,
            media_type="ctv",
            deal_type="PG",
            max_cpm=15.0,
        )

        assert mock_orchestrator.orchestrate.call_count == 1
        kwargs = mock_orchestrator.orchestrate.call_args.kwargs
        assert kwargs["budget"] == 3_000.0
        assert kwargs["max_deals"] == 1
        assert kwargs["inventory_requirements"].media_type == "ctv"
        assert kwargs["inventory_requirements"].max_cpm == 15.0
        assert kwargs["deal_params"].product_id == "prod-1"
        assert kwargs["deal_params"].impressions == 250_000

        # Seller-issued identifiers surface in the conversational output.
        assert "SLR-DEAL-CHAT-01" in result
        assert "seller-issued" in result
        assert "order_pending" not in result

    @pytest.mark.asyncio
    async def test_no_deals_booked_reported_plainly(self, mock_orchestrator):
        mock_orchestrator.orchestrate.return_value = OrchestrationResult(
            discovered_sellers=[],
            quote_results=[],
            ranked_quotes=[],
            selection=DealSelection(
                booked_deals=[],
                failed_bookings=[{"quote_id": "q1", "error": "budget"}],
                total_spend=0.0,
                remaining_budget=500.0,
            ),
        )
        tool = BookDealsTool(orchestrator=mock_orchestrator)

        result = await tool._arun(product_id="prod-1", budget=500.0, impressions=1_000)

        assert "No deals were booked" in result
        assert "Failed bookings" in result


# ---------------------------------------------------------------------------
# RequestQuotesTool: preview only, never books
# ---------------------------------------------------------------------------


class TestRequestQuotesTool:
    @pytest.mark.asyncio
    async def test_runs_discover_quote_rank_but_never_books(self, mock_orchestrator):
        mock_orchestrator.discover_sellers.return_value = [MagicMock(agent_id="s1")]
        mock_orchestrator.request_quotes_parallel.return_value = []
        mock_orchestrator.evaluate_and_rank.return_value = []
        tool = RequestQuotesTool(orchestrator=mock_orchestrator)

        await tool._arun(product_id="prod-1", impressions=100_000)

        mock_orchestrator.discover_sellers.assert_called_once()
        mock_orchestrator.request_quotes_parallel.assert_called_once()
        mock_orchestrator.evaluate_and_rank.assert_called_once()
        mock_orchestrator.select_and_book.assert_not_called()
        mock_orchestrator.orchestrate.assert_not_called()


# ---------------------------------------------------------------------------
# media_type: chat vocabulary -> shared pricing MediaType on the wire
# ---------------------------------------------------------------------------


class TestChatMediaTypeReachesWireAsSharedEnum:
    """Quotes and deals validate media_type against digital | ctv | linear_tv.

    The tools default to "display" (and the LLM may pass "display", "video" or
    "mobile"), which the shared MediaType rejects, so every chat quote failed
    with "'display' is not a valid MediaType". The wire value is now mapped
    the way DealBookingFlow maps it; discovery keeps the chat vocabulary.
    """

    CASES = [
        (None, "display", "digital"),  # tool default
        ("display", "display", "digital"),
        ("video", "video", "digital"),
        ("mobile_app", "mobile_app", "digital"),
        ("native", "native", "digital"),
        ("ctv", "ctv", "ctv"),
        # LLMs send any case and stray spaces.
        ("Mobile", "mobile", "digital"),
        ("Display", "display", "digital"),
        (" CTV ", "ctv", "ctv"),
        # An empty value is "not given": the display default, not an error.
        ("", "display", "digital"),
        ("   ", "display", "digital"),
        # Other words for CTV.
        ("Connected TV", "ctv", "ctv"),
        ("connected_tv", "ctv", "ctv"),
        ("OTT", "ctv", "ctv"),
    ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("given", "channel", "wire"), CASES)
    async def test_request_quotes(self, mock_orchestrator, given, channel, wire):
        from ad_buyer.clients.contract_mappers import MediaType

        mock_orchestrator.discover_sellers.return_value = [MagicMock(agent_id="s1")]
        mock_orchestrator.request_quotes_parallel.return_value = []
        mock_orchestrator.evaluate_and_rank.return_value = []
        kwargs = {"media_type": given} if given is not None else {}

        await RequestQuotesTool(orchestrator=mock_orchestrator)._arun(
            product_id="prod-1", impressions=100_000, **kwargs
        )

        deal_params = mock_orchestrator.request_quotes_parallel.call_args.args[1]
        assert deal_params.media_type == wire
        assert MediaType(deal_params.media_type)  # accepted by the shared enum
        assert deal_params.channel == channel
        requirements = mock_orchestrator.discover_sellers.call_args.args[0]
        assert requirements.media_type == channel

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("given", "channel", "wire"), CASES)
    async def test_book_deals(self, mock_orchestrator, given, channel, wire):
        kwargs = {"media_type": given} if given is not None else {}

        await BookDealsTool(orchestrator=mock_orchestrator)._arun(
            product_id="prod-1", budget=1_000.0, impressions=100_000, **kwargs
        )

        call = mock_orchestrator.orchestrate.call_args.kwargs
        assert call["deal_params"].media_type == wire
        assert call["deal_params"].channel == channel
        assert call["inventory_requirements"].media_type == channel

    REFUSED = [
        ("linear", "Linear TV can't be booked from chat"),
        ("linear_tv", "Linear TV can't be booked from chat"),
        ("Linear TV", "Linear TV can't be booked from chat"),
        ("broadcast", "Linear TV can't be booked from chat"),
        ("audio", "Unsupported media type 'audio'"),
        ("dispaly", "Unsupported media type 'dispaly'"),
    ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("given", "reply"), REFUSED)
    async def test_linear_and_unknown_are_refused_not_sent_as_digital(
        self, mock_orchestrator, given, reply
    ):
        quoted = await RequestQuotesTool(orchestrator=mock_orchestrator)._arun(
            product_id="prod-1", impressions=100_000, media_type=given
        )
        booked = await BookDealsTool(orchestrator=mock_orchestrator)._arun(
            product_id="prod-1", budget=1_000.0, impressions=100_000, media_type=given
        )
        assert reply in quoted and reply in booked
        mock_orchestrator.discover_sellers.assert_not_called()
        mock_orchestrator.request_quotes_parallel.assert_not_called()
        mock_orchestrator.orchestrate.assert_not_called()

    def test_help_text_offers_only_what_chat_can_book(self):
        from ad_buyer.interfaces.chat.main import _MEDIA_TYPE_HELP

        assert "mobile_app" in _MEDIA_TYPE_HELP
        assert "linear_tv" not in _MEDIA_TYPE_HELP


# ---------------------------------------------------------------------------
# Configured-sellers registry adapter
# ---------------------------------------------------------------------------


class TestConfiguredSellersRegistry:
    @pytest.mark.asyncio
    async def test_only_connected_sellers_become_agent_cards(self):
        sellers = [
            SellerConnection(url="http://a.test", name="A", connected=True),
            SellerConnection(url="http://b.test", name="B", connected=False),
        ]
        registry = _ConfiguredSellersRegistry(sellers)

        cards = await registry.discover_sellers()

        assert len(cards) == 1
        assert cards[0].url == "http://a.test"
        assert cards[0].trust_level == TrustLevel.VERIFIED


# ---------------------------------------------------------------------------
# The four rival inline tools stay dead
# ---------------------------------------------------------------------------


class TestRivalChatToolsStayDead:
    def test_inline_booking_tools_deleted(self):
        for name in (
            "MultiSellerSearchTool",
            "CallSellerToolTool",
            "BookPGDealTool",
            "CreatePMPDealTool",
        ):
            assert not hasattr(chat_main, name), (
                f"{name} is a deleted rival booking path; "
                "chat must book through the canonical orchestrator wrappers."
            )


# ---------------------------------------------------------------------------
# Per-turn prompt must only reference tools that still exist
# ---------------------------------------------------------------------------


class TestPerTurnPromptMatchesRealTools:
    def test_prompt_does_not_reference_deleted_search_all_sellers_tool(self):
        """search_all_sellers was deleted in July; the per-turn task prompt
        must not instruct the LLM to use it. Guards against reintroduction."""
        source = inspect.getsource(ChatInterface.process_message)

        assert "search_all_sellers" not in source

    def test_prompt_references_the_two_real_tools(self):
        source = inspect.getsource(ChatInterface.process_message)

        assert "request_quotes" in source
        assert "book_deals" in source


def test_nothing_booked_reply_says_why_each_seller_gave_no_quote():
    from ad_buyer.interfaces.chat.main import _format_orchestration_result
    from ad_buyer.orchestration.multi_seller import (
        DealSelection,
        OrchestrationResult,
        SellerQuoteResult,
    )

    result = OrchestrationResult(
        discovered_sellers=[MagicMock()],
        quote_results=[
            SellerQuoteResult(
                seller_id="seller-a",
                seller_url="http://a",
                quote=None,
                deal_type="PG",
                error="media_type_not_supported: product 'prod-nbc' is linear TV, ...",
            )
        ],
        ranked_quotes=[],
        selection=DealSelection(
            booked_deals=[], failed_bookings=[], total_spend=0.0, remaining_budget=1_000.0
        ),
    )

    reply = _format_orchestration_result(result)

    assert "No deals were booked." in reply
    assert "seller-a: media_type_not_supported: product 'prod-nbc' is linear TV" in reply


# ---------------------------------------------------------------------------
# ChatInterface honors CREW_MEMORY_ENABLED
# ---------------------------------------------------------------------------


class TestChatAgentMemorySetting:
    """The chat agent must follow ``settings.crew_memory_enabled`` like every
    other agent. Hardcoding ``memory=True`` attaches CrewAI memory even when the
    operator turned it off, and that memory needs an OpenAI key for embeddings,
    so every chat turn logs failed OpenAI calls on an Anthropic-only install."""

    def _chat(self, monkeypatch, enabled: bool) -> ChatInterface:
        monkeypatch.setattr(chat_main.settings, "crew_memory_enabled", enabled)
        monkeypatch.setattr(chat_main.settings, "anthropic_api_key", "sk-ant-test")
        monkeypatch.setattr(ChatInterface, "_initialize_sellers", lambda self: None)
        return ChatInterface()

    def test_memory_off_when_disabled(self, monkeypatch):
        assert not self._chat(monkeypatch, enabled=False)._chat_agent.memory

    def test_memory_on_when_enabled(self, monkeypatch):
        assert self._chat(monkeypatch, enabled=True)._chat_agent.memory
