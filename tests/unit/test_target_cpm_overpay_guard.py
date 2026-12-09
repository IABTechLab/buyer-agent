"""A buyer target above the seller's own price must not become the deal price.

seller-agent's quote engine adopts an "acceptable" target_cpm as the quoted
price, even when its tier price is lower. Chat sends the ceiling as the
target, so on main a $15 ceiling booked at $15.00 a product the seller
prices at $6.80.

PD/PA: a quote at the target is re-quoted without it and the cheaper kept.
PG sends exactly one quote: a PG quote reserves capacity (seller-agent#159),
so any second quote for the same volume holds it twice and can be refused
for capacity. The seller's catalog list price decides whether that quote
carries the target: at or above list it can't lower the price, so it isn't
sent; below list (or with no list price) it is sent, as on main (review of
#164).
"""

from unittest.mock import AsyncMock

import pytest

from ad_buyer.booking.quote_normalizer import QuoteNormalizer
from ad_buyer.clients.deals_client import DealsClientError
from ad_buyer.models.deals import PricingInfo, ProductInfo, QuoteResponse, TermsInfo
from ad_buyer.models.opendirect import Product, RateType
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


async def _quote_once(
    orchestrator, target_cpm, deal_type="PD", impressions=500_000, product_name=None
):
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
        product_name=product_name,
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


def _catalog_product(list_price: float) -> Product:
    return Product(
        id="prod-1",
        publisherid="pub-1",
        name="Premium Display",
        baseprice=list_price,
        ratetype=RateType.CPM,
    )


def _with_catalog(seller, list_price):
    """An orchestrator whose catalog lists prod-1 at ``list_price`` (None: no catalog)."""

    def catalog_factory(url, **kw):
        client = AsyncMock()
        client.list_products = AsyncMock(return_value=[_catalog_product(list_price)])
        return client

    return MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=lambda url, **kw: seller,
        event_bus=AsyncMock(),
        quote_normalizer=QuoteNormalizer(),
        catalog_client_factory=catalog_factory if list_price is not None else None,
    )


class TestPdPaUnchanged:
    @pytest.mark.asyncio
    async def test_pa_still_uses_the_guard(self, orchestrator, client):
        client.request_quote.side_effect = [_quote("qt-target", 15.0), _quote("qt-own", 6.8)]

        result = await _quote_once(orchestrator, target_cpm=15.0, deal_type="PA")

        assert result.quote.quote_id == "qt-own"
        assert _sent_targets(client) == [15.0, None]


class _CapacitySeller:
    """Seller #159, Premium Display: 5M cap, 2.5M per buyer, $13.50 tier price.

    Each PG quote reserves its volume. Prices like seller-agent: an
    acceptable target (>= $10 floor) becomes the price, else $13.50.
    """

    def __init__(self, cap=5_000_000, buyer_share=0.5):
        self.cap, self.buyer_cap = cap, int(cap * buyer_share)
        self.held: list[int] = []
        self.targets: list = []

    async def request_quote(self, request):
        self.targets.append(request.target_cpm)
        if self.held and sum(self.held) + request.impressions > self.buyer_cap:
            raise DealsClientError(
                "buyer hold limit", status_code=409, error_code="pg_hold_limit_exceeded"
            )
        if sum(self.held) + request.impressions > self.cap:
            raise DealsClientError(
                "not enough capacity", status_code=409, error_code="insufficient_avails"
            )
        self.held.append(request.impressions)
        target = request.target_cpm
        price = target if target is not None and target >= 10.0 else 13.5
        return _quote(f"qt-{len(self.held)}", price)


class TestPgSendsOneQuote:
    """List price $15 (catalog base_price), buyer tier price $13.50, floor $10."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("imps", "target", "price", "sent"),
        [
            (2_000_000, 15.0, 13.5, None),  # review 1: was $15.00
            (1_000_000, 15.0, 13.5, None),  # review 1: was two reservations
            (1_000_000, 20.0, 13.5, None),  # far above list
            (1_000_000, 11.0, 11.0, 11.0),  # below list: the target lowers the price
            (1_500_000, 11.0, 11.0, 11.0),  # review 2: was $13.50 (409 on the 2nd quote)
            (1_000_000, 6.0, 13.5, 6.0),  # below the floor: the seller ignores it
            (1_000_000, None, 13.5, None),
        ],
    )
    async def test_one_quote_one_reservation(self, imps, target, price, sent):
        seller = _CapacitySeller()

        result = await _quote_once(
            _with_catalog(seller, 15.0), target_cpm=target, deal_type="PG", impressions=imps
        )

        assert result.error is None
        assert result.quote.pricing.final_cpm == price
        assert seller.targets == [sent]
        assert seller.held == [imps]

    @pytest.mark.asyncio
    async def test_target_exactly_at_list_is_not_sent(self):
        seller = _CapacitySeller()

        await _quote_once(_with_catalog(seller, 15.0), target_cpm=15.000000000001, deal_type="PG")

        assert seller.targets == [None]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("list_price", [None, 0.0])
    async def test_no_list_price_sends_the_target_once_as_main_does(self, list_price):
        # No catalog entry (product resolution off) or an unpriced product.
        seller = _CapacitySeller()

        result = await _quote_once(
            _with_catalog(seller, list_price),
            target_cpm=11.0,
            deal_type="PG",
            impressions=1_500_000,
        )

        assert result.quote.pricing.final_cpm == 11.0
        assert seller.targets == [11.0]
        assert seller.held == [1_500_000]
