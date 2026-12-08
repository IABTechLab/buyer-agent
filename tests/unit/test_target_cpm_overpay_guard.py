"""A buyer target above the seller's own price must not become the deal price.

seller-agent's quote engine adopts an "acceptable" target_cpm as the quoted
price, even when its tier price is lower. Chat sends the ceiling as the
target, so on main a $15 ceiling booked at $15.00 a product the seller
prices at $6.80.

PD/PA: a quote at the target is re-quoted without it and the cheaper kept.
PG asks for the seller's own price first and sends the target only when it
is lower: a PG quote reserves capacity (seller-agent#159), so the PD order
(target, then re-quote) held the volume twice, and the re-quote could be
refused for capacity, keeping the buyer's higher target (review of #164).
"""

from unittest.mock import AsyncMock

import pytest

from ad_buyer.booking.quote_normalizer import QuoteNormalizer
from ad_buyer.clients.deals_client import DealsClientError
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


async def _quote_once(orchestrator, target_cpm, deal_type="PD", impressions=500_000):
    seller = AgentCard(
        agent_id="s1", name="Seller", url=SELLER_URL, trust_level=TrustLevel.VERIFIED
    )
    params = DealParams(
        product_id="prod-1",
        deal_type=deal_type,
        impressions=impressions,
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


class TestPgOwnPriceFirst:
    @pytest.mark.asyncio
    async def test_pa_still_uses_the_guard(self, orchestrator, client):
        client.request_quote.side_effect = [_quote("qt-target", 15.0), _quote("qt-own", 6.8)]

        result = await _quote_once(orchestrator, target_cpm=15.0, deal_type="PA")

        assert result.quote.quote_id == "qt-own"
        assert _sent_targets(client) == [15.0, None]

    @pytest.mark.asyncio
    async def test_pg_target_above_own_price_is_never_sent(self, orchestrator, client):
        client.request_quote.return_value = _quote("qt-own", 13.5)

        result = await _quote_once(orchestrator, target_cpm=15.0, deal_type="PG")

        assert result.quote.quote_id == "qt-own"
        assert _sent_targets(client) == [None]  # one quote, one reservation

    @pytest.mark.asyncio
    async def test_pg_target_below_own_price_still_lowers_it(self, orchestrator, client):
        client.request_quote.side_effect = [_quote("qt-own", 35.0), _quote("qt-target", 32.0)]

        result = await _quote_once(orchestrator, target_cpm=32.0, deal_type="PG")

        assert result.quote.quote_id == "qt-target"
        assert _sent_targets(client) == [None, 32.0]

    @pytest.mark.asyncio
    async def test_pg_target_the_seller_ignores_keeps_own_price(self, orchestrator, client):
        # Below the seller's floor: the seller answers with its own price.
        client.request_quote.side_effect = [_quote("qt-own", 13.5), _quote("qt-target", 13.5)]

        result = await _quote_once(orchestrator, target_cpm=6.0, deal_type="PG")

        assert result.quote.quote_id == "qt-own"

    @pytest.mark.asyncio
    async def test_pg_without_target_is_one_quote(self, orchestrator, client):
        client.request_quote.return_value = _quote("qt-own", 13.5)

        await _quote_once(orchestrator, target_cpm=None, deal_type="PG")

        assert _sent_targets(client) == [None]


class _CapacitySeller:
    """Seller #159: each PG quote reserves its volume; capacity 3M.

    Prices like seller-agent: an acceptable target (>= $10 floor) becomes the
    price, otherwise the $13.50 tier price.
    """

    def __init__(self):
        self.held: list[int] = []

    async def request_quote(self, request):
        if sum(self.held) + request.impressions > 3_000_000:
            raise DealsClientError(
                "Only 1,000,000 guaranteed impressions are currently available",
                status_code=409,
                error_code="insufficient_avails",
            )
        self.held.append(request.impressions)
        target = request.target_cpm
        price = target if target is not None and target >= 10.0 else 13.5
        return _quote(f"qt-{len(self.held)}", price)


def _orchestrator_for(seller):
    return MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=lambda url, **kw: seller,
        event_bus=AsyncMock(),
        quote_normalizer=QuoteNormalizer(),
    )


class TestPgCapacity:
    @pytest.mark.asyncio
    async def test_target_above_price_holds_one_reservation_at_the_sellers_price(self):
        """The review's live case: 2M PG, $15 target, $13.50 seller price.

        Before: the $15 quote reserved 2M, the untargeted re-quote was refused
        409 insufficient_avails, and the buyer kept $15.00.
        """
        seller = _CapacitySeller()

        result = await _quote_once(
            _orchestrator_for(seller), target_cpm=15.0, deal_type="PG", impressions=2_000_000
        )

        assert result.error is None
        assert result.quote.pricing.final_cpm == 13.5
        assert seller.held == [2_000_000]  # one reservation, nothing stray

    @pytest.mark.asyncio
    async def test_targeted_quote_refused_for_capacity_keeps_the_sellers_price(self):
        seller = _CapacitySeller()

        result = await _quote_once(
            _orchestrator_for(seller), target_cpm=11.0, deal_type="PG", impressions=2_000_000
        )

        assert result.error is None
        assert result.quote.pricing.final_cpm == 13.5  # never above the seller's price
        assert seller.held == [2_000_000]
