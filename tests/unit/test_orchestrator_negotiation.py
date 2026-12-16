# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Tests for negotiation in the real booking path.

When a seller's quote comes back ABOVE the buyer's max_cpm ceiling but
within a configurable negotiation band (default: quote <= ceiling x 1.25,
mirroring the reference SDK's ``negotiation_band_per_mille=1250``), the
MultiSellerOrchestrator attempts a deterministic negotiation via the
seller's negotiation surface before discarding the quote:

- open at the buyer's target CPM (never above the ceiling),
- evaluate the seller's counters, accept the FIRST offer <= ceiling,
- walk after a bounded number of rounds or when the seller's best price
  stays above the ceiling,
- on agreement, book at the agreed price. Default (re-quote mode,
  ``NegotiationConfig.requote_after_agreement=True``): re-quote at the
  agreed price (``target_cpm``) and book the fresh quote, refusing to book
  unless it equals the agreed price. Book-original mode (False): book the
  ORIGINAL quote and rely on the seller striking the agreed price
  (seller-agent ``deal_service.book_deal``); locally the quote is
  re-priced to the agreed CPM so ranking and budget see that price, and
  no second quote request is made. Re-quote stays the default until the
  seller indexes accepted proposals by quote: today an outright accept
  of the buyer's opening offer is not indexed, so booking the original
  quote strikes the QUOTED price.
- after booking a negotiated quote, the struck ``final_cpm`` must equal
  the agreed price; otherwise the deal is reported as
  ``booked_price_mismatch`` (it exists on the seller) and never counted
  as a clean booking.

Money invariants under test: the buyer never offers above its ceiling,
never accepts above its ceiling, and never books above its ceiling --
in re-quote mode, even if the post-negotiation re-quote comes back high;
in book-original mode, a seller that strikes the wrong price is flagged.

Historic example from run #11 (AVAILS_GAP_STORY 7.4): Premium Display
base $15 vs a $12 ceiling with floor $10 -- bookable, but the buyer
walked. These tests use those numbers.
"""

import logging
from unittest.mock import AsyncMock, patch

import pytest

from ad_buyer.booking.quote_normalizer import QuoteNormalizer
from ad_buyer.events.models import EventType
from ad_buyer.models.deals import (
    AvailabilityInfo,
    DealResponse,
    OpenRTBParams,
    PricingInfo,
    ProductInfo,
    QuoteResponse,
    TermsInfo,
)
from ad_buyer.negotiation.models import NegotiationRound
from ad_buyer.orchestration.multi_seller import (
    DealParams,
    InventoryRequirements,
    MultiSellerOrchestrator,
    NegotiationConfig,
    _booked_price_mismatch,
)
from ad_buyer.registry.models import AgentCapability, AgentCard, TrustLevel

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SELLER_URL = "http://seller-a.example.com"
CEILING = 12.0
TARGET = 10.0

# Book-original mode: book the negotiated quote's ORIGINAL id and rely on the
# seller striking the agreed price. Not the default (see NegotiationConfig).
BOOK_ORIGINAL = NegotiationConfig(requote_after_agreement=False)


def _seller_card(agent_id: str = "seller-a", url: str = SELLER_URL) -> AgentCard:
    return AgentCard(
        agent_id=agent_id,
        name="Seller A",
        url=url,
        protocols=["a2a", "deals-api-v1"],
        capabilities=[AgentCapability(name="display", description="display inventory")],
        trust_level=TrustLevel.VERIFIED,
    )


def _quote(
    *,
    quote_id: str = "q-high",
    final_cpm: float = 15.0,
    seller_id: str = "seller-a",
    product_id: str = "prod-display-001",
) -> QuoteResponse:
    return QuoteResponse(
        quote_id=quote_id,
        status="available",
        product=ProductInfo(product_id=product_id, name="Premium Display"),
        pricing=PricingInfo(base_cpm=15.0, final_cpm=final_cpm),
        terms=TermsInfo(
            impressions=500_000,
            flight_start="2026-08-01",
            flight_end="2026-08-31",
            guaranteed=False,
        ),
        availability=AvailabilityInfo(inventory_available=True, estimated_fill_rate=0.85),
        seller_id=seller_id,
        buyer_tier="agency",
    )


def _deal(*, deal_id: str = "deal-001", quote_id: str = "q-neg", final_cpm: float = 11.5):
    return DealResponse(
        deal_id=deal_id,
        deal_type="PD",
        status="active",
        quote_id=quote_id,
        product=ProductInfo(product_id="prod-display-001", name="Premium Display"),
        pricing=PricingInfo(base_cpm=15.0, final_cpm=final_cpm),
        terms=TermsInfo(impressions=500_000, guaranteed=False),
        buyer_tier="agency",
        # An unpriced deal (final_cpm None) has no bidfloor to publish.
        openrtb_params=OpenRTBParams(id=deal_id, bidfloor=final_cpm, bidfloorcur="USD")
        if final_cpm is not None
        else None,
    )


def _round(round_number: int, buyer_price: float, seller_price: float, action: str = "counter"):
    return NegotiationRound(
        round_number=round_number,
        buyer_price=buyer_price,
        seller_price=seller_price,
        action=action,
        rationale="",
    )


def _proposal_response(
    *,
    proposal_id: str = "prop-1",
    recommendation: str = "counter",
    status: str = "counter_pending",
    proposed_price: float | None = 13.0,
) -> dict:
    counter_terms = None
    if proposed_price is not None:
        counter_terms = {
            "proposed_price": proposed_price,
            "floor_price": 10.0,
            "negotiation_id": "neg-1",
            "round_number": 1,
            "action": "counter",
        }
    return {
        "proposal_id": proposal_id,
        "recommendation": recommendation,
        "status": status,
        "counter_terms": counter_terms,
    }


def _requirements(max_cpm: float = CEILING) -> InventoryRequirements:
    return InventoryRequirements(
        media_type="display",
        deal_types=["PD"],
        max_cpm=max_cpm,
    )


def _deal_params(target_cpm: float | None = TARGET) -> DealParams:
    return DealParams(
        product_id="prod-display-001",
        deal_type="PD",
        impressions=500_000,
        flight_start="2026-08-01",
        flight_end="2026-08-31",
        target_cpm=target_cpm,
        media_type="display",
    )


@pytest.fixture
def mock_registry_client():
    client = AsyncMock()
    client.discover_sellers = AsyncMock(return_value=[_seller_card()])
    return client


@pytest.fixture
def mock_deals_client_factory():
    clients: dict[str, AsyncMock] = {}

    def factory(seller_url: str, **kwargs) -> AsyncMock:
        if seller_url not in clients:
            mock = AsyncMock()
            mock.seller_url = seller_url
            mock.request_quote = AsyncMock(return_value=None)
            mock.book_deal = AsyncMock(return_value=None)
            mock.close = AsyncMock()
            clients[seller_url] = mock
        return clients[seller_url]

    factory._clients = clients
    return factory


@pytest.fixture
def mock_event_bus():
    bus = AsyncMock()
    bus.publish = AsyncMock()
    return bus


@pytest.fixture
def mock_negotiation_client():
    client = AsyncMock()
    client.submit_proposal = AsyncMock(return_value=_proposal_response())
    client.counter_offer = AsyncMock()
    client.accept = AsyncMock(return_value={})
    client.decline = AsyncMock(return_value=None)
    return client


def _orchestrator(
    registry,
    deals_factory,
    bus,
    negotiation_client,
    config: NegotiationConfig | None = None,
) -> MultiSellerOrchestrator:
    return MultiSellerOrchestrator(
        registry_client=registry,
        deals_client_factory=deals_factory,
        event_bus=bus,
        quote_normalizer=QuoteNormalizer(),
        quote_timeout=5.0,
        negotiation_client=negotiation_client,
        negotiation_config=config or NegotiationConfig(),
    )


def _published_event_types(bus) -> list[EventType]:
    return [call.args[0].event_type for call in bus.publish.call_args_list]


# ---------------------------------------------------------------------------
# NegotiationConfig defaults
# ---------------------------------------------------------------------------


class TestNegotiationConfig:
    def test_defaults(self):
        cfg = NegotiationConfig()
        assert cfg.enabled is True
        assert cfg.band == 1.25
        assert cfg.max_rounds == 3
        # Re-quote until the seller indexes accepted proposals by quote.
        assert cfg.requote_after_agreement is True

    def test_from_settings_threads_requote_mode(self):
        from ad_buyer.config.settings import Settings

        original = NegotiationConfig.from_settings(
            Settings(negotiation_requote_after_agreement=False)
        )
        assert original.requote_after_agreement is False
        assert NegotiationConfig.from_settings(Settings()).requote_after_agreement is True


# ---------------------------------------------------------------------------
# Above ceiling, within band: negotiate then book
# ---------------------------------------------------------------------------


class TestNegotiateThenBook:
    @pytest.mark.asyncio
    async def test_above_ceiling_within_band_negotiates_and_books(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """$15 quote vs $12 ceiling: seller concedes to $11.50; buyer books it.

        Round 1 is the proposal counter ($13, above ceiling); round 2 the
        seller counters $11.50 <= ceiling; the buyer accepts and, in
        book-original mode, books the ORIGINAL quote, which the seller
        strikes at the agreed price.
        """
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=11.5)
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=BOOK_ORIGINAL,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert len(result.selection.booked_deals) == 1
        deal = result.selection.booked_deals[0]
        assert deal.pricing.final_cpm == 11.5
        assert deal.pricing.final_cpm <= CEILING

        # The booking used the ORIGINAL quote id; no second quote was requested.
        booking_request = client.book_deal.call_args.args[0]
        assert booking_request.quote_id == "q-high"
        assert client.request_quote.await_count == 1

        # The negotiation opened at the buyer's target, naming the quote.
        proposal_kwargs = mock_negotiation_client.submit_proposal.call_args.kwargs
        assert proposal_kwargs["price"] == TARGET
        assert proposal_kwargs["quote_id"] == "q-high"

        # Acceptance was signalled to the seller.
        mock_negotiation_client.accept.assert_awaited()

        # Negotiation surfaced in the result.
        assert len(result.negotiations) == 1
        assert result.negotiations[0]["outcome"] == "accepted"
        assert result.negotiations[0]["agreed_cpm"] == 11.5

    @pytest.mark.asyncio
    async def test_proposal_counter_within_ceiling_books_in_one_round(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Seller's proposal-stage counter is already <= ceiling: accept it.

        This is the degenerate single-round path that works against
        today's real seller (whose /api/v1/negotiations/messages surface
        cannot continue a fresh negotiation -- see contract gap notes).
        """
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=11.0)
        mock_negotiation_client.submit_proposal.return_value = _proposal_response(
            proposed_price=11.0
        )

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=BOOK_ORIGINAL,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert len(result.selection.booked_deals) == 1
        assert result.selection.booked_deals[0].pricing.final_cpm == 11.0
        assert client.book_deal.call_args.args[0].quote_id == "q-high"
        # No message-surface rounds were needed.
        mock_negotiation_client.counter_offer.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rate_card_seller_books_the_original_quote_at_the_agreed_price(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """A seller that prices from its rate card and ignores ``target_cpm``.

        Seller-agent #91 makes every quote come back at the tier price no
        matter what target the buyer sends, so a re-quote at the agreed price
        can never equal it. In book-original mode the buyer books the
        ORIGINAL quote id and does not ask for a second quote; a seller that
        indexed the accepted negotiation strikes the agreed price.
        """
        client = mock_deals_client_factory(SELLER_URL)
        quote_targets: list[float | None] = []

        async def rate_card_quote(request):
            # Tier price regardless of target_cpm.
            quote_targets.append(request.target_cpm)
            return _quote(quote_id="q-high", final_cpm=15.0)

        async def book_at_agreed_price(request):
            # Mirrors seller deal_service.book_deal: the agreed price is struck
            # only on the quote the negotiation was about.
            assert request.quote_id == "q-high", f"booked {request.quote_id}, not q-high"
            return _deal(quote_id="q-high", final_cpm=11.5)

        client.request_quote.side_effect = rate_card_quote
        client.book_deal.side_effect = book_at_agreed_price
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=BOOK_ORIGINAL,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert len(result.selection.booked_deals) == 1
        deal = result.selection.booked_deals[0]
        assert deal.quote_id == "q-high"
        assert deal.pricing.final_cpm == 11.5
        assert client.book_deal.call_args.args[0].quote_id == "q-high"

        # Exactly one quote request (the RFQ at the buyer's target); no re-quote.
        assert client.request_quote.await_count == 1
        assert quote_targets == [TARGET]

        # Ranking, the ceiling filter and budget accounting saw the agreed
        # price, and the pool carries one entry for the quote, re-priced.
        ranked = {nq.quote_id: nq for nq in result.ranked_quotes}
        assert ranked["q-high"].raw_cpm == 11.5
        assert ranked["q-high"].effective_cpm <= CEILING
        pool = [qr for qr in result.quote_results if qr.quote and qr.quote.quote_id == "q-high"]
        assert len(pool) == 1
        assert pool[0].quote.pricing.final_cpm == 11.5

        record = result.negotiations[0]
        assert record["outcome"] == "accepted"
        assert record["agreed_cpm"] == 11.5
        assert record["quote_cpm"] == 15.0
        assert record["requoted_quote_id"] is None

    @pytest.mark.asyncio
    async def test_rate_card_seller_in_requote_mode_refuses_rather_than_overpays(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Default (re-quote) mode against a seller-agent #91 seller.

        The re-quote at the agreed $11.50 comes back at the $15 tier price,
        so the buyer refuses to book: no deal, no overpayment. The ceiling
        guard reports first here (15 > 12); a tier price under the ceiling
        but off the agreed price is refused by the equality guard instead
        (``requote_price_mismatch``, test_negotiation_quote_correlation.py).
        Either way this is the safe failure that keeps re-quote the default
        until the seller indexes accepted proposals by quote.
        """
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.side_effect = lambda request: _quote(
            quote_id="q-high" if request.target_cpm == TARGET else "q-requote", final_cpm=15.0
        )
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        assert result.selection.failed_bookings == []
        client.book_deal.assert_not_awaited()
        assert client.request_quote.await_count == 2
        assert client.request_quote.call_args_list[1].args[0].target_cpm == 11.5
        record = result.negotiations[0]
        assert record["agreed_cpm"] == 11.5
        assert record["outcome"] == "requote_above_ceiling"
        assert record["requoted_quote_id"] is None

    @pytest.mark.asyncio
    async def test_negotiation_events_emitted(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Negotiation emits started/round/concluded in the event-bus idiom."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=11.5)
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        types = _published_event_types(mock_event_bus)
        assert EventType.NEGOTIATION_STARTED in types
        assert EventType.NEGOTIATION_ROUND in types
        assert EventType.NEGOTIATION_CONCLUDED in types


# ---------------------------------------------------------------------------
# Honest walk-aways
# ---------------------------------------------------------------------------


class TestHonestWalk:
    @pytest.mark.asyncio
    async def test_seller_refuses_to_come_down_walks(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Seller's counters never reach the ceiling: no booking, decline sent."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        mock_negotiation_client.counter_offer.side_effect = [
            _round(2, TARGET, 14.0),
            _round(3, TARGET, 13.5),
            _round(4, TARGET, 13.2),
        ]

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        client.book_deal.assert_not_awaited()
        mock_negotiation_client.decline.assert_awaited()
        assert result.negotiations[0]["outcome"] == "walked_away"

    @pytest.mark.asyncio
    async def test_round_bound_is_enforced(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """At most max_rounds seller responses: proposal + (max_rounds - 1) counters."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 14.0)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=NegotiationConfig(max_rounds=3),
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        # Proposal is round 1; the messages surface carries rounds 2..max.
        assert mock_negotiation_client.counter_offer.await_count == 2

    @pytest.mark.asyncio
    async def test_seller_reject_ends_negotiation(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """A terminal reject from the seller ends the negotiation early."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        mock_negotiation_client.counter_offer.return_value = _round(
            2, TARGET, 14.0, action="reject"
        )

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        assert mock_negotiation_client.counter_offer.await_count == 1

    @pytest.mark.asyncio
    async def test_negotiation_surface_unavailable_walks(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Seller errors on the negotiation surface: honest walk, no crash.

        This is exactly what today's real seller does on a fresh
        negotiation (404: proposals are not persisted server-side).
        """
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        mock_negotiation_client.submit_proposal.side_effect = RuntimeError("404")

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        client.book_deal.assert_not_awaited()
        assert result.negotiations[0]["outcome"] == "unavailable"


# ---------------------------------------------------------------------------
# Band gating and config gating
# ---------------------------------------------------------------------------


class TestBandAndConfigGates:
    @pytest.mark.asyncio
    async def test_quote_beyond_band_not_negotiated(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """$16 quote vs $12 ceiling x 1.25 band = $15 limit: no attempt."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=16.0)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        mock_negotiation_client.submit_proposal.assert_not_awaited()
        assert result.negotiations == []

    @pytest.mark.asyncio
    async def test_below_ceiling_books_without_negotiation(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """At/below-ceiling quotes book exactly as before -- no negotiation."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-ok", final_cpm=11.0)
        client.book_deal.return_value = _deal(quote_id="q-ok", final_cpm=11.0)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert len(result.selection.booked_deals) == 1
        mock_negotiation_client.submit_proposal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_disabled_config_restores_legacy_filter(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """negotiation disabled: above-ceiling quote is discarded, no attempt."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=NegotiationConfig(enabled=False),
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        mock_negotiation_client.submit_proposal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_max_cpm_means_no_negotiation_path(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Without a ceiling there is nothing to negotiate against."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-any", final_cpm=15.0)
        client.book_deal.return_value = _deal(quote_id="q-any", final_cpm=15.0)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(max_cpm=None),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        # Books at face value (no ceiling), never negotiates.
        assert len(result.selection.booked_deals) == 1
        mock_negotiation_client.submit_proposal.assert_not_awaited()


# ---------------------------------------------------------------------------
# Money invariants
# ---------------------------------------------------------------------------


class TestMoneyInvariants:
    @pytest.mark.asyncio
    async def test_buyer_never_offers_above_ceiling(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Every price the buyer sends is <= its ceiling, even with no target."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        mock_negotiation_client.counter_offer.return_value = _round(2, CEILING, 14.0)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(target_cpm=None),  # no target: open at ceiling
            budget=100_000.0,
            max_deals=1,
        )

        opening = mock_negotiation_client.submit_proposal.call_args.kwargs["price"]
        assert opening <= CEILING
        for call in mock_negotiation_client.counter_offer.call_args_list:
            offered = call.args[1] if len(call.args) > 1 else call.kwargs["price"]
            assert offered <= CEILING

    @pytest.mark.asyncio
    async def test_target_above_ceiling_is_clamped(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """A misconfigured target above the ceiling is clamped down to it."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(target_cpm=14.0),  # above the $12 ceiling
            budget=100_000.0,
            max_deals=1,
        )

        opening = mock_negotiation_client.submit_proposal.call_args.kwargs["price"]
        assert opening == CEILING

    @pytest.mark.asyncio
    async def test_never_books_when_requote_comes_back_above_ceiling(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Re-quote mode: agreed $11.50, re-quote returns $13: refuse."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.side_effect = [
            _quote(quote_id="q-high", final_cpm=15.0),
            _quote(quote_id="q-neg", final_cpm=13.0),  # seller reneged
        ]
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=NegotiationConfig(requote_after_agreement=True),
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        client.book_deal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_acceptance_price_never_above_ceiling(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Sanity: a seller counter above ceiling is never treated as agreed."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        # Seller "accepts" -- but at a price above the ceiling. The engine
        # echo on accept is the buyer's own price, so this is a hostile
        # seller shape; the buyer must not book it.
        mock_negotiation_client.counter_offer.return_value = _round(
            2, TARGET, 13.0, action="accept"
        )

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        client.book_deal.assert_not_awaited()


# ---------------------------------------------------------------------------
# Seller credentials on negotiation calls
# ---------------------------------------------------------------------------


class TestNegotiationSendsSellerKey:
    """The default negotiation client carries the seller's stored API key.

    Without it the seller sees an anonymous negotiation: it prices the
    proposal at the public tier, can't tie messages to the buyer that owns
    the quote, and rejects the call outright once anonymous writes are
    closed (seller-agent#153).
    """

    SELLER_A = "http://seller-a.example.com"
    SELLER_B = "http://seller-b.example.com"

    def _orch(self, tmp_path, keys: dict[str, str]) -> MultiSellerOrchestrator:
        from ad_buyer.auth.key_store import ApiKeyStore

        store = ApiKeyStore(store_path=tmp_path / "seller_keys.json")
        for url, key in keys.items():
            store.add_key(url, key)
        return MultiSellerOrchestrator(
            registry_client=AsyncMock(),
            deals_client_factory=lambda url, **kw: AsyncMock(),
            event_bus=AsyncMock(),
            quote_normalizer=QuoteNormalizer(),
            key_store=store,
            negotiation_config=NegotiationConfig(timeout_seconds=42.0),
        )

    def test_client_uses_each_sellers_key(self, tmp_path):
        orch = self._orch(tmp_path, {self.SELLER_A: "key-a", self.SELLER_B: "key-b"})
        a = orch._get_negotiation_client(self.SELLER_A)
        b = orch._get_negotiation_client(self.SELLER_B)
        assert a._build_headers()["X-API-Key"] == "key-a"
        assert b._build_headers()["X-API-Key"] == "key-b"
        assert a._timeout == 42.0

    def test_no_stored_key_sends_no_credential(self, tmp_path):
        orch = self._orch(tmp_path, {})
        client = orch._get_negotiation_client(self.SELLER_A)
        assert "X-API-Key" not in client._build_headers()

    def test_injected_client_is_used_as_is(self, tmp_path, mock_negotiation_client):
        orch = self._orch(tmp_path, {self.SELLER_A: "key-a"})
        orch._negotiation_client = mock_negotiation_client
        assert orch._get_negotiation_client(self.SELLER_A) is mock_negotiation_client

    @pytest.mark.asyncio
    async def test_proposal_request_carries_the_key(self, tmp_path, monkeypatch):
        import httpx

        import ad_buyer.negotiation.client as negotiation_client_module

        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"proposal_id": "prop-1", "recommendation": "accept"})

        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(negotiation_client_module.httpx, "AsyncClient", fake_client)

        orch = self._orch(tmp_path, {self.SELLER_A: "key-a"})
        await orch._get_negotiation_client(self.SELLER_A).submit_proposal(
            seller_url=self.SELLER_A,
            product_id="prod-1",
            deal_type="PD",
            price=10.0,
            impressions=100_000,
            start_date="2027-01-01",
            end_date="2027-01-31",
        )
        assert seen and seen[0].headers["X-API-Key"] == "key-a"

    @pytest.mark.asyncio
    async def test_negotiation_uses_the_quoting_sellers_client(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """negotiate_above_ceiling asks for the client of the seller it negotiates with.

        Guards the call site: without the seller URL the default client is
        built with no key, and every unit above would still pass.
        """
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.side_effect = [
            _quote(quote_id="q-high", final_cpm=15.0),
            _quote(quote_id="q-neg", final_cpm=11.5),
        ]
        client.book_deal.return_value = _deal(quote_id="q-neg", final_cpm=11.5)
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )

        with patch.object(
            orch, "_get_negotiation_client", wraps=orch._get_negotiation_client
        ) as spy:
            result = await orch.orchestrate(
                inventory_requirements=_requirements(),
                deal_params=_deal_params(),
                budget=100_000.0,
                max_deals=1,
            )

        assert len(result.selection.booked_deals) == 1
        spy.assert_called_once_with(SELLER_URL)


# ---------------------------------------------------------------------------
# Re-quote mode (the default): the fresh quote at the agreed price is booked
# ---------------------------------------------------------------------------


class TestRequoteMode:
    @pytest.mark.asyncio
    async def test_requotes_at_the_agreed_price_and_books_the_fresh_quote(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """``requote_after_agreement=True`` (default): re-quote at $11.50, book the FRESH quote."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.side_effect = [
            _quote(quote_id="q-high", final_cpm=15.0),
            _quote(quote_id="q-neg", final_cpm=11.5),
        ]
        client.book_deal.return_value = _deal(quote_id="q-neg", final_cpm=11.5)
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=NegotiationConfig(requote_after_agreement=True),
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert len(result.selection.booked_deals) == 1
        assert result.selection.booked_deals[0].pricing.final_cpm == 11.5

        # The booking used the fresh (negotiated) quote, not the original.
        assert client.book_deal.call_args.args[0].quote_id == "q-neg"

        # The re-quote carried the agreed price as target_cpm.
        requote = client.request_quote.call_args_list[1].args[0]
        assert requote.target_cpm == 11.5

        assert result.negotiations[0]["outcome"] == "accepted"
        assert result.negotiations[0]["requoted_quote_id"] == "q-neg"


# ---------------------------------------------------------------------------
# Post-booking guard: a negotiated deal must be struck at the agreed price
# ---------------------------------------------------------------------------


class TestBookedPriceGuard:
    """Siraj's live finding on #174: seller ``main`` indexes an accepted
    negotiation by quote only when it went through a counter-offer. When the
    seller accepts the buyer's opening proposal outright, booking the original
    quote strikes the QUOTED price, and the buyer used to record that as a
    clean booking. The deal exists, so it cannot be dropped: it is reported as
    ``booked_price_mismatch`` with both prices and the deal id, and never
    counted in ``booked_deals``.
    """

    @pytest.mark.asyncio
    async def test_outright_accept_not_indexed_is_flagged_not_booked(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Book-original mode, seller accepts the opening $10 outright, then
        strikes the quoted $15 at booking: flagged, not booked."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        # The seller never indexed the negotiation, so the booking strikes
        # the quoted price.
        client.book_deal.return_value = _deal(
            deal_id="deal-live", quote_id="q-high", final_cpm=15.0
        )
        mock_negotiation_client.submit_proposal.return_value = _proposal_response(
            recommendation="accept", status="accepted", proposed_price=None
        )

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=BOOK_ORIGINAL,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        # The negotiation itself succeeded...
        assert result.negotiations[0]["outcome"] == "accepted"
        assert result.negotiations[0]["agreed_cpm"] == TARGET
        # ...and the original quote was booked...
        assert client.book_deal.call_args.args[0].quote_id == "q-high"
        # ...but at the wrong price, so it is NOT a clean booking.
        assert result.selection.booked_deals == []
        assert len(result.selection.failed_bookings) == 1
        entry = result.selection.failed_bookings[0]
        assert entry["error_code"] == "booked_price_mismatch"
        assert entry["quote_id"] == "q-high"
        assert entry["deal_id"] == "deal-live"
        assert entry["agreed_cpm"] == TARGET
        assert entry["struck_cpm"] == 15.0
        assert entry["max_cpm"] == CEILING
        assert "15.00" in entry["error"] and "10.00" in entry["error"]
        # No DEAL_BOOKED event for a deal at a price nobody agreed to.
        assert EventType.DEAL_BOOKED not in _published_event_types(mock_event_bus)

    @pytest.mark.asyncio
    async def test_indexing_seller_books_cleanly(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Book-original mode, seller strikes the agreed price: a clean booking."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=11.5)
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=BOOK_ORIGINAL,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert len(result.selection.booked_deals) == 1
        assert result.selection.booked_deals[0].pricing.final_cpm == 11.5
        assert result.selection.failed_bookings == []
        assert EventType.DEAL_BOOKED in _published_event_types(mock_event_bus)

    @pytest.mark.asyncio
    async def test_unpriced_booking_of_a_negotiated_quote_is_flagged(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Fail closed: a deal with no ``final_cpm`` cannot be at the agreed price."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-high", final_cpm=15.0)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=None)
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=BOOK_ORIGINAL,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert result.selection.booked_deals == []
        entry = result.selection.failed_bookings[0]
        assert entry["error_code"] == "booked_price_mismatch"
        assert entry["struck_cpm"] is None
        assert entry["agreed_cpm"] == 11.5

    @pytest.mark.asyncio
    async def test_requote_mode_mismatch_after_booking_is_flagged_too(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Default mode: the fresh quote equalled $11.50, but the seller struck
        $11.90 at booking. Under the ceiling, so only the guard catches it."""
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.side_effect = [
            _quote(quote_id="q-high", final_cpm=15.0),
            _quote(quote_id="q-neg", final_cpm=11.5),
        ]
        client.book_deal.return_value = _deal(quote_id="q-neg", final_cpm=11.9)
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)

        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )
        result = await orch.orchestrate(
            inventory_requirements=_requirements(),
            deal_params=_deal_params(),
            budget=100_000.0,
            max_deals=1,
        )

        assert 11.9 <= CEILING
        assert result.selection.booked_deals == []
        entry = result.selection.failed_bookings[0]
        assert entry["error_code"] == "booked_price_mismatch"
        assert entry["quote_id"] == "q-neg"
        assert entry["agreed_cpm"] == 11.5
        assert entry["struck_cpm"] == 11.9

    @pytest.mark.asyncio
    async def test_flagged_deal_takes_the_slot(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """The mispriced deal exists, so no other quote is booked in its place."""
        client = mock_deals_client_factory(SELLER_URL)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=15.0)
        normalizer = QuoteNormalizer()
        ranked = [
            normalizer.normalize_quote(_quote(quote_id="q-high", final_cpm=11.5), "PD"),
            normalizer.normalize_quote(_quote(quote_id="q-other", final_cpm=11.8), "PD"),
        ]
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
            config=BOOK_ORIGINAL,
        )

        selection = await orch.select_and_book(
            ranked_quotes=ranked,
            budget=100_000.0,
            count=1,
            quote_seller_map={"q-high": SELLER_URL, "q-other": SELLER_URL},
            agreed_cpms={"q-high": 11.5},
            max_cpm=CEILING,
        )

        assert selection.booked_deals == []
        assert [e["error_code"] for e in selection.failed_bookings] == ["booked_price_mismatch"]
        assert client.book_deal.await_count == 1
        assert client.book_deal.call_args.args[0].quote_id == "q-high"

    @pytest.mark.asyncio
    async def test_non_negotiated_quotes_are_not_checked(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Only negotiated quotes carry an agreed price; the rest book as before."""
        client = mock_deals_client_factory(SELLER_URL)
        client.book_deal.return_value = _deal(quote_id="q-plain", final_cpm=None)
        ranked = [
            QuoteNormalizer().normalize_quote(_quote(quote_id="q-plain", final_cpm=11.0), "PD")
        ]
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )

        selection = await orch.select_and_book(
            ranked_quotes=ranked,
            budget=100_000.0,
            count=1,
            quote_seller_map={"q-plain": SELLER_URL},
            agreed_cpms={},
            max_cpm=CEILING,
        )

        assert len(selection.booked_deals) == 1
        assert selection.failed_bookings == []

    # -- Budget reservation for a mispriced deal (round 3, after #163) ------
    #
    # The deal exists at the struck price, so that is what the budget has
    # committed: struck CPM x impressions / 1000 (500k impressions here), not
    # the agreed price's commitment and not the minimum spend. Siraj's live
    # run on the merged tree: a $3,400 deal struck at $6.80 reserved $0, and
    # a second seller then booked $3,000 against the same $4,000 budget.

    @pytest.mark.asyncio
    async def test_mismatch_reserves_the_struck_cost_not_the_agreed(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        client = mock_deals_client_factory(SELLER_URL)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=15.0)
        ranked = [
            QuoteNormalizer().normalize_quote(_quote(quote_id="q-high", final_cpm=11.5), "PD")
        ]
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )

        selection = await orch.select_and_book(
            ranked_quotes=ranked,
            budget=100_000.0,
            count=1,
            quote_seller_map={"q-high": SELLER_URL},
            agreed_cpms={"q-high": 11.5},
            max_cpm=CEILING,
        )

        entry = selection.failed_bookings[0]
        assert entry["error_code"] == "booked_price_mismatch"
        # 15.00 x 500,000 / 1000 = 7,500 (struck), not 5,750 (agreed), not 0.
        assert entry["reserved_spend"] == 7_500.0
        assert entry["over_budget"] is False
        assert selection.remaining_budget == pytest.approx(100_000.0 - 7_500.0)
        # Not a clean booking, so not spend either.
        assert selection.total_spend == 0.0
        assert selection.booked_deals == []

    @pytest.mark.asyncio
    async def test_mismatch_over_remaining_budget_is_flagged_and_still_recorded(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
        caplog,
    ):
        """The agreed commitment ($5,750) cleared a $6,000 budget; the seller
        struck $15, so the deal costs $7,500. It exists: record it, reserve
        it, flag the overrun and say so at WARNING."""
        client = mock_deals_client_factory(SELLER_URL)
        client.book_deal.return_value = _deal(
            deal_id="deal-over", quote_id="q-high", final_cpm=15.0
        )
        ranked = [
            QuoteNormalizer().normalize_quote(_quote(quote_id="q-high", final_cpm=11.5), "PD")
        ]
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )

        with caplog.at_level(logging.WARNING, logger="ad_buyer.orchestration.multi_seller"):
            selection = await orch.select_and_book(
                ranked_quotes=ranked,
                budget=6_000.0,
                count=1,
                quote_seller_map={"q-high": SELLER_URL},
                agreed_cpms={"q-high": 11.5},
                max_cpm=CEILING,
            )

        assert client.book_deal.await_count == 1
        assert len(selection.failed_bookings) == 1
        entry = selection.failed_bookings[0]
        assert entry["error_code"] == "booked_price_mismatch"
        assert entry["deal_id"] == "deal-over"
        assert entry["reserved_spend"] == 7_500.0
        assert entry["over_budget"] is True
        assert selection.remaining_budget == pytest.approx(6_000.0 - 7_500.0)
        over_budget_warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "over budget" in r.getMessage()
        ]
        assert len(over_budget_warnings) == 1
        assert "deal-over" in over_budget_warnings[0].getMessage()
        assert "7500.00" in over_budget_warnings[0].getMessage()

    @pytest.mark.asyncio
    async def test_second_quote_in_the_same_call_sees_the_reduced_budget(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Siraj's $6,400-against-$4,000 run, in miniature: a $10,000 budget,
        two slots, a mispriced $7,500 deal first. The $5,900 second quote
        must be refused on the $2,500 that is left, not booked."""
        client = mock_deals_client_factory(SELLER_URL)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=15.0)
        normalizer = QuoteNormalizer()
        ranked = [
            normalizer.normalize_quote(_quote(quote_id="q-high", final_cpm=11.5), "PD"),
            normalizer.normalize_quote(_quote(quote_id="q-other", final_cpm=11.8), "PD"),
        ]
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )

        selection = await orch.select_and_book(
            ranked_quotes=ranked,
            budget=10_000.0,
            count=2,
            quote_seller_map={"q-high": SELLER_URL, "q-other": SELLER_URL},
            agreed_cpms={"q-high": 11.5},
            max_cpm=CEILING,
        )

        assert selection.booked_deals == []
        assert [e["error_code"] for e in selection.failed_bookings] == [
            "booked_price_mismatch",
            "budget_exceeded",
        ]
        assert selection.failed_bookings[1]["quote_id"] == "q-other"
        assert "5,900.00" in selection.failed_bookings[1]["error"]
        assert "2,500.00" in selection.failed_bookings[1]["error"]
        # Only the mispriced deal reached the seller.
        assert client.book_deal.await_count == 1
        assert selection.remaining_budget == pytest.approx(2_500.0)

    @pytest.mark.asyncio
    async def test_mismatch_is_reserved_once_not_agreed_plus_struck(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """The agreed commitment is checked before booking but never deducted,
        so the struck cost is the quote's only reservation: the budget drops
        by exactly ``reserved_spend``, not by agreed + struck."""
        client = mock_deals_client_factory(SELLER_URL)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=15.0)
        ranked = [
            QuoteNormalizer().normalize_quote(_quote(quote_id="q-high", final_cpm=11.5), "PD")
        ]
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )

        budget = 20_000.0
        selection = await orch.select_and_book(
            ranked_quotes=ranked,
            budget=budget,
            count=1,
            quote_seller_map={"q-high": SELLER_URL},
            agreed_cpms={"q-high": 11.5},
            max_cpm=CEILING,
        )

        entry = selection.failed_bookings[0]
        assert budget - selection.remaining_budget == pytest.approx(entry["reserved_spend"])
        assert entry["reserved_spend"] == 7_500.0
        assert selection.remaining_budget != pytest.approx(budget - 5_750.0 - 7_500.0)

    @pytest.mark.asyncio
    async def test_unpriced_mismatch_reserves_the_commitment_that_was_checked(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """An unpriced deal can't be costed at a struck price; reserve the
        agreed commitment ($5,750) rather than nothing."""
        client = mock_deals_client_factory(SELLER_URL)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=None)
        ranked = [
            QuoteNormalizer().normalize_quote(_quote(quote_id="q-high", final_cpm=11.5), "PD")
        ]
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )

        selection = await orch.select_and_book(
            ranked_quotes=ranked,
            budget=100_000.0,
            count=1,
            quote_seller_map={"q-high": SELLER_URL},
            agreed_cpms={"q-high": 11.5},
            max_cpm=CEILING,
        )

        entry = selection.failed_bookings[0]
        assert entry["error_code"] == "booked_price_mismatch"
        assert entry["struck_cpm"] is None
        assert entry["reserved_spend"] == 5_750.0
        assert entry["over_budget"] is False
        assert selection.remaining_budget == pytest.approx(100_000.0 - 5_750.0)

    @pytest.mark.asyncio
    async def test_struck_below_the_agreed_price_is_flagged_and_reserves_the_struck_cost(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        """Both directions are a mismatch (Siraj's surviving ``!=`` -> ``>``
        mutant): a deal struck at $11.00 against $11.50 agreed is flagged,
        and reserves its own $5,500, not the agreed $5,750."""
        client = mock_deals_client_factory(SELLER_URL)
        client.book_deal.return_value = _deal(quote_id="q-high", final_cpm=11.0)
        ranked = [
            QuoteNormalizer().normalize_quote(_quote(quote_id="q-high", final_cpm=11.5), "PD")
        ]
        orch = _orchestrator(
            mock_registry_client,
            mock_deals_client_factory,
            mock_event_bus,
            mock_negotiation_client,
        )

        selection = await orch.select_and_book(
            ranked_quotes=ranked,
            budget=100_000.0,
            count=1,
            quote_seller_map={"q-high": SELLER_URL},
            agreed_cpms={"q-high": 11.5},
            max_cpm=CEILING,
        )

        assert selection.booked_deals == []
        entry = selection.failed_bookings[0]
        assert entry["error_code"] == "booked_price_mismatch"
        assert entry["struck_cpm"] == 11.0
        assert entry["reserved_spend"] == 5_500.0
        assert selection.remaining_budget == pytest.approx(100_000.0 - 5_500.0)


class TestBookedPriceMismatchHelper:
    """The comparison is on integer micros, like the re-quote equality guard."""

    def test_exact_agreed_price_is_not_a_mismatch(self):
        assert _booked_price_mismatch(11.5, _deal(final_cpm=11.5), CEILING) is None

    def test_ragged_price_round_tripped_through_micros_matches(self):
        # 34/3 = 11.333333333333334 -> 11_333_333 micros -> 11.333333 on the wire.
        assert _booked_price_mismatch(34 / 3, _deal(final_cpm=11.333333), CEILING) is None

    def test_one_micro_is_a_mismatch(self):
        reason = _booked_price_mismatch(34 / 3, _deal(final_cpm=11.333334), CEILING)
        assert reason is not None and "needs reconciliation" in reason

    def test_unpriced_deal_is_a_mismatch(self):
        reason = _booked_price_mismatch(11.5, _deal(final_cpm=None), CEILING)
        assert reason is not None and "unpriced" in reason

    def test_struck_above_ceiling_is_a_mismatch_even_when_agreed(self):
        # Defensive: unreachable while the walk guard keeps agreed <= ceiling.
        reason = _booked_price_mismatch(13.0, _deal(final_cpm=13.0), CEILING)
        assert reason is not None and "ceiling" in reason

    def test_no_ceiling_given_checks_equality_only(self):
        assert _booked_price_mismatch(13.0, _deal(final_cpm=13.0), None) is None
