# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""FastAPI server for the Ad Buyer System."""

import logging
import sqlite3
import sys
import uuid
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator, model_validator
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from ... import __version__
from ...auth.dependencies import require_operator_key
from ...clients.meta_ads_client import MetaAdsClient
from ...clients.opendirect_client import OpenDirectClient
from ...config.settings import settings
from ...models.currency import DEFAULT_CURRENCY, normalize_currency_code, usd_named_limits_error
from ...services import booking_service
from ...storage import DealStore
from ...storage.order_store import OrderStore

logger = logging.getLogger(__name__)


def _current_settings():
    """Get the current settings from this module's namespace.

    Uses sys.modules lookup so that test patches to the module-level
    ``settings`` attribute are visible to the middleware at request time.
    """
    return sys.modules[__name__].settings


app = FastAPI(
    title="Ad Buyer Agent API",
    description=(
        "Automated advertising buyer agent using CrewAI and IAB OpenDirect 2.1. "
        "Orchestrates budget allocation, inventory research, recommendation "
        "consolidation, and deal booking against seller agent APIs."
    ),
    version=__version__,
    contact={"name": "IAB Tech Lab", "url": "https://iabtechlab.com"},
    license_info={"name": "Apache 2.0", "url": "https://www.apache.org/licenses/LICENSE-2.0"},
    openapi_tags=[
        {"name": "Health", "description": "Service health and readiness"},
        {"name": "Bookings", "description": "Campaign booking workflow lifecycle"},
        {"name": "Products", "description": "Seller inventory product search"},
        {"name": "Events", "description": "Event bus query endpoints"},
    ],
)

app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
    expose_headers=["*"],
)

# Mount MCP server (Streamable HTTP at /mcp)
# Starlette doesn't call mounted sub-app lifespans, so we must run the
# session manager ourselves to keep its task group alive.
from ..mcp_server import mcp as _mcp_server  # noqa: E402
from ..mcp_server import mount_mcp  # noqa: E402

mount_mcp(app)


@asynccontextmanager
async def lifespan(application):
    store = _get_order_store()
    if store is not None:
        application.include_router(_create_order_router(store))
    else:
        logger.warning("OrderStore unavailable at startup; order endpoints not mounted")

    async with _mcp_server.session_manager.run():
        yield


app.router.lifespan_context = lifespan

# Mount order status/audit router
from .order_endpoints import create_order_router  # noqa: E402

# Lazy OrderStore singleton
_order_store: OrderStore | None = None


def _get_order_store() -> OrderStore | None:
    """Return a lazily-initialised OrderStore singleton.

    Returns None (and logs a warning) if initialisation fails so that
    the API can continue operating without order persistence.
    """
    global _order_store
    if _order_store is not None:
        return _order_store
    try:
        current = _current_settings()
        _order_store = OrderStore(current.database_url)
        _order_store.connect()
        return _order_store
    except (sqlite3.Error, OSError, ValueError, AttributeError):
        logger.exception("Failed to initialise OrderStore; order endpoints unavailable")
        return None


def _mount_order_router() -> None:
    """Mount the order router if OrderStore initialises successfully."""
    store = _get_order_store()
    if store is not None:
        router = create_order_router(store)
        app.include_router(router)


_mount_order_router()

# Operator API key lifecycle (requires existing operator credential)
from .auth_endpoints import router as _auth_router  # noqa: E402

app.include_router(_auth_router)

# In-memory job storage (use Redis/DB in production)
jobs: dict[str, dict[str, Any]] = {}

# Lazy DealStore singleton
_deal_store: DealStore | None = None


def _get_store() -> DealStore | None:
    """Return a lazily-initialised DealStore singleton.

    Returns None (and logs a warning) if initialisation fails so that
    the API can continue operating with in-memory state only.
    """
    global _deal_store
    if _deal_store is not None:
        return _deal_store
    try:
        current = _current_settings()
        _deal_store = DealStore(current.database_url)
        _deal_store.connect()
        return _deal_store
    except (sqlite3.Error, OSError, ValueError, AttributeError):
        logger.exception("Failed to initialise DealStore; running without persistence")
        return None


# Lazy OrderStore singleton
_order_store: OrderStore | None = None


def _get_order_store() -> OrderStore | None:
    """Return a lazily-initialised OrderStore singleton.

    Returns None (and logs a warning) if initialisation fails so that
    the API can continue operating without order persistence.
    """
    global _order_store
    if _order_store is not None:
        return _order_store
    try:
        current = _current_settings()
        _order_store = OrderStore(current.database_url)
        _order_store.connect()
        return _order_store
    except (sqlite3.Error, OSError, ValueError, AttributeError):
        logger.exception("Failed to initialise OrderStore; running without order persistence")
        return None


# Mount buyer order status/audit endpoints
from .order_endpoints import create_order_router as _create_order_router  # noqa: E402


def _persist_job(job_id: str, job: dict[str, Any]) -> None:
    """Best-effort dual-write of a job dict to the DealStore.

    Thin wrapper delegating the persistence logic to
    ``booking_service.persist_job``; the DealStore singleton lookup stays
    here so tests can inject a store via ``_deal_store``.
    """
    booking_service.persist_job(_get_store(), job_id, job)


# Request/Response Models
class CampaignBrief(BaseModel):
    """Campaign brief for booking."""

    name: str = Field(..., min_length=1, max_length=100)
    objectives: list[str] = Field(..., min_length=1)
    budget: float = Field(..., gt=0)
    start_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    target_audience: dict[str, Any]
    kpis: dict[str, Any] = Field(default_factory=dict)
    channels: list[str] | None = None
    deal_types: list[Literal["PG", "PD", "PA"]] | None = Field(
        default=None,
        description=(
            'Preferred deal types, most preferred first (e.g. ["PG"] to buy display '
            "as programmatic guaranteed). Each seller is quoted the first of these "
            "its product is sold as. Case-insensitive; a single string is accepted. "
            "Omit to use the per-channel defaults."
        ),
    )
    currency: str = Field(
        default=DEFAULT_CURRENCY,
        description=(
            "ISO 4217 currency of the budget and of kpis.max_cpm / kpis.target_cpm. "
            "Sellers must quote in it; prices in other currencies are not compared."
        ),
    )

    @field_validator("deal_types", mode="before")
    @classmethod
    def _normalize_deal_types(cls, value: Any) -> Any:
        """Accept what the flow accepts: a single string, any case; de-duplicate."""
        if value is None:
            return None
        values = [value] if isinstance(value, str) else value
        if not isinstance(values, list):
            return value
        normalized: list[Any] = []
        for item in values:
            item = item.strip().upper() if isinstance(item, str) else item
            if item not in normalized:
                normalized.append(item)
        return normalized

    @field_validator("currency")
    @classmethod
    def _iso_currency(cls, value: str) -> str:
        return normalize_currency_code(value)

    @model_validator(mode="after")
    def _usd_limits_need_usd(self) -> "CampaignBrief":
        error = usd_named_limits_error(self.kpis, self.currency)
        if error:
            raise ValueError(error)
        return self


class BookingRequest(BaseModel):
    """Request to start a booking workflow."""

    brief: CampaignBrief
    auto_approve: bool = Field(
        default=False,
        description="Automatically approve all recommendations",
    )


class BookingResponse(BaseModel):
    """Response from booking creation."""

    job_id: str
    status: str
    message: str


class BookingStatus(BaseModel):
    """Status of a booking job."""

    job_id: str
    status: str
    progress: float
    budget_allocations: dict[str, Any] | None = None
    recommendations: list[dict[str, Any]] | None = None
    booked_lines: list[dict[str, Any]] | None = None
    seller_pending_approvals: list[dict[str, Any]] | None = None
    errors: list[str] | None = None
    created_at: str
    updated_at: str


class ApprovalRequest(BaseModel):
    """Request to approve recommendations."""

    approved_product_ids: list[str]


class ProductSearchRequest(BaseModel):
    """Request to search products."""

    channel: str | None = None
    format: str | None = None
    min_price: float | None = None
    max_price: float | None = None
    limit: int = Field(default=10, ge=1, le=50)


def _create_client() -> OpenDirectClient:
    """Create OpenDirect client from settings.

    Base URL precedence: first SELLER_ENDPOINTS entry, then the legacy
    OPENDIRECT_BASE_URL — see ``Settings.resolve_seller_base_url``.
    """
    return OpenDirectClient(
        base_url=settings.resolve_seller_base_url(),
        oauth_token=settings.opendirect_token,
        api_key=settings.opendirect_api_key,
        account_id=settings.opendirect_account_id,
        advertiser_brand_id=settings.opendirect_advertiser_brand_id,
    )


@app.get("/health", tags=["Health"])
async def health_check() -> dict[str, str]:
    """Health check endpoint."""
    return {"status": "healthy", "version": __version__}


@app.post("/bookings", response_model=BookingResponse, tags=["Bookings"])
async def create_booking(
    request: BookingRequest,
    background_tasks: BackgroundTasks,
    _operator=Depends(require_operator_key),
) -> BookingResponse:
    """Start a new booking workflow.

    Creates a background job that runs the full booking flow:
    1. Budget allocation
    2. Inventory research
    3. Recommendation consolidation
    4. (Optional) Automatic approval

    Use GET /bookings/{job_id} to check status.
    """
    job_id = str(uuid.uuid4())

    jobs[job_id] = booking_service.new_job_record(
        request.brief.model_dump(),
        request.auto_approve,
    )

    # Dual-write to SQLite
    _persist_job(job_id, jobs[job_id])

    # Run booking flow in background
    background_tasks.add_task(_run_booking_flow, job_id, request)

    return BookingResponse(
        job_id=job_id,
        status="pending",
        message="Booking workflow started. Use GET /bookings/{job_id} to check status.",
    )


@app.get("/bookings/{job_id}", response_model=BookingStatus, tags=["Bookings"])
async def get_booking_status(
    job_id: str,
    _operator=Depends(require_operator_key),
) -> BookingStatus:
    """Get status of a booking workflow."""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[job_id]
    return BookingStatus(
        job_id=job_id,
        status=job["status"],
        progress=job["progress"],
        budget_allocations=job.get("budget_allocations"),
        recommendations=job.get("recommendations"),
        booked_lines=job.get("booked_lines"),
        seller_pending_approvals=job.get("seller_pending_approvals"),
        errors=job.get("errors"),
        created_at=job["created_at"],
        updated_at=job["updated_at"],
    )


@app.post("/bookings/{job_id}/approve", tags=["Bookings"])
async def approve_recommendations(
    job_id: str,
    request: ApprovalRequest,
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """Approve specific recommendations for booking.

    Call this endpoint after the job reaches 'awaiting_approval' status.
    Pass the product IDs you want to approve for booking. A job that ended
    'failed' or 'partially_booked' after an approval can be approved again;
    lines already booked are not booked twice. While an approval runs the
    job is 'approving' and further approvals get 409.
    """
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[job_id]
    # Check and claim with no await in between: a concurrent or retried
    # request sees "approving" and gets 409 instead of booking again. A
    # failed or partially booked approval can be retried.
    refusal = booking_service.begin_approval(job)
    if refusal is not None:
        raise HTTPException(status_code=refusal[0], detail=refusal[1])

    return await booking_service.approve(
        job_id,
        job,
        request.approved_product_ids,
        store=_get_store(),
        persist=_persist_job,
    )


@app.post("/bookings/{job_id}/approve-all", tags=["Bookings"])
async def approve_all_recommendations(
    job_id: str,
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """Approve all recommendations for booking."""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[job_id]
    # Check and claim with no await in between: a concurrent or retried
    # request sees "approving" and gets 409 instead of booking again. A
    # failed or partially booked approval can be retried.
    refusal = booking_service.begin_approval(job)
    if refusal is not None:
        raise HTTPException(status_code=refusal[0], detail=refusal[1])

    # approve_all() runs sync CrewAI work; the service offloads
    # it to a worker thread so the event loop stays responsive.
    return await booking_service.approve_all(
        job_id,
        job,
        store=_get_store(),
        persist=_persist_job,
    )


@app.post("/bookings/{job_id}/resubmit", tags=["Bookings"])
async def resubmit_held_bookings(
    job_id: str,
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """Re-submit the bookings a seller is holding for its operator's approval.

    Call this after the seller has decided (the job lists the held bookings
    in ``seller_pending_approvals``). Each one is re-posted exactly as it
    was held, audience plan included. Approved bookings become booked lines;
    rejected or expired ones are dropped and reported; undecided ones stay
    held. The job status is updated as for ``approve``. While a re-submit
    runs the job is ``resubmitting``, and another re-submit gets 409.
    """
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[job_id]
    # Claim before any await, so a double click or a client retry can't
    # re-submit the same held bookings twice at once. The flow must still
    # be resident: it holds the recommendations and the orchestrator.
    refused = booking_service.begin_resubmit(job)
    if refused:
        raise HTTPException(status_code=refused[0], detail=refused[1])

    return await booking_service.resubmit(job_id, job, persist=_persist_job)


@app.get("/bookings", tags=["Bookings"])
async def list_bookings(
    status: str | None = None,
    limit: int = 20,
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """List all booking jobs."""
    job_list = []
    for job_id, job in jobs.items():
        if status and job["status"] != status:
            continue
        job_list.append(
            {
                "job_id": job_id,
                "status": job["status"],
                "campaign_name": job["brief"].get("name"),
                "budget": job["brief"].get("budget"),
                "created_at": job["created_at"],
            }
        )

    # Sort by created_at descending
    job_list.sort(key=lambda x: x["created_at"], reverse=True)

    return {"jobs": job_list[:limit], "total": len(job_list)}


@app.post("/products/search", tags=["Products"])
async def search_products(
    request: ProductSearchRequest,
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """Search available advertising products."""
    from ...tools.research.product_search import ProductSearchTool

    client = _create_client()
    tool = ProductSearchTool(client)

    result = tool._run(
        channel=request.channel,
        format=request.format,
        min_price=request.min_price,
        max_price=request.max_price,
        limit=request.limit,
    )

    return {"results": result}


# ---------------------------------------------------------------------------
# Event endpoints
# ---------------------------------------------------------------------------


@app.get("/events", tags=["Events"])
async def list_events(
    event_type: str | None = None,
    flow_id: str | None = None,
    session_id: str | None = None,
    limit: int = 50,
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """List events from the event bus.

    Queries the in-memory event bus for recent events, with optional
    filtering by event_type, flow_id, or session_id.
    """
    from ...events.bus import get_event_bus

    bus = await get_event_bus()
    events = await bus.list_events(
        flow_id=flow_id,
        event_type=event_type,
        session_id=session_id,
        limit=limit,
    )
    return {
        "events": [e.model_dump(mode="json") for e in events],
        "total": len(events),
    }


@app.get("/events/{event_id}", tags=["Events"])
async def get_event(
    event_id: str,
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """Retrieve a single event by ID."""
    from ...events.bus import get_event_bus

    bus = await get_event_bus()
    event = await bus.get_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return event.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Reporting endpoints (Meta Ads + seller deal performance; port of main PR #87)
# ---------------------------------------------------------------------------


@app.get("/reports/{job_id}", tags=["Reporting"])
async def get_campaign_report(
    job_id: str,
    date_range: str = "last_30d",
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """Get delivery reports for a completed booking job.

    Fetches data from:
    - Meta Ads API (for social channel bookings — campaign insights)
    - Seller agent deal performance API (for orchestrator-booked lines,
      keyed by the seller-issued ``deal_id``)

    Requires META_ACCESS_TOKEN + META_AD_ACCOUNT_ID + META_PAGE_ID in .env
    for Meta reporting.
    """
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[job_id]
    booked_lines = job.get("booked_lines", [])
    if not booked_lines:
        return {"job_id": job_id, "message": "No booked lines to report on", "reports": []}

    # Social lines carry the META-issued campaign id as order_id/deal_id.
    meta_campaign_ids = [
        b.get("order_id") or b.get("deal_id")
        for b in booked_lines
        if b.get("channel") in ("social", "meta")
    ]
    seller_lines = [
        b for b in booked_lines if b.get("channel") not in ("social", "meta") and b.get("deal_id")
    ]

    reports: list[dict[str, Any]] = []

    if meta_campaign_ids and settings.meta_access_token:
        try:
            from ...tools.reporting.meta_reporting import MetaReportingTool

            tool = MetaReportingTool()
            reports.append(
                {
                    "source": "Meta",
                    "campaign_ids": meta_campaign_ids,
                    "report": tool._run(campaign_ids=meta_campaign_ids, date_preset=date_range),
                }
            )
        except Exception as e:  # noqa: BLE001 - reporting is best-effort per source
            reports.append(
                {
                    "source": "Meta",
                    "campaign_ids": meta_campaign_ids,
                    "error": _sanitize_meta_error(e),
                }
            )
    elif meta_campaign_ids:
        reports.append(
            {
                "source": "Meta",
                "campaign_ids": meta_campaign_ids,
                "message": (
                    "Meta not configured — set META_ACCESS_TOKEN, META_AD_ACCOUNT_ID, META_PAGE_ID"
                ),
            }
        )

    if seller_lines:
        seller_url = settings.resolve_seller_base_url().rstrip("/")
        seller_reports = []
        for b in seller_lines:
            deal_id = b["deal_id"]
            try:
                r = httpx.get(
                    f"{seller_url}/api/v1/deals/{deal_id}/performance",
                    timeout=30,
                )
                r.raise_for_status()
                seller_reports.append(
                    {
                        "deal_id": deal_id,
                        "channel": b.get("channel"),
                        "performance": r.json(),
                    }
                )
            except Exception as e:  # noqa: BLE001 - reporting is best-effort per deal
                seller_reports.append(
                    {
                        "deal_id": deal_id,
                        "channel": b.get("channel"),
                        "error": str(e),
                    }
                )
        reports.append(
            {
                "source": "Seller",
                "seller_url": seller_url,
                "deals": seller_reports,
            }
        )

    return {
        "job_id": job_id,
        "campaign_name": job.get("brief", {}).get("name"),
        "date_range": date_range,
        "reports": reports,
    }


def _sanitize_meta_error(e: Exception) -> str:
    """Strip access tokens from Meta API error messages before returning to client."""
    msg = str(e)
    if settings.meta_access_token and settings.meta_access_token in msg:
        msg = msg.replace(settings.meta_access_token, "***")
    return msg


@app.get("/meta/campaigns", tags=["Reporting"])
async def meta_list_campaigns(
    limit: int = 10,
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """List Meta Ads campaigns directly from the ad account (no booking job required).

    Returns campaigns with id, name, status, and objective.
    Requires META_ACCESS_TOKEN and META_AD_ACCOUNT_ID in .env.
    """
    if not (settings.meta_access_token and settings.meta_ad_account_id):
        raise HTTPException(
            status_code=503,
            detail="Meta not configured — set META_ACCESS_TOKEN, META_AD_ACCOUNT_ID in .env",
        )
    try:
        account_id = settings.meta_ad_account_id.replace("act_", "")
        r = httpx.get(
            f"https://graph.facebook.com/{settings.meta_api_version}/act_{account_id}/campaigns",
            params={
                "fields": "id,name,effective_status,objective,daily_budget,created_time",
                "limit": limit,
                "access_token": settings.meta_access_token,
            },
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        campaigns = data.get("data", [])
        return {
            "ad_account_id": settings.meta_ad_account_id,
            "campaigns": campaigns,
            "count": len(campaigns),
        }
    except Exception as e:  # noqa: BLE001 - proxy endpoint; sanitize and surface
        raise HTTPException(status_code=502, detail=_sanitize_meta_error(e)) from e


@app.get("/meta/report", tags=["Reporting"])
async def meta_direct_report(
    campaign_ids: str,
    date_preset: str = "last_30d",
    _operator=Depends(require_operator_key),
) -> dict[str, Any]:
    """Pull insights directly from Meta Ads by campaign ID(s).

    Args:
        campaign_ids: Comma-separated Meta campaign IDs
        date_preset: last_7d | last_14d | last_30d | last_90d | this_month

    Returns spend, impressions, reach, clicks, CTR, CPM per campaign.
    Requires META_ACCESS_TOKEN and META_AD_ACCOUNT_ID in .env.
    """
    if not (settings.meta_access_token and settings.meta_ad_account_id):
        raise HTTPException(
            status_code=503,
            detail="Meta not configured — set META_ACCESS_TOKEN, META_AD_ACCOUNT_ID in .env",
        )
    ids = [cid.strip() for cid in campaign_ids.split(",") if cid.strip()]
    if not ids:
        raise HTTPException(
            status_code=400,
            detail="campaign_ids must be a comma-separated list of Meta campaign IDs",
        )
    try:
        client = MetaAdsClient(
            access_token=settings.meta_access_token,
            ad_account_id=settings.meta_ad_account_id,
            page_id=settings.meta_page_id,
            api_version=settings.meta_api_version,
        )

        # Fetch campaign details for each ID
        campaign_details: dict[str, dict] = {}
        for cid in ids:
            r = httpx.get(
                f"https://graph.facebook.com/{settings.meta_api_version}/{cid}",
                params={
                    "fields": "id,name,effective_status,objective,daily_budget,created_time",
                    "access_token": settings.meta_access_token,
                },
                timeout=30,
            )
            if r.status_code == 200:
                campaign_details[cid] = r.json()

        # Fetch insights per campaign
        insight_fields = [
            "campaign_name",
            "spend",
            "impressions",
            "reach",
            "frequency",
            "clicks",
            "ctr",
            "cpm",
        ]
        rows = []
        for cid in ids:
            details = campaign_details.get(cid, {})
            insights = client.get_insights(cid, date_preset=date_preset, fields=insight_fields)
            insight = insights[0] if insights else {}
            rows.append(
                {
                    "campaign_id": cid,
                    "campaign_name": details.get("name") or insight.get("campaign_name", cid),
                    "status": details.get("effective_status", "UNKNOWN"),
                    "objective": details.get("objective", ""),
                    "daily_budget": details.get("daily_budget", ""),
                    "created_time": details.get("created_time", ""),
                    "spend": float(insight.get("spend", 0)),
                    "impressions": int(insight.get("impressions", 0)),
                    "reach": int(insight.get("reach", 0)),
                    "frequency": float(insight.get("frequency", 0)),
                    "clicks": int(insight.get("clicks", 0)),
                    "ctr": float(insight.get("ctr", 0)),
                    "cpm": float(insight.get("cpm", 0)),
                }
            )

        summary = {
            "total_spend": round(sum(r["spend"] for r in rows), 2),
            "total_impressions": sum(r["impressions"] for r in rows),
            "total_clicks": sum(r["clicks"] for r in rows),
            "total_reach": sum(r["reach"] for r in rows),
        }
        return {
            "ad_account_id": settings.meta_ad_account_id,
            "date_preset": date_preset,
            "campaigns": rows,
            "summary": summary,
        }
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - proxy endpoint; sanitize and surface
        raise HTTPException(status_code=502, detail=_sanitize_meta_error(e)) from e


async def _run_booking_flow(job_id: str, request: BookingRequest) -> None:
    """Background task to run the booking flow.

    Thin adapter over ``booking_service.execute_booking``: wires the
    OpenDirect client, the DealStore, and the persistence callback, then
    hands off to the service which owns the canonical DealBookingFlow run
    (including the worker-thread offload of the sync kickoff).
    """
    await booking_service.execute_booking(
        job_id,
        jobs[job_id],
        request.brief.model_dump(),
        request.auto_approve,
        client=_create_client(),
        store=_get_store(),
        persist=_persist_job,
    )


def run_server(host: str = "0.0.0.0", port: int = 8001) -> None:
    """Run the API server."""
    import uvicorn

    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_server()
