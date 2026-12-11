# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Tests for the campaign booking application service (EP-2.2).

Exercises ``ad_buyer.services.booking_service`` directly: job-record
construction, DealStore persistence, the DealBookingFlow execution
handoff (with the sync-kickoff worker-thread offload), and approval
execution -- happy paths and edge cases.
"""

from __future__ import annotations

import threading

import pytest

from ad_buyer.services import booking_service
from ad_buyer.storage.deal_store import DealStore

DB_URL = "sqlite:///:memory:"


@pytest.fixture
def store():
    s = DealStore(DB_URL)
    s.connect()
    yield s
    s.disconnect()


def _brief() -> dict:
    return {
        "name": "Test Campaign",
        "objectives": ["awareness"],
        "budget": 50000,
        "start_date": "2026-07-01",
        "end_date": "2026-07-31",
        "target_audience": {"geo": ["US"]},
    }


# ---------------------------------------------------------------------------
# Job record + persistence
# ---------------------------------------------------------------------------


class TestNewJobRecord:
    def test_shape(self):
        job = booking_service.new_job_record(_brief(), auto_approve=True)
        assert job["status"] == "pending"
        assert job["progress"] == 0.0
        assert job["auto_approve"] is True
        assert job["brief"]["name"] == "Test Campaign"
        assert job["created_at"] == job["updated_at"]
        for key in ("budget_allocations", "recommendations", "booked_lines", "errors"):
            assert key in job


class TestPersistJob:
    def test_writes_to_store(self, store):
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        job["status"] = "running"
        job["progress"] = 0.5
        booking_service.persist_job(store, "job-001", job)

        stored = store.get_job("job-001")
        assert stored is not None
        assert stored["status"] == "running"
        assert stored["progress"] == 0.5
        assert stored["brief"]["name"] == "Test Campaign"

    def test_none_store_is_noop(self):
        # Must not raise.
        booking_service.persist_job(None, "job-x", {"status": "pending"})

    def test_upserts(self, store):
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        booking_service.persist_job(store, "job-002", job)
        job["status"] = "completed"
        job["progress"] = 1.0
        booking_service.persist_job(store, "job-002", job)
        stored = store.get_job("job-002")
        assert stored["status"] == "completed"
        assert stored["progress"] == 1.0


# ---------------------------------------------------------------------------
# Flow execution
# ---------------------------------------------------------------------------


class _FakeState:
    def __init__(self):
        self.errors: list = []
        self.budget_allocations: dict = {}
        self.pending_approvals: list = []
        self.booked_lines: list = []


class _FakeFlow:
    """Stand-in for DealBookingFlow that records the kickoff thread."""

    def __init__(self, *args, **kwargs):
        self.state = _FakeState()
        self.kickoff_thread: str | None = None
        self.approve_all_thread: str | None = None

    def kickoff(self):
        self.kickoff_thread = threading.current_thread().name
        return {}

    def approve_all(self):
        self.approve_all_thread = threading.current_thread().name
        return {"status": "success"}

    def approve_recommendations(self, ids):
        return {"status": "success", "booked": len(ids), "total_cost": 0}


class _FakeRecommendation:
    """Minimal pending-approval stand-in with a model_dump()."""

    def __init__(self, product_id: str = "prod-1"):
        self.product_id = product_id

    def model_dump(self, mode: str = "python"):
        return {"product_id": self.product_id}


@pytest.mark.asyncio
class TestExecuteBooking:
    async def test_holds_for_approval(self, store, monkeypatch):
        created: list[_FakeFlow] = []

        def _factory(*args, **kwargs):
            f = _FakeFlow()
            created.append(f)
            return f

        monkeypatch.setattr(booking_service, "DealBookingFlow", _factory)

        job = booking_service.new_job_record(_brief(), auto_approve=False)
        await booking_service.execute_booking(
            "j1",
            job,
            _brief(),
            auto_approve=False,
            client=object(),
            store=store,
            persist=lambda jid, j: booking_service.persist_job(store, jid, j),
        )

        assert job["status"] == "awaiting_approval"
        assert job["_flow"] is created[0]
        # kickoff must run off the main thread.
        assert created[0].kickoff_thread is not None
        assert "MainThread" not in created[0].kickoff_thread
        # Persisted snapshot exists.
        assert store.get_job("j1")["status"] == "awaiting_approval"

    async def test_auto_approve_completes(self, store, monkeypatch):
        created: list[_FakeFlow] = []
        monkeypatch.setattr(
            booking_service,
            "DealBookingFlow",
            lambda *a, **k: created.append(_FakeFlow()) or created[-1],
        )

        job = booking_service.new_job_record(_brief(), auto_approve=True)
        await booking_service.execute_booking(
            "j2",
            job,
            _brief(),
            auto_approve=True,
            client=object(),
            store=store,
            persist=lambda jid, j: booking_service.persist_job(store, jid, j),
        )

        assert job["status"] == "completed"
        assert created[0].approve_all_thread is not None
        assert "MainThread" not in created[0].approve_all_thread

    @pytest.mark.parametrize(
        ("flow_status", "job_status"),
        [("pending_seller_approval", "pending_seller_approval"), ("failed", "failed")],
    )
    async def test_auto_approve_maps_flow_status(self, store, monkeypatch, flow_status, job_status):
        # Same mapping as the approve endpoints: every booking held by the
        # seller is pending_seller_approval, every booking failed is failed.
        held = [{"product_id": "prod-1", "quote_id": "q-1", "approval_id": "apr-1"}]

        class _Flow(_FakeFlow):
            def approve_all(self):
                if flow_status == "pending_seller_approval":
                    self.state.seller_pending_approvals = list(held)
                return {"status": flow_status}

        monkeypatch.setattr(booking_service, "DealBookingFlow", lambda *a, **k: _Flow())

        job = booking_service.new_job_record(_brief(), auto_approve=True)
        await booking_service.execute_booking(
            "j-held",
            job,
            _brief(),
            auto_approve=True,
            client=object(),
            store=store,
            persist=lambda jid, j: booking_service.persist_job(store, jid, j),
        )

        assert job["status"] == job_status
        assert job["progress"] == 1.0
        if flow_status == "pending_seller_approval":
            assert job["seller_pending_approvals"] == held

    async def test_resubmit_updates_job(self, store):
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        flow = _FakeFlow()
        flow.state.seller_pending_approvals = [{"quote_id": "q-1"}]

        def _resubmit():
            flow.state.seller_pending_approvals = []
            return {"status": "success", "booked": 1}

        flow.resubmit_seller_approvals = _resubmit
        job["_flow"] = flow
        job["status"] = "pending_seller_approval"

        result = await booking_service.resubmit(
            "j-re", job, persist=lambda jid, j: booking_service.persist_job(store, jid, j)
        )

        assert result["status"] == "success"
        assert job["status"] == "completed"
        assert job["seller_pending_approvals"] == []
        assert store.get_job("j-re")["status"] == "completed"

    async def test_failure_is_recorded(self, store, monkeypatch):
        def _boom(*args, **kwargs):
            raise RuntimeError("flow blew up")

        monkeypatch.setattr(booking_service, "DealBookingFlow", _boom)

        job = booking_service.new_job_record(_brief(), auto_approve=False)
        await booking_service.execute_booking(
            "j3",
            job,
            _brief(),
            auto_approve=False,
            client=object(),
            store=store,
            persist=lambda jid, j: booking_service.persist_job(store, jid, j),
        )

        assert job["status"] == "failed"
        assert any("flow blew up" in e for e in job["errors"])


@pytest.mark.asyncio
class TestApproval:
    async def test_approve_all(self, store):
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        job["_flow"] = _FakeFlow()
        result = await booking_service.approve_all(
            "j4", job, store=store, persist=lambda jid, j: None
        )
        assert result["status"] == "success"
        assert job["status"] == "completed"
        assert job["progress"] == 1.0

    async def test_approve_specific(self, store):
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        job["_flow"] = _FakeFlow()
        result = await booking_service.approve(
            "j5", job, ["p1", "p2"], store=store, persist=lambda jid, j: None
        )
        assert result["status"] == "success"
        assert result["approved_count"] == 2
        assert job["status"] == "completed"

    async def test_approve_refreshes_recommendation_statuses(self, store):
        """Approval must re-dump recommendations so pollers see live
        approved/rejected statuses, not the stale pending snapshot (main PR #87)."""
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        flow = _FakeFlow()
        flow.state.pending_approvals = [_FakeRecommendation("p1")]
        job["_flow"] = flow
        job["recommendations"] = [{"product_id": "stale"}]

        await booking_service.approve("j5b", job, ["p1"], store=store, persist=lambda jid, j: None)

        assert job["recommendations"] == [{"product_id": "p1"}]

    async def test_approve_all_refreshes_recommendation_statuses(self, store):
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        flow = _FakeFlow()
        flow.state.pending_approvals = [_FakeRecommendation("p2")]
        job["_flow"] = flow
        job["recommendations"] = [{"product_id": "stale"}]

        await booking_service.approve_all("j4b", job, store=store, persist=lambda jid, j: None)

        assert job["recommendations"] == [{"product_id": "p2"}]

    async def test_approve_all_propagates_flow_errors(self, store):
        """Execution failures during approval must land in job['errors'].

        Mirrors the kickoff-path propagation: a booking failure
        recorded on flow.state.errors during approve_all() was previously
        dropped, so pollers saw a failed job with no reason.
        """
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        flow = _FakeFlow()

        def _failing_approve_all():
            flow.state.errors.append("Booking failed for prod-1: seller 502")
            return {"status": "failed", "booked": 0}

        flow.approve_all = _failing_approve_all
        job["_flow"] = flow

        result = await booking_service.approve_all(
            "j6", job, store=store, persist=lambda jid, j: None
        )

        assert result["status"] == "failed"
        assert job["status"] == "failed"
        assert any("Booking failed for prod-1" in e for e in job["errors"])

    async def test_approve_propagates_flow_errors(self, store):
        """approve() must propagate flow.state.errors like approve_all()."""
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        flow = _FakeFlow()

        def _failing_approve(ids):
            flow.state.errors.append("Booking failed for prod-9: no viable quotes")
            return {"status": "failed", "booked": 0, "total_cost": 0}

        flow.approve_recommendations = _failing_approve
        job["_flow"] = flow

        result = await booking_service.approve(
            "j7", job, ["prod-9"], store=store, persist=lambda jid, j: None
        )

        assert result["status"] == "failed"
        assert any("Booking failed for prod-9" in e for e in job["errors"])

    async def test_approval_does_not_duplicate_kickoff_errors(self, store):
        """Errors already propagated at kickoff must not be duplicated."""
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        flow = _FakeFlow()
        flow.state.errors.append("Branding research failed: boom")
        # Kickoff path already copied it onto the job.
        job["errors"].append("Branding research failed: boom")
        job["_flow"] = flow

        await booking_service.approve_all("j8", job, store=store, persist=lambda jid, j: None)

        assert job["errors"].count("Branding research failed: boom") == 1


@pytest.mark.asyncio
class TestZeroRecommendationVisibility:
    """A job held for approval with nothing to approve must say so."""

    async def test_awaiting_approval_with_zero_recommendations_records_error(
        self, store, monkeypatch
    ):
        monkeypatch.setattr(booking_service, "DealBookingFlow", lambda *a, **k: _FakeFlow())

        job = booking_service.new_job_record(_brief(), auto_approve=False)
        await booking_service.execute_booking(
            "j9",
            job,
            _brief(),
            auto_approve=False,
            client=object(),
            store=store,
            persist=lambda jid, j: booking_service.persist_job(store, jid, j),
        )

        # Status flow unchanged -- the job still holds for approval...
        assert job["status"] == "awaiting_approval"
        # ...but the empty result is now visible to pollers.
        assert any("no bookable recommendations" in e for e in job["errors"])
        assert any("no bookable recommendations" in e for e in store.get_job("j9")["errors"])

    async def test_no_error_when_recommendations_exist(self, store, monkeypatch):
        flow = _FakeFlow()
        flow.state.pending_approvals = [_FakeRecommendation()]
        monkeypatch.setattr(booking_service, "DealBookingFlow", lambda *a, **k: flow)

        job = booking_service.new_job_record(_brief(), auto_approve=False)
        await booking_service.execute_booking(
            "j10",
            job,
            _brief(),
            auto_approve=False,
            client=object(),
            store=store,
            persist=lambda jid, j: booking_service.persist_job(store, jid, j),
        )

        assert job["status"] == "awaiting_approval"
        assert job["errors"] == []


@pytest.mark.asyncio
class TestBookedLinePersistSerialization:
    """Persisting a real BookedLine must survive json.dumps.

    Run #16: the FIRST real seller deal booked, then approve() 500'd —
    BookedLine.model_dump() emitted a datetime `booked_at` and
    persist_job's json.dumps raised. Every model_dump feeding persist
    must use mode="json".
    """

    @staticmethod
    def _flow_with_real_booked_line():
        from datetime import UTC, datetime

        from ad_buyer.models.flow_state import BookedLine

        flow = _FakeFlow()
        flow.state.booked_lines = [
            BookedLine(
                deal_id="DEMO-23993C1327C7",
                product_id="prod-a2d9d5a6",
                product_name="Premium Display - Homepage",
                channel="branding",
                impressions=1_666_666,
                cpm=15.0,
                cost=24_999.99,
                booking_status="booked",
                booked_at=datetime.now(UTC),
            )
        ]
        return flow

    async def test_approve_persists_booked_lines_with_datetimes(self, store):
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        job["_flow"] = self._flow_with_real_booked_line()
        result = await booking_service.approve(
            "j-ser-1",
            job,
            ["prod-a2d9d5a6"],
            store=store,
            persist=lambda jid, j: booking_service.persist_job(store, jid, j),
        )
        assert result["status"] == "success"
        assert job["status"] == "completed"
        assert job["booked_lines"][0]["deal_id"] == "DEMO-23993C1327C7"
        assert isinstance(job["booked_lines"][0]["booked_at"], str)

    async def test_approve_all_persists_booked_lines_with_datetimes(self, store):
        job = booking_service.new_job_record(_brief(), auto_approve=False)
        job["_flow"] = self._flow_with_real_booked_line()
        result = await booking_service.approve_all(
            "j-ser-2",
            job,
            store=store,
            persist=lambda jid, j: booking_service.persist_job(store, jid, j),
        )
        assert result["status"] == "success"
        assert isinstance(job["booked_lines"][0]["booked_at"], str)
