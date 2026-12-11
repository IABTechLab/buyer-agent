"""The quote's media type comes from the seller's catalog, and linear TV is refused.

Review of buyer-agent#162: chat's default ``display`` (or free text such as
"Linear TV") became ``digital`` whatever the product was, so a linear TV
product ("NBC Primetime :30") was quoted and booked as a digital CPM deal
with no CPP, GRP or daypart terms. The orchestrator now quotes each
seller's resolved product with the media type its catalog entry declares,
and refuses linear TV for that seller.
"""

from unittest.mock import AsyncMock

import pytest

from ad_buyer.booking.quote_normalizer import QuoteNormalizer
from ad_buyer.models.opendirect import Product, RateType
from ad_buyer.orchestration.multi_seller import (
    DealParams,
    MultiSellerOrchestrator,
    _product_media_type,
)
from ad_buyer.registry.models import AgentCapability, AgentCard, TrustLevel

URL_A = "http://a.example.com"
URL_B = "http://b.example.com"


def _product(product_id, *, inventory_type=None, ad_formats=None) -> Product:
    ext = {}
    if inventory_type is not None:
        ext["inventory_type"] = inventory_type
    if ad_formats is not None:
        ext["ad_formats"] = ad_formats
    return Product(
        id=product_id,
        publisherid="pub-1",
        name=product_id,
        baseprice=10.0,
        ratetype=RateType.CPM,
        ext=ext or None,
    )


def _params(product_id="prod-1", media_type="digital", channel="display") -> DealParams:
    return DealParams(
        product_id=product_id,
        deal_type="PD",
        impressions=100_000,
        flight_start="2027-03-01",
        flight_end="2027-03-31",
        media_type=media_type,
        channel=channel,
    )


class TestProductMediaType:
    @pytest.mark.parametrize(
        ("inventory_type", "ad_formats", "sent", "expected"),
        [
            ("ctv", ["ctv"], "digital", "ctv"),  # chat default "display" on a CTV product
            ("display", ["display"], "ctv", "digital"),
            ("mobile_app", None, "digital", "digital"),
            ("native", None, "digital", "digital"),
            ("video", ["video"], "digital", "digital"),
            (None, ["ctv"], "digital", "ctv"),  # formats only
            (None, ["banner"], "ctv", "digital"),
            (None, None, "ctv", "ctv"),  # nothing declared: the caller's value
        ],
    )
    def test_catalog_decides(self, inventory_type, ad_formats, sent, expected):
        product = _product("p", inventory_type=inventory_type, ad_formats=ad_formats)
        assert _product_media_type(product, _params(media_type=sent)) == (expected, None)

    @pytest.mark.parametrize(
        ("inventory_type", "ad_formats"),
        [
            ("linear_tv", ["linear_tv"]),
            ("linear_tv", None),
            (None, ["linear_tv"]),
            ("LINEAR", None),
        ],
    )
    def test_linear_tv_is_refused(self, inventory_type, ad_formats):
        product = _product("prod-nbc", inventory_type=inventory_type, ad_formats=ad_formats)
        media_type, error = _product_media_type(product, _params())
        assert media_type is None
        assert error.startswith("media_type_not_supported: product 'prod-nbc' is linear TV")

    def test_no_catalog_entry_keeps_the_callers_value(self):
        assert _product_media_type(None, _params(media_type="ctv")) == ("ctv", None)


def _seller(agent_id, url) -> AgentCard:
    return AgentCard(
        agent_id=agent_id,
        name=agent_id,
        url=url,
        protocols=["a2a", "deals-api-v1"],
        capabilities=[AgentCapability(name="display", description="inventory")],
        trust_level=TrustLevel.VERIFIED,
    )


def _orchestrator(catalogs):
    deals: dict[str, AsyncMock] = {}

    def deals_factory(url, **kw):
        if url not in deals:
            client = AsyncMock()
            client.request_quote = AsyncMock(return_value=None)
            deals[url] = client
        return deals[url]

    def catalog_factory(url, **kw):
        client = AsyncMock()
        client.list_products = AsyncMock(return_value=list(catalogs[url]))
        return client

    bus = AsyncMock()
    bus.publish = AsyncMock()
    orch = MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=deals_factory,
        event_bus=bus,
        quote_normalizer=QuoteNormalizer(),
        quote_timeout=5.0,
        catalog_client_factory=catalog_factory,
    )
    return orch, deals


@pytest.mark.asyncio
class TestQuotesUseTheCatalogMediaType:
    async def test_linear_product_is_not_quoted_other_sellers_are(self):
        orch, deals = _orchestrator(
            {
                URL_A: [_product("prod-nbc", inventory_type="linear_tv", ad_formats=["linear_tv"])],
                URL_B: [_product("prod-nbc", inventory_type="display", ad_formats=["display"])],
            }
        )

        results = await orch.request_quotes_parallel(
            [_seller("a", URL_A), _seller("b", URL_B)], _params(product_id="prod-nbc")
        )

        by_seller = {r.seller_id: r for r in results}
        assert by_seller["a"].error.startswith("media_type_not_supported")
        assert URL_A not in deals or not deals[URL_A].request_quote.called
        sent = deals[URL_B].request_quote.call_args.args[0]
        assert sent.media_type == "digital"

    async def test_ctv_product_is_quoted_as_ctv_whatever_the_caller_sent(self):
        orch, deals = _orchestrator(
            {URL_A: [_product("prod-ctv", inventory_type="ctv", ad_formats=["ctv"])]}
        )

        await orch.request_quotes_parallel(
            [_seller("a", URL_A)], _params(product_id="prod-ctv", media_type="digital")
        )

        assert deals[URL_A].request_quote.call_args.args[0].media_type == "ctv"


@pytest.mark.asyncio
async def test_chat_mobile_matches_a_sellers_mobile_app_product():
    """Sellers declare ``mobile_app``; chat and the flow say ``mobile``."""
    from ad_buyer.clients.opendirect_client import _normalize_ad_format

    assert _normalize_ad_format("mobile") == "mobile_app"
    assert _normalize_ad_format("linear") == "linear_tv"
    orch, deals = _orchestrator(
        {URL_A: [_product("prod-app", inventory_type="mobile_app", ad_formats=["mobile_app"])]}
    )

    await orch.request_quotes_parallel(
        [_seller("a", URL_A)], _params(product_id="prod-other", channel="mobile")
    )

    assert URL_A in deals, "the mobile_app product wasn't resolved"
    assert deals[URL_A].request_quote.call_args.args[0].product_id == "prod-app"


def _typed_product(product_id, *, inventory_type, deal_types):
    product = _product(product_id, inventory_type=inventory_type, ad_formats=[inventory_type])
    product.ext["deal_types"] = deal_types
    return product


@pytest.mark.asyncio
class TestMediaTypeAndDealTypeChecksTogether:
    """Both pre-quote checks run on the same resolved product (#162 media
    type, #165 deal type): each refusal is reported, and a product that
    passes both is quoted with both the catalog's media type and the
    preferred deal type it is sold as."""

    async def _quote(self, product, preferred):
        orch, deals = _orchestrator({URL_A: [product]})
        params = _params(product_id=product.id)
        params.preferred_deal_types = preferred
        [result] = await orch.request_quotes_parallel([_seller("a", URL_A)], params)
        return result, deals

    async def test_ctv_product_quoted_with_both(self):
        result, deals = await self._quote(
            _typed_product("prod-ctv", inventory_type="ctv", deal_types=["PG"]), ["PD", "PG"]
        )
        sent = deals[URL_A].request_quote.call_args.args[0]
        assert (sent.media_type, sent.deal_type) == ("ctv", "PG")

    async def test_linear_refused_on_media_type_even_when_the_deal_type_fits(self):
        result, deals = await self._quote(
            _typed_product("prod-nbc", inventory_type="linear_tv", deal_types=["PD"]), ["PD"]
        )
        assert result.error.startswith("media_type_not_supported")
        assert URL_A not in deals or not deals[URL_A].request_quote.called

    async def test_deal_type_refused_when_the_media_type_fits(self):
        result, deals = await self._quote(
            _typed_product("prod-d", inventory_type="display", deal_types=["PG"]), ["PD"]
        )
        assert result.error.startswith("deal_type_not_supported")
        assert URL_A not in deals or not deals[URL_A].request_quote.called

    async def test_linear_reason_wins_when_both_checks_fail(self):
        # No deal type would make linear TV bookable on this path, so its
        # refusal is the one reported.
        result, deals = await self._quote(
            _typed_product("prod-nbc", inventory_type="linear_tv", deal_types=["PG"]), ["PD"]
        )
        assert result.error.startswith("media_type_not_supported")
