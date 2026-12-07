"""The booking budget is enforced on CPM x impressions, not just minimum spend.

select_and_book used to check only ``minimum_spend`` (almost always 0) and
recorded that as the spend, so any booking fitted any budget: chat booked
500,000 impressions at $6.80 CPM ($3,400) against a $50 budget and
reported "Total spend: $0.00".
"""

from unittest.mock import AsyncMock

import pytest

from ad_buyer.booking.quote_normalizer import NormalizedQuote, QuoteNormalizer
from ad_buyer.models.deals import (
    DealResponse,
    PricingInfo,
    ProductInfo,
    QuoteResponse,
    TermsInfo,
)
from ad_buyer.orchestration.multi_seller import MultiSellerOrchestrator, _deal_cost


def _quote(quote_id: str, cpm: float | None, impressions: int | None, minimum_spend=0.0):
    return NormalizedQuote(
        seller_id=f"seller-{quote_id}",
        quote_id=quote_id,
        raw_cpm=cpm,
        effective_cpm=cpm,
        deal_type="PD",
        fee_estimate=0.0,
        minimum_spend=minimum_spend,
        score=90.0,
        impressions=impressions,
    )


def _deal(quote_id: str, cpm: float, impressions: int | None) -> DealResponse:
    return DealResponse(
        deal_id=f"DEAL-{quote_id}",
        deal_type="PD",
        status="booked",
        quote_id=quote_id,
        product=ProductInfo(product_id="prod-1", name="Display"),
        pricing=PricingInfo(base_cpm=cpm, final_cpm=cpm),
        terms=TermsInfo(impressions=impressions),
    )


@pytest.fixture
def clients():
    return {}


@pytest.fixture
def orchestrator(clients):
    def factory(seller_url: str, **kwargs):
        if seller_url not in clients:
            mock = AsyncMock()
            mock.book_deal = AsyncMock()
            clients[seller_url] = mock
        return clients[seller_url]

    bus = AsyncMock()
    return MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=factory,
        event_bus=bus,
        quote_normalizer=QuoteNormalizer(),
    )


def _url(quote_id: str) -> str:
    return f"http://{quote_id}.example.com"


async def _book(orchestrator, clients, quotes, budget, count=5, booked=None):
    for q in quotes:
        deal = (booked or {}).get(q.quote_id) or _deal(q.quote_id, q.raw_cpm or 0.0, q.impressions)
        orchestrator._deals_client_factory(_url(q.quote_id)).book_deal.return_value = deal
    return await orchestrator.select_and_book(
        ranked_quotes=quotes,
        budget=budget,
        count=count,
        quote_seller_map={q.quote_id: _url(q.quote_id) for q in quotes},
    )


class TestDealCost:
    def test_cost(self):
        assert _deal_cost(6.8, 500_000) == 3400.0

    @pytest.mark.parametrize(("cpm", "impressions"), [(None, 1000), (6.8, None), (6.8, 0)])
    def test_unknown(self, cpm, impressions):
        assert _deal_cost(cpm, impressions) is None


class TestNormalizerCarriesImpressions:
    def test_impressions_from_quote_terms(self):
        quote = QuoteResponse(
            quote_id="q1",
            status="available",
            product=ProductInfo(product_id="prod-1", name="Display"),
            pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8),
            terms=TermsInfo(impressions=500_000),
        )
        assert QuoteNormalizer().normalize_quote(quote, "PD").impressions == 500_000


class TestSelectAndBookBudget:
    @pytest.mark.asyncio
    async def test_over_budget_quote_is_not_booked(self, orchestrator, clients):
        selection = await _book(orchestrator, clients, [_quote("q1", 6.8, 500_000)], budget=50.0)

        assert selection.booked_deals == []
        clients[_url("q1")].book_deal.assert_not_called()
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"
        assert "3,400.00" in selection.failed_bookings[0]["error"]
        assert selection.total_spend == 0.0
        assert selection.remaining_budget == 50.0

    @pytest.mark.asyncio
    async def test_within_budget_books_and_tracks_real_spend(self, orchestrator, clients):
        selection = await _book(orchestrator, clients, [_quote("q1", 6.8, 500_000)], budget=5_000.0)

        assert [d.deal_id for d in selection.booked_deals] == ["DEAL-q1"]
        assert selection.total_spend == 3400.0
        assert selection.remaining_budget == 1600.0

    @pytest.mark.asyncio
    async def test_exact_budget_is_allowed(self, orchestrator, clients):
        selection = await _book(orchestrator, clients, [_quote("q1", 6.8, 500_000)], budget=3400.0)
        assert len(selection.booked_deals) == 1

    @pytest.mark.asyncio
    async def test_budget_is_shared_across_deals(self, orchestrator, clients):
        quotes = [_quote("q1", 10.0, 300_000), _quote("q2", 10.0, 300_000)]  # $3,000 each
        selection = await _book(orchestrator, clients, quotes, budget=5_000.0)

        assert [d.deal_id for d in selection.booked_deals] == ["DEAL-q1"]
        assert selection.failed_bookings[0]["quote_id"] == "q2"
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"
        assert selection.total_spend == 3000.0

    @pytest.mark.asyncio
    async def test_spend_uses_confirmed_terms(self, orchestrator, clients):
        # The seller confirms a lower CPM than quoted: spend follows the deal.
        selection = await _book(
            orchestrator,
            clients,
            [_quote("q1", 10.0, 100_000)],
            budget=5_000.0,
            booked={"q1": _deal("q1", 8.0, 100_000)},
        )
        assert selection.total_spend == 800.0

    @pytest.mark.asyncio
    async def test_unknown_volume_keeps_minimum_spend_behaviour(self, orchestrator, clients):
        # No impressions on the quote: cost can't be computed, so only the
        # minimum spend is checked, as before.
        selection = await _book(
            orchestrator, clients, [_quote("q1", 6.8, None, minimum_spend=20.0)], budget=50.0
        )
        assert len(selection.booked_deals) == 1
        assert selection.total_spend == 20.0
