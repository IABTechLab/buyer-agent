"""A buyer target above the seller's own price must not become the deal price.

seller-agent's quote engine adopts an "acceptable" target_cpm as the quoted
price, even when its tier price is lower. Chat sends the ceiling as the
target, so on main a $15 ceiling booked at $15.00 a product the seller
prices at $6.80.
"""

from unittest.mock import AsyncMock

import pytest

from ad_buyer.booking.quote_normalizer import QuoteNormalizer
from ad_buyer.models.deals import PricingInfo, ProductInfo, QuoteResponse, TermsInfo
from ad_buyer.orchestration.multi_seller import DealParams, MultiSellerOrchestrator
from ad_buyer.registry.models import AgentCard, TrustLevel

SELLER_URL = "http://seller.example.com"


def _quote(quote_id: str, cpm: float | None) -> QuoteResponse:
    return QuoteResponse(
        quote_id=quote_id,
        status="available",
        product=ProductInfo(product_id="prod-1", name="Display"),
        pricing=PricingInfo(base_cpm=8.0, final_cpm=cpm),
        terms=TermsInfo(impressions=500_000),
    )


@pytest.fixture
def client():
    mock = AsyncMock()
    mock.request_quote = AsyncMock()
    return mock


@pytest.fixture
def orchestrator(client):
    return MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=lambda url, **kw: client,
        event_bus=AsyncMock(),
        quote_normalizer=QuoteNormalizer(),
    )


async def _quote_once(orchestrator, target_cpm):
    seller = AgentCard(
        agent_id="s1", name="Seller", url=SELLER_URL, trust_level=TrustLevel.VERIFIED
    )
    params = DealParams(
        product_id="prod-1",
        deal_type="PD",
        impressions=500_000,
        flight_start="2027-01-10",
        flight_end="2027-01-31",
        target_cpm=target_cpm,
        media_type="digital",
    )
    [result] = await orchestrator.request_quotes_parallel([seller], params)
    return result


def _sent_targets(client) -> list:
    return [call.args[0].target_cpm for call in client.request_quote.call_args_list]


class TestTargetOverpayGuard:
    @pytest.mark.asyncio
    async def test_target_above_own_price_uses_own_price(self, orchestrator, client):
        client.request_quote.side_effect = [_quote("qt-target", 15.0), _quote("qt-own", 6.8)]

        result = await _quote_once(orchestrator, target_cpm=15.0)

        assert result.quote.quote_id == "qt-own"
        assert result.quote.pricing.final_cpm == 6.8
        assert _sent_targets(client) == [15.0, None]

    @pytest.mark.asyncio
    async def test_target_below_own_price_is_kept(self, orchestrator, client):
        # The target lowered the price: the untargeted price is higher, keep the target.
        client.request_quote.side_effect = [_quote("qt-target", 5.0), _quote("qt-own", 6.8)]

        result = await _quote_once(orchestrator, target_cpm=5.0)

        assert result.quote.quote_id == "qt-target"

    @pytest.mark.asyncio
    async def test_quote_not_at_target_needs_no_second_request(self, orchestrator, client):
        client.request_quote.return_value = _quote("qt-1", 6.8)

        result = await _quote_once(orchestrator, target_cpm=15.0)

        assert result.quote.quote_id == "qt-1"
        assert client.request_quote.await_count == 1

    @pytest.mark.asyncio
    async def test_no_target_needs_no_second_request(self, orchestrator, client):
        client.request_quote.return_value = _quote("qt-1", 6.8)

        await _quote_once(orchestrator, target_cpm=None)

        assert client.request_quote.await_count == 1

    @pytest.mark.asyncio
    async def test_failed_untargeted_requote_keeps_the_quote(self, orchestrator, client):
        client.request_quote.side_effect = [_quote("qt-target", 15.0), RuntimeError("boom")]

        result = await _quote_once(orchestrator, target_cpm=15.0)

        assert result.quote.quote_id == "qt-target"
        assert result.error is None

    @pytest.mark.asyncio
    async def test_float_noise_still_counts_as_at_target(self, orchestrator, client):
        client.request_quote.side_effect = [
            _quote("qt-target", 11.500000000001),
            _quote("qt-own", 9.0),
        ]

        result = await _quote_once(orchestrator, target_cpm=11.5)

        assert result.quote.quote_id == "qt-own"
