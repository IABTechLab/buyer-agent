"""A booking the buyer never heard back about is confirmed, never re-quoted.

Kishore's live case on #168: every DealsClient retry of POST /api/v1/deals
timed out, but the seller had booked. The line was recorded as failed and
the job retryable; the retried approval re-quoted (new quote, new
idempotency key) and the seller booked a SECOND deal for the same line.

Now the unanswered booking keeps its request and idempotency key. A retried
approval replays exactly that, and the seller (which dedupes on the key
before it checks the quote) returns the deal it booked, so there is one.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from ad_buyer.booking.quote_normalizer import NormalizedQuote, QuoteNormalizer
from ad_buyer.clients.deals_client import (
    DealBookingOutcomeUnknown,
    DealsClient,
    DealsClientError,
)
from ad_buyer.flows.deal_booking_flow import DealBookingFlow
from ad_buyer.models.deals import DealBookingRequest
from ad_buyer.models.flow_state import ExecutionStatus, ProductRecommendation
from ad_buyer.orchestration.multi_seller import MultiSellerOrchestrator, OrchestrationResult
from ad_buyer.services import booking_service

SELLER = "http://seller.example.com"


class FakeSeller:
    """POST /api/v1/deals with the seller's idempotency semantics.

    Books once per idempotency key (a replay returns the same deal) and can
    be told to time out AFTER booking, like a slow response.
    """

    def __init__(self) -> None:
        self.deals: dict[str, dict] = {}  # idempotency_key -> deal
        self.keys_seen: list[str] = []
        self.timeouts_left = 0
        self.answer: tuple[int, dict] | None = None  # force a status/body

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        key = body["idempotency_key"]
        self.keys_seen.append(key)
        if self.answer is not None:
            return httpx.Response(self.answer[0], json=self.answer[1])
        if key not in self.deals:
            self.deals[key] = {
                "deal_id": f"DEMO-{len(self.deals) + 1}",
                "quote_id": body["quote_id"],
            }
        if self.timeouts_left > 0:
            self.timeouts_left -= 1
            raise httpx.ReadTimeout("seller slow", request=request)
        deal = self.deals[key]
        return httpx.Response(
            201,
            json={
                "deal": {
                    "deal_id": deal["deal_id"],
                    "deal_type": "PD",
                    "status": "proposed",
                    "quote_id": deal["quote_id"],
                    "product": {"product_id": "prod-1", "name": "Display"},
                    "pricing": {
                        "pricing_type": "fixed",
                        "base_cpm": {"amount_micros": 10_000_000, "currency": "USD"},
                        "final_cpm": {"amount_micros": 10_000_000, "currency": "USD"},
                        "pricing_model": "cpm",
                    },
                    "terms": {"impressions": 100_000, "guaranteed": False},
                }
            },
        )

    def client(self) -> DealsClient:
        c = DealsClient(seller_url=SELLER, timeout=1.0, max_retries=3)
        c._client = httpx.AsyncClient(base_url=SELLER, transport=httpx.MockTransport(self.handler))
        return c


@pytest.fixture
def seller():
    return FakeSeller()


# ---------------------------------------------------------------------------
# DealsClient
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDealsClientOutcomeUnknown:
    async def test_every_retry_timing_out_is_outcome_unknown(self, seller):
        seller.timeouts_left = 99
        with pytest.raises(DealBookingOutcomeUnknown) as info:
            await seller.client().book_deal(DealBookingRequest(quote_id="q-1"))
        # Every retry carried the same key, and the seller did book.
        assert len(seller.keys_seen) == 3 and len(set(seller.keys_seen)) == 1
        assert info.value.idempotency_key == seller.keys_seen[0]
        assert info.value.quote_id == "q-1"
        assert info.value.booking_request.quote_id == "q-1"
        assert len(seller.deals) == 1

    async def test_replay_with_the_key_returns_the_same_deal(self, seller):
        seller.timeouts_left = 3
        with pytest.raises(DealBookingOutcomeUnknown) as info:
            await seller.client().book_deal(DealBookingRequest(quote_id="q-1"))
        deal = await seller.client().book_deal(
            DealBookingRequest(quote_id="q-1"), idempotency_key=info.value.idempotency_key
        )
        assert deal.deal_id == "DEMO-1"
        assert len(seller.deals) == 1

    @pytest.mark.parametrize("status", [502, 503, 504])
    async def test_gateway_errors_are_outcome_unknown(self, seller, status):
        seller.answer = (status, {"error": "gateway"})
        with pytest.raises(DealBookingOutcomeUnknown):
            await seller.client().book_deal(DealBookingRequest(quote_id="q-1"))

    async def test_a_rejection_is_not_outcome_unknown(self, seller):
        seller.answer = (409, {"error": "quote_already_booked", "message": "booked"})
        with pytest.raises(DealsClientError) as info:
            await seller.client().book_deal(DealBookingRequest(quote_id="q-1"))
        assert not isinstance(info.value, DealBookingOutcomeUnknown)

    async def test_connection_never_made_is_not_outcome_unknown(self):
        def refuse(request):
            raise httpx.ConnectError("refused", request=request)

        c = DealsClient(seller_url=SELLER, timeout=1.0)
        c._client = httpx.AsyncClient(base_url=SELLER, transport=httpx.MockTransport(refuse))
        with pytest.raises(DealsClientError) as info:
            await c.book_deal(DealBookingRequest(quote_id="q-1"))
        assert not isinstance(info.value, DealBookingOutcomeUnknown)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _nq(quote_id: str, seller_id: str = "seller-a") -> NormalizedQuote:
    return NormalizedQuote(
        seller_id=seller_id,
        quote_id=quote_id,
        raw_cpm=10.0,
        effective_cpm=10.0,
        deal_type="PD",
        fee_estimate=0.0,
        minimum_spend=0.0,
        score=90.0,
    )


def _orchestrator(seller: FakeSeller) -> MultiSellerOrchestrator:
    return MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=lambda url, **kw: seller.client(),
        event_bus=AsyncMock(),
        quote_normalizer=QuoteNormalizer(),
    )


@pytest.mark.asyncio
class TestOrchestratorUnconfirmed:
    async def test_unanswered_booking_is_unconfirmed_and_takes_the_slot(self, seller):
        seller.timeouts_left = 3
        selection = await _orchestrator(seller).select_and_book(
            ranked_quotes=[_nq("q-1"), _nq("q-2", "seller-b")],
            budget=10_000.0,
            count=1,
            quote_seller_map={"q-1": SELLER, "q-2": SELLER},
        )
        assert selection.booked_deals == []
        assert selection.failed_bookings == []
        (entry,) = selection.unconfirmed_bookings
        assert entry["quote_id"] == "q-1"
        assert entry["idempotency_key"] == seller.keys_seen[0]
        assert entry["booking_request"] == {"quote_id": "q-1"}
        # q-2 was not booked in its place.
        assert set(seller.keys_seen) == {entry["idempotency_key"]}

    async def test_confirm_replays_the_request_and_key(self, seller):
        orchestrator = _orchestrator(seller)
        seller.timeouts_left = 3
        selection = await orchestrator.select_and_book(
            ranked_quotes=[_nq("q-1")], budget=10_000.0, count=1, quote_seller_map={"q-1": SELLER}
        )
        (entry,) = selection.unconfirmed_bookings

        out = await orchestrator.confirm_unconfirmed_booking(entry)

        assert out["status"] == "booked"
        assert out["deal"].deal_id == "DEMO-1"
        assert set(seller.keys_seen) == {entry["idempotency_key"]}
        assert len(seller.deals) == 1

    @pytest.mark.parametrize(
        ("answer", "status"),
        [
            ((409, {"error": "quote_already_booked", "message": "x"}), "already_booked"),
            ((410, {"error": "quote_expired", "message": "x"}), "not_booked"),
            ((404, {"error": "quote_not_found", "message": "x"}), "not_booked"),
            ((401, {"error": "unauthorized", "message": "x"}), "error"),
            ((409, {"error": "idempotency_conflict", "message": "x"}), "error"),
            ((503, {"error": "down"}), "unknown"),
        ],
    )
    async def test_confirm_outcomes(self, seller, answer, status):
        seller.answer = answer
        entry = {
            "quote_id": "q-1",
            "seller_url": SELLER,
            "idempotency_key": "k-1",
            "booking_request": {"quote_id": "q-1"},
        }
        out = await _orchestrator(seller).confirm_unconfirmed_booking(entry)
        assert out["status"] == status
        assert set(seller.keys_seen) == {"k-1"}

    async def test_unanswered_degraded_retry_is_unconfirmed_not_incompatible(self, seller):
        from ad_buyer.models.audience_plan import AudiencePlan, AudienceRef, ComplianceContext

        orchestrator = _orchestrator(seller)
        plan = AudiencePlan(
            primary=AudienceRef(
                type="standard",
                identifier="3-7",
                taxonomy="iab-audience",
                version="1.1",
                source="explicit",
            ),
            extensions=[
                AudienceRef(
                    type="agentic",
                    identifier="emb://b/x",
                    taxonomy="agentic-audiences",
                    version="draft-2026-01",
                    source="explicit",
                    compliance_context=ComplianceContext(
                        jurisdiction="US", consent_framework="IAB-TCFv2"
                    ),
                )
            ],
            rationale="t",
        )
        client = AsyncMock()
        client.book_deal.side_effect = [
            DealsClientError(
                "unsupported",
                status_code=400,
                error_code="audience_plan_unsupported",
                unsupported=[{"path": "extensions[0]", "reason": "no"}],
            ),
            DealBookingOutcomeUnknown(
                "timeout",
                status_code=0,
                error_code="timeout",
                quote_id="q-1",
                idempotency_key="k-2",
                booking_request=DealBookingRequest(quote_id="q-1"),
            ),
        ]
        orchestrator._deals_client_factory = lambda url, **kw: client
        selection = await orchestrator.select_and_book(
            ranked_quotes=[_nq("q-1")],
            budget=10_000.0,
            count=1,
            quote_seller_map={"q-1": SELLER},
            audience_plan=plan,
        )
        assert selection.incompatible_sellers == []
        assert [e["idempotency_key"] for e in selection.unconfirmed_bookings] == ["k-2"]


# ---------------------------------------------------------------------------
# Flow + booking service: Kishore's scenario end to end
# ---------------------------------------------------------------------------


class _RequotingOrchestrator:
    """Each orchestrate() is a fresh quote (q-1, q-2, ...) booked through the
    real select_and_book against the fake seller; confirm is the real one."""

    def __init__(self, seller: FakeSeller) -> None:
        self.real = _orchestrator(seller)
        self.quotes = 0

    async def orchestrate(self, inventory_requirements, deal_params, budget, max_deals=3):
        self.quotes += 1
        nq = _nq(f"q-{self.quotes}")
        selection = await self.real.select_and_book(
            ranked_quotes=[nq],
            budget=budget,
            count=max_deals,
            quote_seller_map={nq.quote_id: SELLER},
        )
        return OrchestrationResult(
            discovered_sellers=[], quote_results=[], ranked_quotes=[nq], selection=selection
        )

    async def confirm_unconfirmed_booking(self, entry):
        return await self.real.confirm_unconfirmed_booking(entry)


def _job(seller: FakeSeller):
    orchestrator = _RequotingOrchestrator(seller)
    flow = DealBookingFlow(client=MagicMock(), orchestrator=orchestrator)
    flow.state.campaign_brief = {
        "budget": 100_000.0,
        "start_date": "2027-01-10",
        "end_date": "2027-01-31",
    }
    flow.state.pending_approvals = [
        ProductRecommendation(
            product_id="p1",
            product_name="p1",
            publisher="pub",
            channel="branding",
            impressions=100_000,
            cpm=10.0,
            cost=1_000.0,
            status="pending_approval",
        )
    ]
    flow.state.execution_status = ExecutionStatus.AWAITING_APPROVAL
    job = booking_service.new_job_record({}, auto_approve=False)
    job.update(status="awaiting_approval", _flow=flow)
    return job, flow, orchestrator


async def _approve(job):
    assert booking_service.begin_approval(job) is None
    return await booking_service.approve_all("j", job, store=None, persist=lambda *a: None)


@pytest.mark.asyncio
class TestRetriedApprovalBooksOnce:
    async def test_seller_booked_but_buyer_timed_out_then_retry(self, seller):
        job, flow, orchestrator = _job(seller)

        # Attempt 1: the seller books, every response times out.
        seller.timeouts_left = 3
        first = await _approve(job)
        assert job["status"] == "failed"
        assert first["failed"][0]["error_code"] == "booking_outcome_unknown"
        assert "p1" in flow.state.unconfirmed_bookings
        assert len(seller.deals) == 1

        # Attempt 2: the retry confirms the same booking; no new quote.
        await _approve(job)

        assert job["status"] == "completed"
        assert orchestrator.quotes == 1
        assert len(seller.deals) == 1, "the seller must hold exactly one deal"
        assert [line["deal_id"] for line in job["booked_lines"]] == ["DEMO-1"]
        assert flow.state.unconfirmed_bookings == {}

    async def test_still_no_answer_stays_unconfirmed_and_retryable(self, seller):
        job, flow, orchestrator = _job(seller)
        seller.timeouts_left = 99
        await _approve(job)
        await _approve(job)
        assert job["status"] == "failed"
        assert orchestrator.quotes == 1
        assert "p1" in flow.state.unconfirmed_bookings
        assert len(seller.deals) == 1

    async def test_seller_says_not_booked_then_line_is_requoted(self, seller):
        job, flow, orchestrator = _job(seller)
        seller.timeouts_left = 3
        await _approve(job)

        # The confirm is refused as expired (so nothing booked under that
        # key): the line is quoted again and booked.
        seller.answer = (410, {"error": "quote_expired", "message": "x"})
        original = seller.handler

        def expire_then_book(request):
            seller.answer = None
            seller.handler = original
            return httpx.Response(410, json={"error": "quote_expired", "message": "x"})

        seller.handler = expire_then_book
        seller.deals.clear()
        await _approve(job)

        assert orchestrator.quotes == 2
        assert job["status"] == "completed"
        assert flow.state.unconfirmed_bookings == {}

    async def test_already_booked_is_never_requoted(self, seller):
        job, flow, orchestrator = _job(seller)
        seller.timeouts_left = 3
        await _approve(job)

        seller.answer = (409, {"error": "quote_already_booked", "message": "x"})
        second = await _approve(job)

        assert orchestrator.quotes == 1
        assert job["status"] == "failed"
        assert "reconcile" in str(second["failed"])
        assert "p1" in flow.state.unconfirmed_bookings
