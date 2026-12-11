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
import functools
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
    state = getattr(flow, "state", None)
    if state is None:
        return
    existing = set(job["errors"])
    for error in getattr(state, "errors", None) or []:
        if error not in existing:
            job["errors"].append(error)
            existing.add(error)


# Job statuses while booking work runs on a job. Approvals and re-submits
# share one busy check: while either runs, both are refused (409), so two
# threads never drive one flow and a client retry can't book twice.
APPROVING = "approving"
RESUBMITTING = "resubmitting"
_BUSY = {
    APPROVING: "An approval for this job is already in progress",
    RESUBMITTING: "A re-submit of this job's held bookings is already in progress",
}
# Approval outcomes that can be approved again: a retry books only lines
# that are neither booked nor held by a seller.
_RETRYABLE = ("failed", "partially_booked", "pending_seller_approval")

# Approval runs still in progress, kept referenced until they finish (see
# _run_claimed).
_RUNNING: set[asyncio.Task[Any]] = set()


def _job_status_from_result(result: dict[str, Any]) -> str:
    """Job status after an approval or re-submit run.

    - ``completed``: the run booked what it set out to, with no failures.
    - ``partially_booked``: some lines booked, some failed.
    - ``pending_seller_approval``: nothing booked yet, a seller is holding
      at least one booking for its operator.
    - ``failed``: nothing booked and nothing held.

    The last three can be approved again (when a line failed).
    """
    status = result.get("status")
    if status == "success":
        return "partially_booked" if result.get("failed") else "completed"
    if status == "pending_seller_approval":
        return "pending_seller_approval"
    return "failed"


def begin_approval(job: dict[str, Any]) -> tuple[int, str] | None:
    """Claim a job for approval, or say why it can't be approved now.

    Returns ``None`` after moving the job to ``approving``, otherwise an
    ``(http_status, detail)`` refusal. Callers must not ``await`` between
    reading the job and calling this, so the check-and-claim is atomic on
    the event loop.

    Approvable: ``awaiting_approval``, or an earlier approval that left a
    line failed (``failed`` / ``partially_booked`` /
    ``pending_seller_approval``): a retry books only what isn't booked or
    held by a seller.
    """
    status = job.get("status")
    if status in _BUSY:
        return 409, _BUSY[status]
    retryable = job.get("_approval_retryable", False) and status in _RETRYABLE
    if status != "awaiting_approval" and not retryable:
        return 400, f"Job is not awaiting approval. Current status: {status}"
    if not job.get("_flow"):
        return 500, "Flow state not available. Job may have expired."
    job["status"] = APPROVING
    job["updated_at"] = utc_now().isoformat()
    return None


def begin_resubmit(job: dict[str, Any]) -> tuple[int, str] | None:
    """Claim ``job`` for a re-submit, or say why it can't be: ``(http_status, detail)``.

    Same contract as :func:`begin_approval`: call it and set the status
    without awaiting in between. Refused while an approval or another
    re-submit runs.
    """
    status = job.get("status")
    if status in _BUSY:
        return 409, _BUSY[status]
    if not job.get("seller_pending_approvals"):
        return 400, f"Job has no bookings held for seller approval. Current status: {status}"
    if not job.get("_flow"):
        return 500, "Flow state not available. Job may have expired."
    job["status"] = RESUBMITTING
    job["updated_at"] = utc_now().isoformat()
    return None


def _refresh_from_flow(job: dict[str, Any], flow: Any) -> None:
    """Copy the flow's booked, held and recommended lines onto the job."""
    state = getattr(flow, "state", None)
    if state is None:
        return
    job["booked_lines"] = [b.model_dump(mode="json") for b in state.booked_lines]
    job["seller_pending_approvals"] = list(getattr(state, "seller_pending_approvals", None) or [])
    recommendations = getattr(state, "pending_approvals", None)
    if recommendations is not None:
        # Refresh so pollers see live approved/rejected statuses instead of
        # the stale pending snapshot (main PR #87).
        job["recommendations"] = [r.model_dump(mode="json") for r in recommendations]


def _finish_run(job: dict[str, Any], flow: Any, result: dict[str, Any]) -> None:
    """Record an approval or re-submit run's outcome on the job."""
    _merge_flow_errors(job, flow)
    job["status"] = _job_status_from_result(result)
    job["_approval_retryable"] = job["status"] in ("failed", "partially_booked") or bool(
        result.get("failed")
    )
    _refresh_from_flow(job, flow)
    job["updated_at"] = utc_now().isoformat()
    job["progress"] = 1.0


def _fail_run(job: dict[str, Any], flow: Any, exc: Exception, what: str) -> dict[str, Any]:
    """Record a run that raised. The job is ``failed`` and can be approved
    again (and re-submitted, while it has held bookings)."""
    logger.exception("%s failed", what)
    job.setdefault("errors", [])
    _merge_flow_errors(job, flow)
    job["errors"].append(f"{what} failed: {exc}")
    job["status"] = "failed"
    job["_approval_retryable"] = True
    _refresh_from_flow(job, flow)
    job["updated_at"] = utc_now().isoformat()
    return {"status": "failed", "job_status": "failed", "error": str(exc)}


async def _run_claimed(
    job_id: str,
    job: dict[str, Any],
    persist: PersistCallback,
    work: Callable[[], dict[str, Any]],
    what: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Run a claimed job's sync booking ``work`` off the event loop.

    Returns ``(result, None)`` on success, or ``(None, failure_response)``
    when ``work`` raised. Either way the job's outcome is recorded and
    persisted, and the job leaves ``approving`` / ``resubmitting``.

    The run is shielded: if the request is cancelled (client gone, server
    shutting down), the worker thread keeps booking anyway, so the run
    still finishes and records what it booked, instead of leaving the job
    claimed for good (every later request would get 409).
    """
    flow = job["_flow"]
    # A re-submit only touches held bookings: lines an earlier approval
    # failed to book are still unbooked after it, so they stay retryable.
    unbooked_lines_left = what == "Re-submit" and job.get("_approval_retryable", False)

    async def _run() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        try:
            result = await asyncio.to_thread(work)
        except Exception as exc:  # noqa: BLE001 - record and keep the job retryable
            failure = _fail_run(job, flow, exc, what)
            persist(job_id, job)
            return None, failure
        _finish_run(job, flow, result)
        if unbooked_lines_left:
            job["_approval_retryable"] = True
            if job["status"] == "completed":
                job["status"] = "partially_booked"
        persist(job_id, job)
        return result, None

    task = asyncio.ensure_future(_run())
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return await asyncio.shield(task)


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
            approval = await asyncio.to_thread(flow.approve_all)
            # Same mapping as the approve endpoints: never "completed" with
            # nothing booked, and pending_seller_approval when every
            # booking is held.
            _finish_run(job, flow, approval if isinstance(approval, dict) else {})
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


async def approve(
    job_id: str,
    job: dict[str, Any],
    approved_product_ids: list[str],
    *,
    store: Any,
    persist: PersistCallback,
) -> dict[str, Any]:
    """Execute approval for specific recommendations on a held job.

    The caller must have claimed the job with :func:`begin_approval`.
    """
    flow = job["_flow"]
    persist(job_id, job)
    # approve_recommendations() runs sync booking work (quotes, deals,
    # negotiation); offload it so the event loop stays responsive.
    result, failure = await _run_claimed(
        job_id,
        job,
        persist,
        functools.partial(flow.approve_recommendations, approved_product_ids),
        "Approval",
    )
    if failure is not None:
        return failure
    return {
        "status": result.get("status"),
        "job_status": job["status"],
        "approved_count": len(approved_product_ids),
        "booked": result.get("booked", 0),
        "booked_now": result.get("booked_now", result.get("booked", 0)),
        "failed": result.get("failed", []),
        "pending_seller_approval": result.get("pending_seller_approval", []),
        "total_cost": result.get("total_cost", 0),
    }


async def approve_all(
    job_id: str,
    job: dict[str, Any],
    *,
    store: Any,
    persist: PersistCallback,
) -> dict[str, Any]:
    """Execute approval for all recommendations on a held job.

    The caller must have claimed the job with :func:`begin_approval`.
    """
    flow = job["_flow"]
    persist(job_id, job)
    # approve_all() runs sync CrewAI work; offload it.
    result, failure = await _run_claimed(job_id, job, persist, flow.approve_all, "Approval")
    if failure is not None:
        return failure
    return {**result, "job_status": job["status"]}


async def resubmit(
    job_id: str,
    job: dict[str, Any],
    persist: Callable[[str, dict[str, Any]], None],
) -> dict[str, Any]:
    """Re-submit the bookings a seller is holding for approval.

    The job must have been claimed with ``begin_resubmit``. Runs
    ``DealBookingFlow.resubmit_seller_approvals`` (sync, it books through
    the orchestrator) off the event loop, then updates the job the same
    way the approve endpoints do, failure included.
    """
    flow = job["_flow"]
    persist(job_id, job)
    result, failure = await _run_claimed(
        job_id, job, persist, flow.resubmit_seller_approvals, "Re-submit"
    )
    if failure is not None:
        return failure
    return {**result, "job_status": job["status"]}
