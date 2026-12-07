"""Booking approvals: no double booking, no event-loop blocking, honest status, retry.

On main:
- a retried approve-all (client timeout + retry) passed the
  ``awaiting_approval`` check while the first was still booking, and booked
  every line twice;
- ``/approve`` ran the sync booking on the event loop, stalling every
  other request for the whole booking;
- auto-approve reported ``completed`` even when nothing booked;
- a failed or partial approval left the job ``failed`` for good.
"""

import asyncio
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from ad_buyer.flows.deal_booking_flow import DealBookingFlow
from ad_buyer.models.deals import DealResponse, PricingInfo, ProductInfo, TermsInfo
from ad_buyer.models.flow_state import BookedLine, ExecutionStatus, ProductRecommendation
from ad_buyer.orchestration.multi_seller import (
    DealSelection,
    MultiSellerOrchestrator,
    OrchestrationResult,
)
from ad_buyer.services import booking_service

# ---------------------------------------------------------------------------
# Flow: a retried approval never books a line twice
# ---------------------------------------------------------------------------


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


def _result(deal_params, booked: bool) -> OrchestrationResult:
    deals = []
    if booked:
        deals = [
            DealResponse(
                deal_id=f"DEAL-{deal_params.product_id}",
                deal_type="PD",
                status="active",
                quote_id=f"q-{deal_params.product_id}",
                product=ProductInfo(product_id=deal_params.product_id, name="x"),
                pricing=PricingInfo(base_cpm=10.0, final_cpm=10.0),
                terms=TermsInfo(impressions=deal_params.impressions),
            )
        ]
    return OrchestrationResult(
        discovered_sellers=[],
        quote_results=[],
        ranked_quotes=[],
        selection=DealSelection(
            booked_deals=deals,
            failed_bookings=[] if booked else [{"error": "seller down"}],
            total_spend=0.0,
            remaining_budget=0.0,
        ),
    )


def _flow(fail_products: set[str], budget: float = 100_000.0):
    orch = AsyncMock(spec=MultiSellerOrchestrator)

    async def orchestrate(inventory_requirements, deal_params, budget, max_deals=3):
        return _result(deal_params, booked=deal_params.product_id not in fail_products)

    orch.orchestrate.side_effect = orchestrate
    flow = DealBookingFlow(client=MagicMock(), orchestrator=orch)
    flow.state.campaign_brief = {
        "budget": budget,
        "start_date": "2027-01-10",
        "end_date": "2027-01-31",
    }
    flow.state.pending_approvals = [_rec("p1"), _rec("p2")]
    flow.state.execution_status = ExecutionStatus.AWAITING_APPROVAL
    return flow, orch


def _booked_products(orch) -> list[str]:
    return [c.kwargs["deal_params"].product_id for c in orch.orchestrate.call_args_list]


class TestFlowRetryIsIdempotent:
    def test_second_approve_all_books_nothing_again(self):
        flow, orch = _flow(fail_products=set())

        first = flow.approve_all()
        second = flow.approve_all()

        assert first["booked_now"] == 2
        assert second["status"] == "success"
        assert second["booked_now"] == 0
        assert sorted(_booked_products(orch)) == ["p1", "p2"]  # each once
        assert len(flow.state.booked_lines) == 2

    def test_retry_after_partial_books_only_the_failed_line(self):
        fail = {"p2"}
        flow, orch = _flow(fail_products=fail)

        first = flow.approve_all()
        fail.clear()
        retry = flow.approve_all()

        assert first["status"] == "success" and first["failed"]
        assert retry["booked_now"] == 1
        assert _booked_products(orch) == ["p1", "p2", "p2"]  # p1 never re-sent
        assert sorted(b.product_id for b in flow.state.booked_lines) == ["p1", "p2"]

    def test_retry_naming_only_remaining_line_keeps_booked_line_approved(self):
        fail = {"p2"}
        flow, _ = _flow(fail_products=fail)
        flow.approve_all()
        fail.clear()

        flow.approve_recommendations(["p2"])

        statuses = {r.product_id: r.status for r in flow.state.pending_approvals}
        assert statuses == {"p1": "approved", "p2": "approved"}

    def test_retry_budget_accounts_for_booked_lines(self):
        # Budget 1,500: p1 ($1,000) books, p2 fails. Retrying p2 ($1,000)
        # would exceed what is left ($500), so the ceiling refuses it.
        fail = {"p2"}
        flow, orch = _flow(fail_products=fail, budget=1_500.0)
        flow.state.pending_approvals = [_rec("p1")]
        flow.approve_all()
        flow.state.pending_approvals.append(_rec("p2"))
        fail.clear()

        retry = flow.approve_all()

        assert retry["status"] == "rejected"
        assert _booked_products(orch) == ["p1"]

    def test_nothing_booked_in_this_run_is_failed(self):
        fail = {"p1", "p2"}
        flow, _ = _flow(fail_products=fail)

        assert flow.approve_all()["status"] == "failed"


# ---------------------------------------------------------------------------
# Service: claim, honest status
# ---------------------------------------------------------------------------


def _job(status: str = "awaiting_approval", **extra) -> dict:
    return {**booking_service.new_job_record({}, False), "status": status, **extra}


class TestBeginApproval:
    def test_claims_awaiting_job(self):
        job = _job(_flow=object())
        assert booking_service.begin_approval(job) is None
        assert job["status"] == booking_service.APPROVING

    def test_in_progress_is_409(self):
        job = _job(booking_service.APPROVING, _flow=object())
        assert booking_service.begin_approval(job)[0] == 409

    @pytest.mark.parametrize("status", ["failed", "partially_booked"])
    def test_failed_approval_is_retryable(self, status):
        job = _job(status, _flow=object(), _approval_retryable=True)
        assert booking_service.begin_approval(job) is None

    @pytest.mark.parametrize("status", ["completed", "running", "pending"])
    def test_other_states_are_400(self, status):
        assert booking_service.begin_approval(_job(status, _flow=object()))[0] == 400

    def test_research_failure_is_not_retryable(self):
        # "failed" without an approval behind it (kickoff crashed).
        assert booking_service.begin_approval(_job("failed", _flow=object()))[0] == 400

    def test_missing_flow_is_500(self):
        assert booking_service.begin_approval(_job())[0] == 500


class TestJobStatusFromApproval:
    @pytest.mark.parametrize(
        ("result", "status"),
        [
            ({"status": "success", "failed": []}, "completed"),
            ({"status": "success", "failed": [{"product_id": "p2"}]}, "partially_booked"),
            ({"status": "failed", "failed": [{"product_id": "p1"}]}, "failed"),
            ({"status": "rejected"}, "failed"),
        ],
    )
    def test_mapping(self, result, status):
        assert booking_service._job_status_from_approval(result) == status


class TestAutoApproveReportsWhatBooked:
    @pytest.mark.asyncio
    async def test_nothing_booked_is_not_completed(self, monkeypatch):
        class Flow:
            def __init__(self, *a, **k):
                self.state = MagicMock(
                    errors=[], booked_lines=[], pending_approvals=[], budget_allocations={}
                )

            def kickoff(self):
                return None

            def approve_all(self):
                return {"status": "failed", "booked": 0, "failed": [{"product_id": "p1"}]}

        monkeypatch.setattr(booking_service, "DealBookingFlow", Flow)
        job = booking_service.new_job_record({}, True)

        await booking_service.execute_booking(
            "j", job, {}, True, client=None, store=None, persist=lambda *_: None
        )

        assert job["status"] == "failed"
        assert job["_approval_retryable"] is True


# ---------------------------------------------------------------------------
# API, end to end through the real app
# ---------------------------------------------------------------------------


class _StubFlow:
    """Books one line per approval call; each booking takes ``delay`` seconds."""

    def __init__(self, fail: bool = False, delay: float = 0.3):
        self.state = MagicMock(errors=[], booked_lines=[], pending_approvals=[])
        self.calls, self.fail, self.delay = 0, fail, delay

    def _book(self):
        self.calls += 1
        time.sleep(self.delay)
        if self.fail:
            return {"status": "failed", "booked": 0, "failed": [{"product_id": "p1"}]}
        self.state.booked_lines.append(
            BookedLine(
                deal_id=f"DEAL-{self.calls}",
                product_id="p1",
                product_name="P",
                channel="branding",
                impressions=1000,
                cpm=10.0,
                cost=10.0,
                booking_status="booked",
                booked_at=datetime.now(UTC),
            )
        )
        return {"status": "success", "booked": len(self.state.booked_lines), "failed": []}

    def approve_all(self):
        return self._book()

    def approve_recommendations(self, ids):
        return self._book()


@pytest.fixture
def api_client(monkeypatch):
    from ad_buyer.auth.dependencies import require_operator_key
    from ad_buyer.interfaces.api import main as api

    monkeypatch.setattr(api, "_persist_job", lambda *a, **k: None)
    api.app.dependency_overrides[require_operator_key] = lambda: None
    transport = httpx.ASGITransport(app=api.app)
    yield api, httpx.AsyncClient(transport=transport, base_url="http://buyer")
    api.app.dependency_overrides.pop(require_operator_key, None)


def _seed(api, job_id: str, flow) -> None:
    api.jobs[job_id] = {**_job(), "_flow": flow}


class TestApprovalApi:
    @pytest.mark.asyncio
    async def test_concurrent_approve_all_books_once(self, api_client):
        api, client = api_client
        flow = _StubFlow()
        _seed(api, "dup", flow)

        responses = await asyncio.gather(
            client.post("/bookings/dup/approve-all"), client.post("/bookings/dup/approve-all")
        )

        assert sorted(r.status_code for r in responses) == [200, 409]
        assert flow.calls == 1
        assert api.jobs["dup"]["status"] == "completed"

    @pytest.mark.asyncio
    async def test_approve_does_not_block_the_event_loop(self, api_client):
        api, client = api_client
        _seed(api, "slow", _StubFlow(delay=1.0))

        async def health_delay():
            start = time.monotonic()
            await asyncio.sleep(0.1)
            await client.get("/health")
            return time.monotonic() - start - 0.1

        _, delay = await asyncio.gather(
            client.post("/bookings/slow/approve", json={"approved_product_ids": ["p1"]}),
            health_delay(),
        )

        assert delay < 0.5

    @pytest.mark.asyncio
    async def test_failed_approval_can_be_retried(self, api_client):
        api, client = api_client
        flow = _StubFlow(fail=True)
        _seed(api, "retry", flow)

        first = await client.post("/bookings/retry/approve-all")
        assert first.json()["job_status"] == "failed"
        flow.fail = False
        second = await client.post("/bookings/retry/approve-all")
        third = await client.post("/bookings/retry/approve-all")

        assert second.status_code == 200
        assert api.jobs["retry"]["status"] == "completed"
        assert third.status_code == 400  # completed jobs are final
        assert flow.calls == 2

    @pytest.mark.asyncio
    async def test_exception_during_approval_leaves_job_retryable(self, api_client):
        api, client = api_client
        flow = _StubFlow()
        flow.approve_all = MagicMock(side_effect=RuntimeError("seller timeout"))
        _seed(api, "boom", flow)

        response = await client.post("/bookings/boom/approve-all")

        assert response.json()["status"] == "failed"
        assert api.jobs["boom"]["status"] == "failed"
        assert any("seller timeout" in e for e in api.jobs["boom"]["errors"])
        flow.approve_all = flow._book
        assert (await client.post("/bookings/boom/approve-all")).status_code == 200
