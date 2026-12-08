"""MCP can quote and book with a seller.

On main none of the MCP tools reached a seller: ``create_deal_manual`` and
``start_negotiation`` only wrote local rows, so an MCP client (Claude
Desktop) could not get a price or a seller-issued deal.
"""

import json
from unittest.mock import AsyncMock

import pytest

from ad_buyer.booking.quote_normalizer import NormalizedQuote
from ad_buyer.interfaces import mcp_server
from ad_buyer.interfaces.mcp_server import _set_deal_store, mcp
from ad_buyer.models.deals import (
    DealResponse,
    PricingInfo,
    ProductInfo,
    QuoteResponse,
    TermsInfo,
)
from ad_buyer.orchestration.multi_seller import (
    DealSelection,
    MultiSellerOrchestrator,
    OrchestrationResult,
    SellerQuoteResult,
)
from ad_buyer.registry.models import AgentCard, TrustLevel
from ad_buyer.services import seller_booking_service
from ad_buyer.storage.deal_store import DealStore

SELLER = "http://seller.example.com"


def _text(call_result) -> str:
    return call_result[0][0].text


def _quote() -> QuoteResponse:
    return QuoteResponse(
        quote_id="qt-1",
        status="available",
        product=ProductInfo(product_id="prod-ros", name="Standard Display - ROS"),
        pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8),
        terms=TermsInfo(impressions=500_000, flight_start="2027-01-10", flight_end="2027-01-31"),
        expires_at="2027-01-01T00:00:00Z",
        seller_id="seller-1",
    )


def _quote_result() -> SellerQuoteResult:
    return SellerQuoteResult(
        seller_id="seller-1", seller_url=SELLER, quote=_quote(), deal_type="PD", error=None
    )


def _normalized() -> NormalizedQuote:
    return NormalizedQuote(
        seller_id="seller-1",
        quote_id="qt-1",
        raw_cpm=6.8,
        effective_cpm=6.8,
        deal_type="PD",
        fee_estimate=0.0,
        minimum_spend=0.0,
        score=80.0,
    )


def _deal() -> DealResponse:
    return DealResponse(
        deal_id="SELLER-DEAL-1",
        deal_type="PD",
        status="active",
        quote_id="qt-1",
        product=ProductInfo(product_id="prod-ros", name="Standard Display - ROS"),
        pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8),
        terms=TermsInfo(impressions=500_000, flight_start="2027-01-10", flight_end="2027-01-31"),
    )


@pytest.fixture
def orchestrator(monkeypatch):
    orch = AsyncMock(spec=MultiSellerOrchestrator)
    orch.discover_sellers.return_value = [
        AgentCard(agent_id="seller-1", name="s", url=SELLER, trust_level=TrustLevel.VERIFIED)
    ]
    orch.request_quotes_parallel.return_value = [_quote_result()]
    orch.evaluate_and_rank.return_value = [_normalized()]
    orch.orchestrate.return_value = OrchestrationResult(
        discovered_sellers=[AgentCard(agent_id="seller-1", name="s", url=SELLER)],
        quote_results=[_quote_result()],
        ranked_quotes=[_normalized()],
        selection=DealSelection(
            booked_deals=[_deal()],
            failed_bookings=[],
            total_spend=3400.0,
            remaining_budget=1600.0,
        ),
    )
    seen = {}

    def factory(seller_url=None):
        seen["seller_url"] = seller_url
        return orch

    monkeypatch.setattr(mcp_server, "_get_booking_orchestrator", factory)
    orch.seen = seen
    return orch


@pytest.fixture
def store():
    s = DealStore("sqlite:///:memory:")
    s.connect()
    _set_deal_store(s)
    yield s
    _set_deal_store(None)


class TestRegistered:
    @pytest.mark.asyncio
    async def test_tools_exist(self):
        names = {t.name for t in await mcp.list_tools()}
        assert {"request_quotes", "book_deals"} <= names


class TestBuildRequest:
    @pytest.mark.parametrize(
        ("given", "wire"), [("display", "digital"), ("CTV", "ctv"), ("linear_tv", "linear_tv")]
    )
    def test_media_type_maps_to_wire_enum(self, given, wire):
        requirements, params = seller_booking_service.build_request(
            product_id="p",
            impressions=1000,
            media_type=given,
            deal_type="pg",
            flight_start="2027-01-10",
            flight_end="2027-01-31",
            max_cpm=15,
            target_cpm=0,
        )
        assert params.media_type == wire
        assert params.deal_type == "PG"
        assert requirements.max_cpm == 15
        assert params.target_cpm is None  # the ceiling is never sent as the price

    @pytest.mark.parametrize(
        "bad",
        [
            {"product_id": ""},
            {"impressions": 0},
            {"deal_type": "XX"},
            {"flight_start": ""},
            {"flight_end": ""},
            {"flight_start": "2027/01/10"},
            {"flight_end": "Jan 31"},
            {"flight_start": "2027-02-01", "flight_end": "2027-01-31"},
        ],
    )
    def test_invalid_input(self, bad):
        args = {
            "product_id": "p",
            "impressions": 1000,
            "media_type": "display",
            "deal_type": "PD",
            "flight_start": "2027-01-10",
            "flight_end": "2027-01-31",
            "max_cpm": 0,
            "target_cpm": 0,
            **bad,
        }
        with pytest.raises(ValueError):
            seller_booking_service.build_request(**args)


class TestRequestQuotesTool:
    @pytest.mark.asyncio
    async def test_returns_ranked_quotes_without_booking(self, orchestrator):
        out = json.loads(
            _text(
                await mcp.call_tool(
                    "request_quotes",
                    {
                        "product_id": "prod-ros",
                        "impressions": 500_000,
                        "flight_start": "2027-01-10",
                        "flight_end": "2027-01-31",
                        "seller_url": SELLER,
                    },
                )
            )
        )

        assert orchestrator.seen["seller_url"] == SELLER
        [quote] = out["quotes"]
        assert quote["quote_id"] == "qt-1"
        assert quote["final_cpm"] == 6.8
        assert quote["seller_url"] == SELLER
        orchestrator.orchestrate.assert_not_called()
        orchestrator.select_and_book.assert_not_called()

    @pytest.mark.asyncio
    async def test_invalid_input_is_reported(self, orchestrator):
        out = json.loads(
            _text(
                await mcp.call_tool(
                    "request_quotes",
                    {
                        "product_id": "p",
                        "impressions": 1,
                        "flight_start": "2027-01-10",
                        "flight_end": "2027-01-31",
                        "deal_type": "XX",
                    },
                )
            )
        )
        assert out["error"] == "invalid_request"


class TestBookDealsTool:
    @pytest.mark.asyncio
    async def test_books_and_records_the_seller_deal(self, orchestrator, store):
        out = json.loads(
            _text(
                await mcp.call_tool(
                    "book_deals",
                    {
                        "product_id": "prod-ros",
                        "budget": 5000,
                        "impressions": 500_000,
                        "flight_start": "2027-01-10",
                        "flight_end": "2027-01-31",
                    },
                )
            )
        )

        kwargs = orchestrator.orchestrate.call_args.kwargs
        assert kwargs["budget"] == 5000 and kwargs["max_deals"] == 1
        [deal] = out["booked"]
        assert deal["deal_id"] == "SELLER-DEAL-1"
        assert deal["issued_by"] == "seller"
        assert deal["seller_url"] == SELLER
        assert out["total_spend"] == 3400.0

        row = store.get_deal(deal["local_record_id"])
        assert row["seller_deal_id"] == "SELLER-DEAL-1"
        assert row["seller_url"] == SELLER
        assert row["status"] == "booked"
        assert row["price"] == 6.8

        listed = json.loads(_text(await mcp.call_tool("list_deals", {})))
        assert "SELLER-DEAL-1" in json.dumps(listed)

    @pytest.mark.asyncio
    async def test_bad_budget_is_rejected_before_any_seller_call(self, orchestrator, store):
        out = json.loads(
            _text(
                await mcp.call_tool(
                    "book_deals",
                    {
                        "product_id": "p",
                        "budget": 0,
                        "impressions": 1000,
                        "flight_start": "2027-01-10",
                        "flight_end": "2027-01-31",
                    },
                )
            )
        )
        assert out["error"] == "invalid_request"
        orchestrator.orchestrate.assert_not_called()


class TestFixedSellers:
    @pytest.mark.asyncio
    async def test_named_seller_only(self):
        cards = await seller_booking_service.FixedSellers([f"{SELLER}/", ""]).discover_sellers()
        assert [c.url for c in cards] == [SELLER]

    def test_orchestrator_uses_named_seller(self):
        orch = mcp_server._get_booking_orchestrator(SELLER)
        assert isinstance(orch._registry, seller_booking_service.FixedSellers)


class TestOperatorOnly:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "args"),
        [
            ("request_quotes", {"product_id": "p", "impressions": 1000}),
            ("book_deals", {"product_id": "p", "budget": 100, "impressions": 1000}),
        ],
    )
    async def test_http_caller_without_operator_key_is_denied(
        self, monkeypatch, orchestrator, tool, args
    ):
        denial = json.dumps({"error": "authentication_required"})
        monkeypatch.setattr(mcp_server, "_deny_unless_operator", lambda: denial)
        args = {**args, "flight_start": "2027-01-10", "flight_end": "2027-01-31"}

        out = json.loads(_text(await mcp.call_tool(tool, args)))

        assert out["error"] == "authentication_required"
        orchestrator.discover_sellers.assert_not_called()
        orchestrator.orchestrate.assert_not_called()


class TestFlightDates:
    """Flight dates are required and checked before any seller is called."""

    def test_dates_reach_the_quote_request_in_wire_form(self):
        from ad_buyer.clients.contract_mappers import to_wire_quote_request
        from ad_buyer.models.deals import QuoteRequest

        _, params = seller_booking_service.build_request(
            product_id="p",
            impressions=1000,
            media_type="display",
            deal_type="PD",
            flight_start=" 2027-01-10 ",
            flight_end="2027-01-31",
            max_cpm=0,
            target_cpm=0,
        )
        assert (params.flight_start, params.flight_end) == ("2027-01-10", "2027-01-31")
        wire = to_wire_quote_request(
            QuoteRequest(
                product_id="p",
                deal_type="PD",
                impressions=1000,
                flight_start=params.flight_start,
                flight_end=params.flight_end,
            )
        )
        assert str(wire.flight_start) == "2027-01-10"

    @pytest.mark.asyncio
    async def test_bad_dates_are_rejected_before_any_seller_call(self, orchestrator, store):
        out = json.loads(
            _text(
                await mcp.call_tool(
                    "book_deals",
                    {
                        "product_id": "p",
                        "budget": 5000,
                        "impressions": 1000,
                        "flight_start": "2027-02-01",
                        "flight_end": "2027-01-31",
                    },
                )
            )
        )
        assert out["error"] == "invalid_request"
        assert "before flight_start" in out["detail"]
        orchestrator.orchestrate.assert_not_called()

    @pytest.mark.asyncio
    async def test_dates_are_required_in_the_tool_schema(self):
        tools = {t.name: t for t in await mcp.list_tools()}
        for name in ("request_quotes", "book_deals"):
            required = tools[name].inputSchema.get("required", [])
            assert {"flight_start", "flight_end"} <= set(required), name
