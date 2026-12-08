"""A brief's deal-type preference is applied per product, never blindly.

With ``deal_types: ["PG"]`` every line used to be quoted and booked as PG,
including products the seller sells only as PD or PA (seller-agent didn't
refuse them, so the buyer got guaranteed deals on non-guaranteed
inventory). Each seller is now quoted the first preferred type its resolved
product is sold as (the catalog's ``ext.deal_types``); a seller whose
product sells none of them is skipped with ``deal_type_not_supported``.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from ad_buyer.booking.quote_normalizer import QuoteNormalizer
from ad_buyer.clients.opendirect_client import OpenDirectClient
from ad_buyer.models.deals import PricingInfo, ProductInfo, QuoteResponse, TermsInfo
from ad_buyer.orchestration.multi_seller import (
    DealParams,
    MultiSellerOrchestrator,
    SellerQuoteResult,
    _choose_deal_type,
)
from ad_buyer.registry.models import AgentCapability, AgentCard, TrustLevel


def _wire_product(product_id: str, deal_types: list[str] | None) -> dict:
    record = {
        "product_id": product_id,
        "seller_organization_id": "org-seller",
        "name": f"Product {product_id}",
        "pricing_type": "fixed",
        "pricing_model": "cpm",
        "delivery_type": "Guaranteed",
        "ad_formats": ["display"],
    }
    if deal_types is not None:
        record["ext"] = {"deal_types": deal_types}
    return record


def _catalog_client(products: list[dict]) -> OpenDirectClient:
    """A real OpenDirectClient (real wire parsing) serving ``products``."""
    client = OpenDirectClient(base_url="http://seller.example.com")
    response = MagicMock()
    response.json.return_value = {
        "products": products,
        "total_count": len(products),
        "limit": 500,
        "offset": 0,
    }
    response.raise_for_status = MagicMock()
    client._request = AsyncMock(return_value=response)  # type: ignore[method-assign]
    return client


def _seller(agent_id: str) -> AgentCard:
    return AgentCard(
        agent_id=agent_id,
        name=agent_id,
        url=f"http://{agent_id}.example.com",
        protocols=["deals-api-v1"],
        capabilities=[AgentCapability(name="display", description="display")],
        trust_level=TrustLevel.VERIFIED,
    )


def _quote(product_id: str, deal_type: str) -> QuoteResponse:
    return QuoteResponse(
        quote_id=f"q-{product_id}-{deal_type}",
        status="available",
        product=ProductInfo(product_id=product_id, name="x"),
        pricing=PricingInfo(base_cpm=10.0, final_cpm=10.0),
        terms=TermsInfo(impressions=100_000, guaranteed=deal_type == "PG"),
    )


def _orchestrator(catalogs: dict[str, list[dict]]):
    """Orchestrator whose seller catalogs are ``catalogs[agent_id]``."""
    sent: dict[str, list[str]] = {}
    clients: dict[str, AsyncMock] = {}

    def deals_factory(url: str, **kwargs):
        if url not in clients:
            client = AsyncMock()

            async def _request_quote(request, _url=url):
                sent.setdefault(_url, []).append(request.deal_type)
                return _quote(request.product_id, request.deal_type)

            client.request_quote = AsyncMock(side_effect=_request_quote)
            clients[url] = client
        return clients[url]

    def catalog_factory(url: str):
        agent_id = url.removeprefix("http://").split(".")[0]
        return _catalog_client(catalogs[agent_id])

    orchestrator = MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=deals_factory,
        event_bus=AsyncMock(),
        quote_normalizer=QuoteNormalizer(),
        quote_timeout=5.0,
        catalog_client_factory=catalog_factory,
    )
    return orchestrator, sent


def _params(preferred: list[str] | None, deal_type: str = "PD") -> DealParams:
    return DealParams(
        product_id="prod-1",
        deal_type=deal_type,
        impressions=100_000,
        flight_start="2027-03-01",
        flight_end="2027-03-31",
        preferred_deal_types=preferred,
    )


async def _quote_one(sold: list[str] | None, preferred: list[str] | None, deal_type: str = "PD"):
    orchestrator, sent = _orchestrator({"seller-a": [_wire_product("prod-1", sold)]})
    (result,) = await orchestrator.request_quotes_parallel(
        [_seller("seller-a")], _params(preferred, deal_type)
    )
    return result, sent.get("http://seller-a.example.com", [])


@pytest.mark.asyncio
class TestPreferenceAgainstWhatTheProductSells:
    async def test_pg_on_a_pd_pa_product_is_not_quoted(self):
        # Kishore's case: Standard Display - ROS (PD, PA) asked for as PG.
        result, sent = await _quote_one(["PD", "PA"], ["PG"])
        assert sent == []
        assert result.quote is None
        assert result.error.startswith("deal_type_not_supported")
        assert "PD, PA" in result.error and "PG" in result.error

    async def test_pd_on_a_pg_only_product_is_not_quoted(self):
        # CTV Premium Streaming (PG only) asked for as PD.
        result, sent = await _quote_one(["PG"], ["PD"])
        assert sent == []
        assert result.error.startswith("deal_type_not_supported")

    async def test_falls_back_to_the_next_preferred_type(self):
        result, sent = await _quote_one(["PD", "PA"], ["PG", "PD"])
        assert sent == ["PD"]
        assert result.deal_type == "PD"

    async def test_most_preferred_wins_when_sold(self):
        result, sent = await _quote_one(["PG", "PD"], ["PG", "PD"])
        assert sent == ["PG"]
        assert result.deal_type == "PG"

    async def test_seller_case_is_ignored(self):
        result, sent = await _quote_one(["pg"], ["PG"])
        assert sent == ["PG"]

    async def test_unknown_deal_types_use_the_most_preferred(self):
        # The seller doesn't list deal types: nothing to check against.
        result, sent = await _quote_one(None, ["PG", "PD"])
        assert sent == ["PG"]

    async def test_no_preference_is_unchanged(self):
        # Without a brief preference the per-channel default goes out as before.
        result, sent = await _quote_one(["PG"], None, deal_type="PD")
        assert sent == ["PD"]
        assert result.error is None

    async def test_each_seller_gets_its_own_deal_type(self):
        orchestrator, sent = _orchestrator(
            {
                "seller-a": [_wire_product("prod-1", ["PG", "PD"])],
                "seller-b": [_wire_product("prod-1", ["PD"])],
                "seller-c": [_wire_product("prod-1", ["PA"])],
            }
        )
        results = await orchestrator.request_quotes_parallel(
            [_seller("seller-a"), _seller("seller-b"), _seller("seller-c")],
            _params(["PG", "PD"]),
        )
        by_seller = {r.seller_id: r for r in results}
        assert by_seller["seller-a"].deal_type == "PG"
        assert by_seller["seller-b"].deal_type == "PD"
        assert by_seller["seller-c"].quote is None
        assert by_seller["seller-c"].error.startswith("deal_type_not_supported")
        assert sent == {
            "http://seller-a.example.com": ["PG"],
            "http://seller-b.example.com": ["PD"],
        }

    async def test_without_product_resolution_the_most_preferred_is_used(self):
        orchestrator, sent = _orchestrator({})
        orchestrator._catalog_client_factory = None
        (result,) = await orchestrator.request_quotes_parallel(
            [_seller("seller-a")], _params(["PG", "PD"])
        )
        assert sent == {"http://seller-a.example.com": ["PG"]}


class TestChooseDealType:
    def test_no_product_uses_most_preferred(self):
        assert _choose_deal_type(_params(["PA", "PD"]), None) == ("PA", None)


@pytest.mark.asyncio
async def test_negotiation_uses_the_sellers_deal_type():
    orchestrator, _ = _orchestrator({})
    captured = []

    async def _negotiate(**kwargs):
        captured.append(kwargs["deal_params"].deal_type)
        return None, {}

    orchestrator._negotiate_quote = _negotiate  # type: ignore[method-assign]
    quote = _quote("prod-1", "PD")
    quote.pricing = PricingInfo(base_cpm=11.0, final_cpm=11.0)
    result = SellerQuoteResult(
        seller_id="seller-b",
        seller_url="http://seller-b.example.com",
        quote=quote,
        deal_type="PD",
        error=None,
    )
    params = _params(["PG", "PD"], deal_type="PG")

    await orchestrator.negotiate_above_ceiling([result], params, max_cpm=10.0)

    assert captured == ["PD"]
    assert params.deal_type == "PG"  # the caller's params are not mutated
