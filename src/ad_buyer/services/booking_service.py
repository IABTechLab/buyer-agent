# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Campaign booking application service.

Owns the booking workflow logic that used to live inline in the HTTP
interface (``interfaces/api/main.py``): job-record construction, the
canonical ``DealBookingFlow`` execution (with the hold-for-approval
handoff), the approval execution, and persistence of job state to the
``DealStore`` jobs table (the durable source of truth).

State-management note: a live CrewAI ``Flow`` cannot be serialised and
rehydrated, so the approval handoff still requires the caller to hold the
live flow object in an in-memory registry for the lifetime of the job.
This service therefore operates on the caller's mutable ``job`` dict and
persists a durable snapshot after every transition; the interface keeps
only the thin in-memory registry + HTTP wiring.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from ..flows.deal_booking_flow import DealBookingFlow
from ..time_utils import utc_now

logger = logging.getLogger(__name__)

# Callback signature used to snapshot a job after each transition.
PersistCallback = Callable[[str, dict[str, Any]], None]


def new_job_record(brief: dict[str, Any], auto_approve: bool) -> dict[str, Any]:
    """Build a fresh in-memory job record for a booking request."""
    now = utc_now().isoformat()
    return {
        "status": "pending",
        "progress": 0.0,
        "brief": brief,
        "auto_approve": auto_approve,
        "budget_allocations": {},
        "recommendations": [],
        "booked_lines": [],
        "errors": [],
        "created_at": now,
        "updated_at": now,
    }


def _merge_flow_errors(job: dict[str, Any], flow: Any) -> None:
    """Propagate flow.state.errors into job['errors'] without duplicates.

    Mirrors the kickoff-path propagation on the approval
    paths: execution failures recorded on flow state during approval
    must reach the job record pollers see. Errors already copied at
    kickoff time are not appended twice.
    """
    if flow is None:
        return
    existing = set(job["errors"])
    for error in flow.state.errors:
        if error not in existing:
            job["errors"].append(error)
            existing.add(error)


def persist_job(store: Any, job_id: str, job: dict[str, Any]) -> None:
    """Best-effort snapshot of a job dict to the ``DealStore`` jobs table.

    Never raises -- logs and continues so the HTTP endpoint is unaffected
    by persistence failures.  A ``None`` store is a no-op.
    """
    if store is None:
        return
    try:
        store.save_job(
            job_id=job_id,
            status=job.get("status", "pending"),
            progress=job.get("progress", 0.0),
            brief=json.dumps(job.get("brief", {})),
            auto_approve=job.get("auto_approve", False),
            budget_allocs=json.dumps(job.get("budget_allocations", {})),
            recommendations=json.dumps(job.get("recommendations", [])),
            booked_lines=json.dumps(job.get("booked_lines", [])),
            errors=json.dumps(job.get("errors", [])),
        )
    except (sqlite3.Error, OSError, ValueError, AttributeError):
        logger.exception("Failed to persist job %s", job_id)


async def execute_booking(
    job_id: str,
    job: dict[str, Any],
    brief: dict[str, Any],
    auto_approve: bool,
    *,
    client: Any,
    store: Any,
    persist: PersistCallback,
) -> None:
    """Run the canonical DealBookingFlow, mutating ``job`` as it progresses.

    Mirrors the former ``api.main._run_booking_flow`` body: budget
    allocation + inventory research run inside the flow, results are
    surfaced onto ``job``, and the flow either auto-approves (booking
    executes via the orchestrator handoff) or holds for approval.

    The synchronous CrewAI ``flow.kickoff()`` / ``flow.approve_all()``
    calls are offloaded to worker threads via ``asyncio.to_thread`` so the
    caller's event loop stays responsive. The live flow is
    stashed on ``job['_flow']`` so the approval endpoints can resume it.
    """
    try:
        job["status"] = "running"
        job["progress"] = 0.1
        job["updated_at"] = utc_now().isoformat()
        persist(job_id, job)

        # Pass initial state via constructor -- CrewAI removed the
        # flow.state setter, so campaign_brief is supplied here.
        flow = DealBookingFlow(client, store=store, campaign_brief=brief)

        # Store flow reference for the approval handoff.
        job["_flow"] = flow

        job["progress"] = 0.2
        # offload the sync flow.kickoff() to a worker thread so
        # the event loop stays free while the crew agents block on LLM I/O.
        _result = await asyncio.to_thread(flow.kickoff)

        # Propagate any errors captured by flow steps into the job response
        # so the client sees failures instead of silent-success.
        _merge_flow_errors(job, flow)

        job["progress"] = 0.8
        job["budget_allocations"] = {
            k: v.model_dump(mode="json") for k, v in flow.state.budget_allocations.items()
        }
        job["recommendations"] = [r.model_dump(mode="json") for r in flow.state.pending_approvals]

        if auto_approve:
            # same reason as kickoff -- offload sync work.
            result = await asyncio.to_thread(flow.approve_all)
            _merge_flow_errors(job, flow)
            job["booked_lines"] = [b.model_dump(mode="json") for b in flow.state.booked_lines]
            job["seller_pending_approvals"] = list(
                getattr(flow.state, "seller_pending_approvals", None) or []
            )
            # Same mapping as the approve endpoints: a run where every
            # booking is held is pending_seller_approval, not completed.
            job["status"] = (
                _job_status_from_result(result) if isinstance(result, dict) else "completed"
            )
        else:
            job["status"] = "awaiting_approval"
            if not job["recommendations"]:
                # a job held for approval with an empty approval set
                # would previously "complete" silently when approved. Surface
                # the empty research result to pollers as a job error; the
                # status flow itself is unchanged.
                job["errors"].append(
                    "research produced no bookable recommendations; approval will book nothing"
                )

        job["progress"] = 0.9 if job["status"] == "awaiting_approval" else 1.0
        job["updated_at"] = utc_now().isoformat()
        persist(job_id, job)

    except Exception as e:  # noqa: BLE001 - top-level task handler; record any failure
        job["status"] = "failed"
        job["errors"].append(str(e))
        job["updated_at"] = utc_now().isoformat()
        persist(job_id, job)


def _job_status_from_result(result: dict[str, Any]) -> str:
    """Map a flow approval result to the booking job status."""
    status = result.get("status")
    if status == "success":
        return "completed"
    if status == "pending_seller_approval":
        return "pending_seller_approval"
    return "failed"


async def approve(
    job_id: str,
    job: dict[str, Any],
    approved_product_ids: list[str],
    *,
    store: Any,
    persist: PersistCallback,
) -> dict[str, Any]:
    """Execute approval for specific recommendations on a held job."""
    flow = job.get("_flow")
    result = flow.approve_recommendations(approved_product_ids)

    # propagate execution failures captured on flow state during
    # approval (mirrors the kickoff path).
    _merge_flow_errors(job, flow)

    job["status"] = _job_status_from_result(result)
    job["booked_lines"] = [b.model_dump(mode="json") for b in flow.state.booked_lines]
    job["seller_pending_approvals"] = list(
        getattr(flow.state, "seller_pending_approvals", None) or []
    )
    # Refresh recommendations so pollers see live approved/rejected
    # statuses instead of the stale pending snapshot (main PR #87).
    job["recommendations"] = [r.model_dump(mode="json") for r in flow.state.pending_approvals]
    job["updated_at"] = utc_now().isoformat()
    job["progress"] = 1.0
    persist(job_id, job)

    return {
        "status": result.get("status"),
        "approved_count": len(approved_product_ids),
        "booked": result.get("booked", 0),
        "total_cost": result.get("total_cost", 0),
    }


async def approve_all(
    job_id: str,
    job: dict[str, Any],
    *,
    store: Any,
    persist: PersistCallback,
) -> dict[str, Any]:
    """Execute approval for all recommendations on a held job."""
    flow = job.get("_flow")

    # approve_all() runs sync CrewAI work; offload it.
    result = await asyncio.to_thread(flow.approve_all)

    # propagate execution failures captured on flow state during
    # approval (mirrors the kickoff path).
    _merge_flow_errors(job, flow)

    job["status"] = _job_status_from_result(result)
    job["booked_lines"] = [b.model_dump(mode="json") for b in flow.state.booked_lines]
    job["seller_pending_approvals"] = list(
        getattr(flow.state, "seller_pending_approvals", None) or []
    )
    # Refresh recommendations so pollers see live approved/rejected
    # statuses instead of the stale pending snapshot (main PR #87).
    job["recommendations"] = [r.model_dump(mode="json") for r in flow.state.pending_approvals]
    job["updated_at"] = utc_now().isoformat()
    job["progress"] = 1.0
    persist(job_id, job)

    return result


RESUBMITTING = "resubmitting"


def begin_resubmit(job: dict[str, Any]) -> tuple[int, str] | None:
    """Claim ``job`` for a re-submit, or say why it can't be: ``(http_status, detail)``.

    Call it and set the status without awaiting in between, so two
    requests on one event loop can't both claim the job.
    """
    if job.get("status") == RESUBMITTING:
        return 409, "A re-submit of this job's held bookings is already in progress."
    if not job.get("seller_pending_approvals"):
        return 400, (
            f"Job has no bookings held for seller approval. Current status: {job['status']}"
        )
    if not job.get("_flow"):
        return 500, "Flow state not available. Job may have expired."
    job["_status_before_resubmit"] = job["status"]
    job["status"] = RESUBMITTING
    return None


async def resubmit(
    job_id: str,
    job: dict[str, Any],
    persist: Callable[[str, dict[str, Any]], None],
) -> dict[str, Any]:
    """Re-submit the bookings a seller is holding for approval.

    The job must have been claimed with ``begin_resubmit``. Runs
    ``DealBookingFlow.resubmit_seller_approvals`` (sync, it books through
    the orchestrator) off the event loop, then updates the job the same
    way the approve endpoints do. If the re-submit raises, the job goes
    back to the status it had, so it can be re-submitted again.
    """
    flow = job["_flow"]
    try:
        result = await asyncio.to_thread(flow.resubmit_seller_approvals)
    except Exception:
        job["status"] = job.pop("_status_before_resubmit", "pending_seller_approval")
        persist(job_id, job)
        raise
    job.pop("_status_before_resubmit", None)
    _merge_flow_errors(job, flow)

    job["status"] = _job_status_from_result(result)
    job["booked_lines"] = [b.model_dump(mode="json") for b in flow.state.booked_lines]
    job["seller_pending_approvals"] = list(flow.state.seller_pending_approvals)
    job["updated_at"] = utc_now().isoformat()
    persist(job_id, job)
    return result
