"""Approval retries and seller-held bookings (#168 on top of #160).

- A retried approval never re-quotes a line a seller is holding for its
  operator: that would raise a second approval request with the seller.
  The held line counts against the budget like a booked one.
- Approvals and re-submits share one claim: while either runs, both get
  409, so two threads never drive one flow.
- A re-submit or approval that raises is recorded the same way, and a
  cancelled request never leaves the job claimed.
- An unconfirmed booking the seller now holds (202 on the replay) becomes a
  held booking; a 400 on the replay keeps it unconfirmed.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from ad_buyer.clients.deals_client import DealBookingPendingApproval, DealsClientError
from ad_buyer.flows.deal_booking_flow import DealBookingFlow
from ad_buyer.models.deals import DealResponse, PricingInfo, ProductInfo, TermsInfo
from ad_buyer.models.flow_state import ExecutionStatus, ProductRecommendation
from ad_buyer.orchestration.multi_seller import (
    DealSelection,
    MultiSellerOrchestrator,
    OrchestrationResult,
)
from ad_buyer.services import booking_service

SELLER = "http://seller.test"


def _rec(product_id: str, cost: float = 1000.0) -> ProductRecommendation:
    return ProductRecommendation(
        product_id=product_id,
        product_name=product_id,
        publisher="pub",
        channel="branding",
        impressions=100_000,
        cpm=cost * 1000 / 100_000,
        cost=cost,
        status="pending_approval",
    )


def _deal(product_id: str) -> DealResponse:
    return DealResponse(
        deal_id=f"DEAL-{product_id}",
        deal_type="PD",
        status="active",
        quote_id=f"q-{product_id}",
        product=ProductInfo(product_id=product_id, name="x"),
        pricing=PricingInfo(base_cpm=10.0, final_cpm=10.0),
        terms=TermsInfo(impressions=100_000),
    )


def _selection(**kw) -> DealSelection:
    base = {"booked_deals": [], "failed_bookings": [], "total_spend": 0.0, "remaining_budget": 0.0}
    return DealSelection(**{**base, **kw})


def _flow(outcomes: dict[str, str], budget: float = 100_000.0, recs=None):
    """A flow whose orchestrator books, holds or fails each product.

    ``outcomes`` maps product_id -> "book" | "hold" | "fail" and can be
    changed between runs.
    """
    orch = AsyncMock(spec=MultiSellerOrchestrator)

    async def orchestrate(inventory_requirements, deal_params, budget, max_deals=3):
        pid = deal_params.product_id
        outcome = outcomes[pid]
        if outcome == "book":
            selection = _selection(booked_deals=[_deal(pid)])
        elif outcome == "hold":
            selection = _selection(
                pending_approvals=[
                    {
                        "quote_id": f"q-{pid}",
                        "approval_id": f"apr-{pid}",
                        "seller_id": "s",
                        "seller_url": SELLER,
                        "reserved_spend": 0.0,
                        "message": "held",
                        "booking_request": {"quote_id": f"q-{pid}"},
                    }
                ]
            )
        else:
            selection = _selection(failed_bookings=[{"error": "seller down"}])
        return OrchestrationResult(
            discovered_sellers=[], quote_results=[], ranked_quotes=[], selection=selection
        )

    orch.orchestrate.side_effect = orchestrate
    flow = DealBookingFlow(client=MagicMock(), orchestrator=orch)
    flow.state.campaign_brief = {
        "budget": budget,
        "start_date": "2027-01-10",
        "end_date": "2027-01-31",
    }
    flow.state.pending_approvals = recs or [_rec("p1"), _rec("p2")]
    flow.state.execution_status = ExecutionStatus.AWAITING_APPROVAL
    return flow, orch


def _quoted(orch) -> list[str]:
    return [c.kwargs["deal_params"].product_id for c in orch.orchestrate.call_args_list]


class TestRetryLeavesHeldLinesAlone:
    def test_retry_requotes_only_the_failed_line(self):
        outcomes = {"p1": "hold", "p2": "fail"}
        flow, orch = _flow(outcomes)

        first = flow.approve_all()
        assert first["status"] == "pending_seller_approval"
        assert [e["product_id"] for e in flow.state.seller_pending_approvals] == ["p1"]
        assert booking_service._job_status_from_result(first) == "pending_seller_approval"

        outcomes["p2"] = "book"
        orch.orchestrate.reset_mock()
        second = flow.approve_all()

        assert _quoted(orch) == ["p2"]  # p1 is held: not quoted again
        assert second["status"] == "success"
        assert [b.product_id for b in flow.state.booked_lines] == ["p2"]
        assert [e["product_id"] for e in flow.state.seller_pending_approvals] == ["p1"]

    def test_every_remaining_line_held_quotes_nothing(self):
        outcomes = {"p1": "hold", "p2": "book"}
        flow, orch = _flow(outcomes)
        flow.approve_all()
        orch.orchestrate.reset_mock()

        again = flow.approve_all()

        orch.orchestrate.assert_not_called()
        assert again["status"] == "pending_seller_approval"
        assert again["booked_now"] == 0
        assert "held for seller approval" in again["message"]

    def test_held_line_counts_against_the_budget_on_retry(self):
        # $1,500 budget. p1 ($1,000) is approved first and held by the
        # seller; approving p2 ($1,000) next would commit $2,000 if the
        # seller approves p1.
        outcomes = {"p1": "hold", "p2": "book"}
        flow, orch = _flow(outcomes, budget=1_500.0)
        assert flow.approve_recommendations(["p1"])["status"] == "pending_seller_approval"
        orch.orchestrate.reset_mock()

        retry = flow.approve_recommendations(["p1", "p2"])

        assert retry["status"] == "rejected"
        assert retry["budget"] == 500.0
        orch.orchestrate.assert_not_called()


class TestJobStatusFromResult:
    @pytest.mark.parametrize(
        ("result", "status"),
        [
            ({"status": "success"}, "completed"),
            ({"status": "success", "failed": [{"product_id": "p2"}]}, "partially_booked"),
            ({"status": "pending_seller_approval"}, "pending_seller_approval"),
            ({"status": "pending_seller_approval", "failed": [{}]}, "pending_seller_approval"),
            ({"status": "failed"}, "failed"),
            ({"status": "rejected"}, "failed"),
            ({}, "failed"),
        ],
    )
    def test_mapping(self, result, status):
        assert booking_service._job_status_from_result(result) == status

    def test_held_with_a_failed_line_can_be_approved_again(self):
        job = {"status": "approving", "errors": [], "_flow": MagicMock()}
        result = {"status": "pending_seller_approval", "failed": [{"product_id": "p2"}]}
        booking_service._finish_run(job, job["_flow"], result)
        assert job["status"] == "pending_seller_approval"
        assert booking_service.begin_approval(job) is None

    def test_held_with_nothing_failed_is_not_approved_again(self):
        job = {"status": "approving", "errors": [], "_flow": MagicMock()}
        booking_service._finish_run(job, job["_flow"], {"status": "pending_seller_approval"})
        assert booking_service.begin_approval(job)[0] == 400


class TestResubmitKeepsFailedLinesRetryable:
    @pytest.mark.asyncio
    async def test_failed_line_can_still_be_approved_after_the_held_one_books(self):
        outcomes = {"p1": "hold", "p2": "fail"}
        flow, orch = _flow(outcomes)
        job = {
            "status": "awaiting_approval",
            "errors": [],
            "booked_lines": [],
            "recommendations": [],
            "_flow": flow,
        }
        assert booking_service.begin_approval(job) is None
        await booking_service.approve_all("j", job, store=None, persist=lambda *_: None)
        assert job["status"] == "pending_seller_approval"

        # The seller approves p1; the re-submit books it. p2 is still unbooked.
        orch.resubmit_pending_booking.return_value = {
            "quote_id": "q-p1",
            "approval_id": "apr-p1",
            "status": "booked",
            "deal": _deal("p1"),
        }
        assert booking_service.begin_resubmit(job) is None
        await booking_service.resubmit("j", job, persist=lambda *_: None)

        assert [b["product_id"] for b in job["booked_lines"]] == ["p1"]
        assert job["status"] == "partially_booked"
        outcomes["p2"] = "book"
        assert booking_service.begin_approval(job) is None
        await booking_service.approve_all("j", job, store=None, persist=lambda *_: None)
        assert job["status"] == "completed"
        assert sorted(b["product_id"] for b in job["booked_lines"]) == ["p1", "p2"]


class TestOneClaimForApprovalAndResubmit:
    def _job(self, status):
        return {
            "status": status,
            "_approval_retryable": True,
            "seller_pending_approvals": [{"quote_id": "q"}],
            "_flow": object(),
        }

    def test_resubmit_refused_while_approving(self):
        job = self._job("failed")
        assert booking_service.begin_approval(job) is None
        refusal = booking_service.begin_resubmit(job)
        assert refusal[0] == 409 and "approval" in refusal[1]
        assert job["status"] == booking_service.APPROVING

    def test_approval_refused_while_resubmitting(self):
        job = self._job("partially_booked")
        assert booking_service.begin_resubmit(job) is None
        refusal = booking_service.begin_approval(job)
        assert refusal[0] == 409 and "re-submit" in refusal[1]
        assert job["status"] == booking_service.RESUBMITTING


class TestRunsAlwaysRecordTheirOutcome:
    def _job(self, flow):
        return {
            "status": "awaiting_approval",
            "errors": [],
            "booked_lines": [],
            "recommendations": [],
            "_flow": flow,
        }

    @pytest.mark.asyncio
    async def test_a_cancelled_request_does_not_leave_the_job_claimed(self):
        flow = MagicMock()
        flow.state.booked_lines = []
        flow.state.seller_pending_approvals = []
        flow.state.pending_approvals = []
        flow.state.errors = []

        def slow_approve_all():
            time.sleep(0.3)
            return {"status": "success", "booked": 1, "failed": []}

        flow.approve_all = slow_approve_all
        job = self._job(flow)
        persisted: list[str] = []
        assert booking_service.begin_approval(job) is None

        request = asyncio.ensure_future(
            booking_service.approve_all(
                "j", job, store=None, persist=lambda _id, j: persisted.append(j["status"])
            )
        )
        await asyncio.sleep(0.05)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert job["status"] == booking_service.APPROVING  # still booking

        for _ in range(50):
            if job["status"] != booking_service.APPROVING:
                break
            await asyncio.sleep(0.02)

        assert job["status"] == "completed"
        assert persisted[-1] == "completed"
        assert booking_service.begin_approval(job)[0] == 400  # completed, not stuck

    @pytest.mark.asyncio
    async def test_approval_and_resubmit_fail_the_same_way(self):
        def boom():
            raise RuntimeError("seller down")

        for run, what in (
            (
                lambda job: booking_service.approve_all(
                    "j", job, store=None, persist=lambda *_: None
                ),
                "Approval",
            ),
            (lambda job: booking_service.resubmit("j", job, persist=lambda *_: None), "Re-submit"),
        ):
            flow = MagicMock()
            flow.state.errors = []
            flow.approve_all = boom
            flow.resubmit_seller_approvals = boom
            job = {**self._job(flow), "status": booking_service.APPROVING}
            response = await run(job)
            assert response == {"status": "failed", "job_status": "failed", "error": "seller down"}
            assert job["status"] == "failed"
            assert job["errors"][-1] == f"{what} failed: seller down"


class TestConfirmingAnUnconfirmedBooking:
    ENTRY = {
        "quote_id": "q-1",
        "seller_id": "s",
        "seller_url": SELLER,
        "idempotency_key": "key-1",
        "booking_request": {"quote_id": "q-1"},
        "reserved_spend": 0.0,
    }

    def _orchestrator(self, book_deal):
        client = AsyncMock()
        client.book_deal = book_deal
        return MultiSellerOrchestrator(
            registry_client=AsyncMock(),
            deals_client_factory=lambda url, **kw: client,
            event_bus=AsyncMock(),
        )

    @pytest.mark.asyncio
    async def test_seller_now_holding_it_is_held(self):
        orch = self._orchestrator(
            AsyncMock(
                side_effect=DealBookingPendingApproval(
                    quote_id="q-1", approval_id="apr-1", message="held", body={}
                )
            )
        )
        outcome = await orch.confirm_unconfirmed_booking(dict(self.ENTRY))
        assert outcome["status"] == "held"
        assert outcome["approval_id"] == "apr-1"
        assert outcome["booking_request"] == {"quote_id": "q-1"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("code", "status"), [(400, "error"), (404, "not_booked"), (410, "not_booked")]
    )
    async def test_a_400_is_not_proof_nothing_was_booked(self, code, status):
        orch = self._orchestrator(
            AsyncMock(side_effect=DealsClientError("x", status_code=code, error_code="e"))
        )
        outcome = await orch.confirm_unconfirmed_booking(dict(self.ENTRY))
        assert outcome["status"] == status

    def test_flow_moves_a_held_confirmation_to_seller_pending_approvals(self):
        flow, orch = _flow({"p1": "book", "p2": "book"})
        flow.state.unconfirmed_bookings["p1"] = {"product_id": "p1", **self.ENTRY}
        orch.confirm_unconfirmed_booking.return_value = {
            "quote_id": "q-1",
            "status": "held",
            "approval_id": "apr-1",
            "message": "held",
            "booking_request": {"quote_id": "q-1"},
        }

        result = flow.approve_all()

        assert "p1" not in flow.state.unconfirmed_bookings
        [held] = flow.state.seller_pending_approvals
        assert held["product_id"] == "p1"
        assert held["approval_id"] == "apr-1"
        assert held["seller_url"] == SELLER
        assert _quoted(orch) == ["p2"]  # p1 neither re-quoted nor failed
        assert result["failed"] == []

    @pytest.mark.parametrize(("recorded", "expected"), [("EUR", "EUR"), (None, None)])
    def test_flow_keeps_the_reserved_currency_when_held(self, recorded, expected):
        """The held entry's reservation stays in the quote's currency (#192)."""
        flow, orch = _flow({"p1": "book"})
        entry = {"product_id": "p1", **self.ENTRY, "reserved_spend": 600.0}
        if recorded:
            entry["reserved_currency"] = recorded
        flow.state.unconfirmed_bookings["p1"] = entry
        orch.confirm_unconfirmed_booking.return_value = {
            "quote_id": "q-1",
            "status": "held",
            "approval_id": "apr-1",
            "message": "held",
            "booking_request": {"quote_id": "q-1"},
        }

        flow.approve_all()

        [held] = flow.state.seller_pending_approvals
        assert held["reserved_spend"] == 600.0
        assert held.get("reserved_currency") == expected
