"""Seller approval holds (HTTP 202 ``pending_approval``) on booking.

An approval-gated seller (seller-agent#156) answers ``POST /api/v1/deals``
with HTTP 202 and no deal. The buyer must keep the hold, not record a
failure, and be able to re-submit once the seller's operator decides.
See buyer-agent#155.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ad_buyer.booking.quote_normalizer import NormalizedQuote, QuoteNormalizer
from ad_buyer.clients.deals_client import (
    DealBookingPendingApproval,
    DealsClient,
    DealsClientError,
)
from ad_buyer.models.deals import (
    DealBookingRequest,
    DealResponse,
    PricingInfo,
    ProductInfo,
    TermsInfo,
)
from ad_buyer.orchestration.multi_seller import MultiSellerOrchestrator
from ad_buyer.services.booking_service import _job_status_from_result

SELLER_URL = "http://seller.example.com"

PENDING_BODY = {
    "status": "pending_approval",
    "quote_id": "qt-held",
    "approval_id": "apr-123",
    "message": "This booking requires seller approval. Re-submit the booking once it is approved.",
}


def _client(handler) -> DealsClient:
    c = DealsClient(seller_url=SELLER_URL, timeout=5.0)
    c._client = httpx.AsyncClient(base_url=SELLER_URL, transport=httpx.MockTransport(handler))
    return c


def _deal(deal_id: str = "DEAL-1", quote_id: str = "qt-held") -> DealResponse:
    return DealResponse(
        deal_id=deal_id,
        deal_type="PD",
        status="booked",
        quote_id=quote_id,
        product=ProductInfo(product_id="prod-1", name="Display"),
        pricing=PricingInfo(base_cpm=12.0, final_cpm=10.0),
        terms=TermsInfo(impressions=100_000),
    )


def _quote(quote_id: str, seller: str, minimum_spend: float = 0.0) -> NormalizedQuote:
    return NormalizedQuote(
        seller_id=seller,
        quote_id=quote_id,
        raw_cpm=10.0,
        effective_cpm=10.0,
        deal_type="PD",
        fee_estimate=0.0,
        minimum_spend=minimum_spend,
        score=90.0,
    )


@pytest.fixture
def clients():
    return {}


@pytest.fixture
def orchestrator(clients):
    def factory(seller_url: str, **kwargs):
        if seller_url not in clients:
            mock = AsyncMock()
            mock.seller_url = seller_url
            mock.book_deal = AsyncMock()
            mock.close = AsyncMock()
            clients[seller_url] = mock
        return clients[seller_url]

    bus = AsyncMock()
    bus.publish = AsyncMock()
    return MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=factory,
        event_bus=bus,
        quote_normalizer=QuoteNormalizer(),
        quote_timeout=5.0,
    )


class TestDealsClientPendingApproval:
    @pytest.mark.asyncio
    async def test_202_pending_approval_raises_hold_with_ids(self):
        c = _client(lambda req: httpx.Response(202, json=PENDING_BODY))
        with pytest.raises(DealBookingPendingApproval) as info:
            await c.book_deal(DealBookingRequest(quote_id="qt-held"))
        assert info.value.quote_id == "qt-held"
        assert info.value.approval_id == "apr-123"
        assert info.value.message.startswith("This booking requires seller approval")
        assert info.value.body == PENDING_BODY
        await c.close()

    @pytest.mark.asyncio
    async def test_hold_without_quote_id_falls_back_to_request(self):
        body = {"status": "pending_approval", "approval_id": "apr-9"}
        c = _client(lambda req: httpx.Response(202, json=body))
        with pytest.raises(DealBookingPendingApproval) as info:
            await c.book_deal(DealBookingRequest(quote_id="qt-from-request"))
        assert info.value.quote_id == "qt-from-request"
        await c.close()

    def test_hold_is_not_a_client_error(self):
        # The booking wrappers catch DealsClientError to retry or mark a
        # seller incompatible; a hold must pass through them untouched.
        assert not issubclass(DealBookingPendingApproval, DealsClientError)


class TestSelectAndBookPendingApproval:
    @pytest.mark.asyncio
    async def test_hold_is_pending_not_failed(self, orchestrator, clients):
        orchestrator._deals_client_factory(
            SELLER_URL
        ).book_deal.side_effect = DealBookingPendingApproval(
            quote_id="qt-held", approval_id="apr-123", message="held", body=PENDING_BODY
        )
        selection = await orchestrator.select_and_book(
            ranked_quotes=[_quote("qt-held", "seller-a", minimum_spend=500.0)],
            budget=10_000.0,
            count=1,
            quote_seller_map={"qt-held": SELLER_URL},
        )
        assert selection.booked_deals == []
        assert selection.failed_bookings == []
        assert selection.pending_approvals == [
            {
                "quote_id": "qt-held",
                "approval_id": "apr-123",
                "seller_id": "seller-a",
                "seller_url": SELLER_URL,
                "reserved_spend": 500.0,
                "message": "held",
            }
        ]
        # Spend is reserved, not spent.
        assert selection.total_spend == 0.0
        assert selection.remaining_budget == 9_500.0

    @pytest.mark.asyncio
    async def test_hold_takes_a_deal_slot(self, orchestrator, clients):
        # With count=1, a held booking must stop the orchestrator booking a
        # second seller: if the hold is approved later the campaign would
        # otherwise end up with two deals.
        other = "http://seller-b.example.com"
        orchestrator._deals_client_factory(
            SELLER_URL
        ).book_deal.side_effect = DealBookingPendingApproval(
            quote_id="qt-held", approval_id="apr-123", message="", body=PENDING_BODY
        )
        orchestrator._deals_client_factory(other).book_deal.return_value = _deal("DEAL-B", "qt-b")
        selection = await orchestrator.select_and_book(
            ranked_quotes=[_quote("qt-held", "seller-a"), _quote("qt-b", "seller-b")],
            budget=10_000.0,
            count=1,
            quote_seller_map={"qt-held": SELLER_URL, "qt-b": other},
        )
        assert len(selection.pending_approvals) == 1
        assert selection.booked_deals == []
        clients[other].book_deal.assert_not_called()

    @pytest.mark.asyncio
    async def test_normal_booking_unchanged(self, orchestrator, clients):
        orchestrator._deals_client_factory(SELLER_URL).book_deal.return_value = _deal()
        selection = await orchestrator.select_and_book(
            ranked_quotes=[_quote("qt-held", "seller-a")],
            budget=10_000.0,
            count=1,
            quote_seller_map={"qt-held": SELLER_URL},
        )
        assert [d.deal_id for d in selection.booked_deals] == ["DEAL-1"]
        assert selection.pending_approvals == []


class TestResubmitPendingBooking:
    PENDING = {
        "quote_id": "qt-held",
        "approval_id": "apr-123",
        "seller_id": "seller-a",
        "seller_url": SELLER_URL,
        "reserved_spend": 0.0,
        "message": "",
    }

    @pytest.mark.asyncio
    async def test_approved_returns_deal(self, orchestrator, clients):
        orchestrator._deals_client_factory(SELLER_URL).book_deal.return_value = _deal()
        out = await orchestrator.resubmit_pending_booking(self.PENDING)
        assert out["status"] == "booked"
        assert out["deal"].deal_id == "DEAL-1"
        sent = clients[SELLER_URL].book_deal.call_args.args[0]
        assert sent.quote_id == "qt-held"

    @pytest.mark.asyncio
    async def test_still_pending(self, orchestrator, clients):
        orchestrator._deals_client_factory(
            SELLER_URL
        ).book_deal.side_effect = DealBookingPendingApproval(
            quote_id="qt-held", approval_id="apr-123", message="", body=PENDING_BODY
        )
        out = await orchestrator.resubmit_pending_booking(self.PENDING)
        assert out == {"quote_id": "qt-held", "approval_id": "apr-123", "status": "pending"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "code", ["booking_rejected", "proposal_rejected", "quote_already_booked"]
    )
    async def test_terminal_rejections(self, orchestrator, clients, code):
        orchestrator._deals_client_factory(SELLER_URL).book_deal.side_effect = DealsClientError(
            "rejected", status_code=409, error_code=code
        )
        out = await orchestrator.resubmit_pending_booking(self.PENDING)
        assert out["status"] == "rejected"
        assert out["error_code"] == code

    @pytest.mark.asyncio
    async def test_expired_quote(self, orchestrator, clients):
        orchestrator._deals_client_factory(SELLER_URL).book_deal.side_effect = DealsClientError(
            "gone", status_code=410, error_code="quote_expired"
        )
        out = await orchestrator.resubmit_pending_booking(self.PENDING)
        assert out["status"] == "expired"

    @pytest.mark.asyncio
    async def test_other_error(self, orchestrator, clients):
        orchestrator._deals_client_factory(SELLER_URL).book_deal.side_effect = DealsClientError(
            "boom", status_code=500, error_code="internal"
        )
        out = await orchestrator.resubmit_pending_booking(self.PENDING)
        assert out["status"] == "error"
        assert out["error_code"] == "internal"


class TestJobStatusAndChat:
    @pytest.mark.parametrize(
        ("flow_status", "job_status"),
        [
            ("success", "completed"),
            ("pending_seller_approval", "pending_seller_approval"),
            ("failed", "failed"),
            (None, "failed"),
        ],
    )
    def test_job_status_mapping(self, flow_status, job_status):
        assert _job_status_from_result({"status": flow_status}) == job_status

    def test_chat_shows_held_bookings(self):
        from ad_buyer.interfaces.chat.main import _format_orchestration_result

        selection = SimpleNamespace(
            booked_deals=[],
            failed_bookings=[],
            pending_approvals=[dict(TestResubmitPendingBooking.PENDING)],
            total_spend=0.0,
            remaining_budget=0.0,
        )
        text = _format_orchestration_result(
            SimpleNamespace(selection=selection, discovered_sellers=[], ranked_quotes=[])
        )
        assert "Pending seller approval (1)" in text
        assert "approval apr-123" in text


class TestCliShowsHeldBookings:
    """The CLI must not report a held booking as a failure."""

    def _render(self, result):
        from rich.console import Console

        from ad_buyer.interfaces.cli import main as cli

        console = Console(record=True, width=200)
        original = cli.console
        cli.console = console
        try:
            cli._show_booking_result(result)
        finally:
            cli.console = original
        return console.export_text()

    def test_all_held_is_pending_not_failed(self):
        out = self._render(
            {
                "status": "pending_seller_approval",
                "booked": 0,
                "failed": [],
                "pending_seller_approval": [
                    {"product_id": "prod-1", "quote_id": "q-1", "approval_id": "apr-9"}
                ],
            }
        )
        assert "Booking failed" not in out
        assert "Waiting for seller approval" in out
        assert "q-1" in out and "apr-9" in out

    def test_mixed_result_lists_held_bookings_after_success(self):
        out = self._render(
            {
                "status": "success",
                "booked": 1,
                "total_impressions": 1000,
                "total_cost": 10.0,
                "pending_seller_approval": [
                    {"product_id": "prod-2", "quote_id": "q-2", "approval_id": "apr-2"}
                ],
            }
        )
        assert "Bookings Executed Successfully" in out
        assert "Pending seller approval (1)" in out
        assert "q-2" in out
