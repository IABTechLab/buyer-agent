# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Deal Booking Flow - main workflow for booking advertising deals."""

import json
import logging
import re
import sqlite3
import uuid
from datetime import UTC, date, datetime
from typing import Any

from crewai.flow.flow import Flow, and_, listen, start
from pydantic import ValidationError

from ..async_utils import run_async
from ..booking.recommendation_guard import (
    RecommendationBounds,
    validate_and_clamp_recommendation,
)
from ..booking.spend_ceiling import SpendCeilingExceeded, enforce_spend_ceiling
from ..clients.opendirect_client import OpenDirectClient
from ..crews.channel_crews import (
    create_branding_crew,
    create_ctv_crew,
    create_mobile_crew,
    create_performance_crew,
    create_social_crew,
)
from ..crews.portfolio_crew import create_portfolio_crew
from ..events.helpers import emit_event_sync
from ..events.models import EventType
from ..models.audience_plan import AudiencePlan
from ..models.currency import DEFAULT_CURRENCY, normalize_currency_code, usd_named_limits_error
from ..models.flow_state import (
    BookedLine,
    BookingState,
    ChannelAllocation,
    ChannelBrief,
    ExecutionStatus,
    ProductRecommendation,
)
from ..models.ucp import SignalType
from ..orchestration.multi_seller import (
    DealParams,
    InventoryRequirements,
    MultiSellerOrchestrator,
    NegotiationConfig,
    OrchestrationResult,
)
from ..storage.deal_store import DealStore

logger = logging.getLogger(__name__)

# Fenced code blocks (``` or ```json) in crew output. DOTALL body match;
# the closing fence is required so a dangling fence is not over-matched.
# Module-level because ``Flow`` is a pydantic model: an underscore-prefixed
# class attribute would be wrapped as a ModelPrivateAttr.
_FENCED_BLOCK_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


# ---------------------------------------------------------------------------
# Channel -> deals-API mapping (folded in from the retired CampaignPipeline,
# adapted to this flow's channel vocabulary)
# ---------------------------------------------------------------------------

# Maps this flow's channel names to the media_type string used by the
# orchestrator's InventoryRequirements for seller discovery.
_CHANNEL_MEDIA_TYPE_MAP: dict[str, str] = {
    "branding": "display",
    "ctv": "ctv",
    "mobile_app": "mobile",
    "performance": "display",
}

# Maps discovery/inventory media types onto the SHARED pricing MediaType
# enum (digital | ctv | linear_tv) that QuoteRequest/DealRequest validate
# against. Discovery speaks inventory vocabulary ("display", "mobile");
# the quote/deal wire speaks the contract library's — one string cannot
# serve both.
_PRICING_MEDIA_TYPE_MAP: dict[str, str] = {
    "display": "digital",
    "mobile": "digital",
    "video": "digital",
    "digital": "digital",
    "ctv": "ctv",
    "linear": "linear_tv",
    "linear_tv": "linear_tv",
}

# Default deal types to request per channel.
_CHANNEL_DEAL_TYPES: dict[str, list[str]] = {
    "branding": ["PD", "PA"],
    "ctv": ["PG", "PD"],
    "mobile_app": ["PD", "PA"],
    "performance": ["PD", "PA"],
}

_VALID_DEAL_TYPES = ("PG", "PD", "PA")


def _brief_deal_type_preference(brief: dict[str, Any]) -> tuple[list[str] | None, list[str]]:
    """Read the brief's deal-type preference: ``(deal_types, invalid_values)``.

    Accepts ``deal_types`` (list, or a single string) at the top level or in
    ``kpis``; ``kpis.deal_type`` is accepted as a single value. Values are
    upper-cased and de-duplicated in order. ``deal_types`` is None when the
    brief states no preference, so the per-channel defaults apply.
    """
    kpis = brief.get("kpis")
    kpis = kpis if isinstance(kpis, dict) else {}
    raw: Any = brief.get("deal_types")
    if raw is None:
        raw = kpis.get("deal_types")
    if raw is None:
        # A null kpis.deal_types must not hide a set kpis.deal_type.
        raw = kpis.get("deal_type")
    if raw is None:
        return None, []
    values = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else [raw]
    preferred: list[str] = []
    invalid: list[str] = []
    for value in values:
        normalized = value.strip().upper() if isinstance(value, str) else None
        if normalized in _VALID_DEAL_TYPES:
            if normalized not in preferred:
                preferred.append(normalized)
        else:
            invalid.append(repr(value))
    return (preferred or None), invalid


def build_default_orchestrator(registry_client: Any = None) -> MultiSellerOrchestrator:
    """Build the production MultiSellerOrchestrator from settings.

    Registry discovery is config-driven (``create_booking_registry``): the
    real AAMP registry when AAMP_REGISTRY_URL is set, otherwise the
    operator's SELLER_ENDPOINTS, otherwise the legacy registry at
    IAB_SERVER_URL; per-seller DealsClients are
    created for whichever seller URLs discovery returns.

    The orchestrator is wired to the global event bus singleton -- the
    same bus the API's ``/events`` endpoint reads -- so
    ``product.resolution`` and the audit-class ``negotiation.*`` events
    are observable on the live surface (without a bus,
    ``_emit`` silently no-ops).

    Args:
        registry_client: Optional discovery client to use instead of the
            settings-driven registry (e.g. a fixed seller list when the
            caller names the seller).
    """
    from ..clients.deals_client import DealsClient
    from ..config.settings import get_settings
    from ..events.bus import get_event_bus_sync
    from ..registry import create_booking_registry

    settings = get_settings()
    return MultiSellerOrchestrator(
        registry_client=(
            registry_client if registry_client is not None else create_booking_registry(settings)
        ),
        deals_client_factory=lambda seller_url, **kwargs: DealsClient(seller_url, **kwargs),
        event_bus=get_event_bus_sync(),
        negotiation_config=NegotiationConfig.from_settings(settings),
        catalog_client_factory=(
            _make_catalog_client if settings.product_resolution_enabled else None
        ),
        # SGP vendor-approval gate. Inert by default
        # (SGP_ENFORCE=false -> no client, no calls, byte-identical
        # behavior). SGP_ENFORCE=true without SGP_API_KEY yields an
        # enforcing orchestrator with NO client, which fails closed at
        # discovery -- enforcement must never silently book unverified
        # vendors because a key is missing.
        sgp_client=_build_sgp_client(settings),
        sgp_enforce=settings.sgp_enforce,
        sgp_unknown_policy=settings.sgp_unknown_vendor_policy,
    )


def _build_sgp_client(settings: Any) -> Any | None:
    """SGPClient for the vendor-approval gate, or None when not needed.

    A client is only constructed when the gate will actually consult it:
    ``SGP_ENFORCE`` on AND ``SGP_API_KEY`` non-empty. Enforcing without a
    key logs loudly and returns None; the orchestrator then fails closed
    (no sellers pass discovery) rather than booking unverifiable vendors.
    """
    if not settings.sgp_enforce:
        return None
    if not settings.sgp_api_key:
        logger.error(
            "SGP_ENFORCE is on but SGP_API_KEY is empty; the SGP "
            "vendor-approval gate will FAIL CLOSED (no sellers pass "
            "discovery) until a key is configured."
        )
        return None
    from ..clients.sgp_client import SGPClient

    return SGPClient(
        api_key=settings.sgp_api_key,
        base_url=settings.sgp_base_url,
        cache_ttl_seconds=settings.sgp_cache_ttl_seconds,
        timeout=settings.sgp_timeout_seconds,
        max_retries=settings.sgp_max_retries,
        retry_backoff_seconds=settings.sgp_retry_backoff_seconds,
    )


def _make_catalog_client(seller_url: str, **kwargs: Any) -> Any:
    """Per-seller catalog client for cross-seller product resolution.

    The seller serves the shared catalog surface (``GET /products``) at the
    same base URL as its deals API, so an OpenDirect client pointed at the
    seller's own URL reads THAT seller's catalog.
    """
    from ..clients.opendirect_client import OpenDirectClient

    return OpenDirectClient(seller_url, **kwargs)


# Used when the brief has no usable flight dates.
_DEFAULT_FLIGHT_DAYS = 30


def _flight_days(brief: dict[str, Any]) -> int:
    """Days in the brief's flight, counting both the first and the last."""
    try:
        start = date.fromisoformat(str(brief.get("start_date")))
        end = date.fromisoformat(str(brief.get("end_date")))
    except ValueError:
        return _DEFAULT_FLIGHT_DAYS
    days = (end - start).days + 1
    return days if days > 0 else _DEFAULT_FLIGHT_DAYS


def _pick_optimization_goal(requested: str, campaign: dict[str, Any]) -> str:
    """Return ``requested`` if valid for the campaign's objective, else Meta's recommended goal."""
    valid = campaign.get("valid_optimization_goals")
    if isinstance(valid, str):
        try:
            valid = json.loads(valid)
        except ValueError:
            valid = None
    if not isinstance(valid, list) or not valid or requested in valid:
        return requested
    chosen = campaign.get("recommended_optimization_goal") or requested
    if chosen != requested:
        logger.warning(
            "optimization_goal %s is not valid for campaign %s; using Meta's recommended %s",
            requested,
            campaign.get("campaign_id", ""),
            chosen,
        )
    return chosen


class DealBookingFlow(Flow[BookingState]):
    """Event-driven flow for end-to-end deal booking workflow.

    Flow steps:
    1. Receive and validate campaign brief
    2. Portfolio manager allocates budget across channels
    3. Channel specialists research inventory (parallel)
    4. Consolidate recommendations for approval
    5. Human approval checkpoint
    6. Execute bookings
    7. Confirm and report
    """

    def __init__(
        self,
        client: OpenDirectClient,
        store: DealStore | None = None,
        orchestrator: MultiSellerOrchestrator | None = None,
        **state_kwargs: Any,
    ):
        """Initialize the flow with OpenDirect client and optional persistence.

        Args:
            client: OpenDirect API client for publisher interactions
            store: Optional DealStore for persisting deal state. When None,
                the flow behaves identically to before (in-memory only).
            orchestrator: MultiSellerOrchestrator used to execute approved
                bookings against real sellers (quotes -> deals contract).
                When None, a default production orchestrator is built
                lazily from settings on first booking.
            **state_kwargs: Initial state field values for the underlying
                ``BookingState``.  CrewAI >=1.14 made ``Flow`` a Pydantic
                model and removed the legacy ``state`` setter, so initial
                state is now supplied via the ``initial_state=`` field on
                ``Flow.__init__`` rather than as ad-hoc keyword arguments.
        """
        if state_kwargs:
            # CrewAI >=1.14 expects ``initial_state`` to be the typed
            # state model instance (or None), not a loose dict.  Build a
            # ``BookingState`` from the supplied kwargs so callers can
            # keep passing fields by name (e.g. ``campaign_brief=...``).
            super().__init__(initial_state=BookingState(**state_kwargs))
        else:
            super().__init__()
        self._client = client
        self._store = store
        self._orchestrator = orchestrator

    def _get_orchestrator(self) -> MultiSellerOrchestrator:
        """Return the booking orchestrator, building the default lazily."""
        if self._orchestrator is None:
            self._orchestrator = build_default_orchestrator()
        return self._orchestrator

    # ------------------------------------------------------------------
    # Persistence helpers (best-effort dual-write)
    # ------------------------------------------------------------------

    @staticmethod
    def _pricing_rationale(base_cpm: float | None, final_cpm: float | None) -> str | None:
        """Assemble the truthful pricing audit line for a booked deal.

        The seller's own quote ``rationale`` is computed
        from the pricing-engine decision BEFORE a target-grant overwrites
        ``final_cpm``, so it can report the base/list price as the "Final
        price" while the deal actually struck at a concession. The buyer
        therefore assembles its own line from the seller's CONFIRMED deal
        pricing — base and final stated separately — so the audit text
        can never contradict the booked ``final_cpm``.
        """
        parts: list[str] = []
        if isinstance(base_cpm, (int, float)) and not isinstance(base_cpm, bool):
            parts.append(f"Base price: ${base_cpm:.2f} CPM")
        if isinstance(final_cpm, (int, float)) and not isinstance(final_cpm, bool):
            parts.append(f"Final price: ${final_cpm:.2f} CPM")
        return " | ".join(parts) or None

    def _persist_booking(self, deal_id: str, booked_line: Any) -> None:
        """Best-effort persist a booking record to the store.

        The record is keyed by the SELLER-issued deal id, the quote id it
        was booked from, and the confirmed terms (carried in metadata; the
        booking_records schema is unchanged).

        Never raises -- logs and continues on failure so the flow is
        unaffected by persistence errors.

        Args:
            deal_id: The store deal row this booking belongs to.
            booked_line: A BookedLine instance from flow state.
        """
        if self._store is None:
            return
        try:
            metadata = json.dumps(
                {
                    "seller_deal_id": getattr(booked_line, "deal_id", None),
                    "quote_id": getattr(booked_line, "quote_id", None),
                    "seller_id": getattr(booked_line, "seller_id", None),
                    "final_cpm": getattr(booked_line, "cpm", None),
                    "currency": getattr(booked_line, "currency", None),
                    "rationale": getattr(booked_line, "rationale", None),
                }
            )
            self._store.save_booking_record(
                deal_id=deal_id,
                order_id=getattr(booked_line, "order_id", None),
                line_id=getattr(booked_line, "line_id", None),
                channel=getattr(booked_line, "channel", ""),
                impressions=getattr(booked_line, "impressions", 0),
                cost=getattr(booked_line, "cost", 0.0),
                booking_status=getattr(booked_line, "booking_status", "pending"),
                metadata=metadata,
            )
        except (sqlite3.Error, OSError, ValueError, AttributeError):
            logger.exception("Failed to persist booking for deal %s", deal_id)

    def _persist_deal_status(
        self, deal_id: str, new_status: str, *, terms: dict[str, Any] | None = None
    ) -> None:
        """Best-effort update deal status in the store.

        Uses DealStore.update_deal_status() which enforces state machine
        transitions when both statuses are valid BuyerDealStatus values.

        Args:
            deal_id: The deal to update.
            new_status: New status value.
            terms: Seller-confirmed booking terms, written in the same
                commit as the status (see ``DealStore.record_booking_terms``).
        """
        if self._store is None:
            return
        try:
            # ``terms`` only when there are some, so a store without the
            # parameter still takes plain status updates.
            extra = {"terms": terms} if terms else {}
            ok = self._store.update_deal_status(deal_id, new_status, triggered_by="system", **extra)
            if not ok:
                logger.warning(
                    "State machine rejected transition to %s for deal %s",
                    new_status,
                    deal_id,
                )
        except (sqlite3.Error, OSError, ValueError, AttributeError):
            logger.exception(
                "Failed to persist status change to %s for deal %s",
                new_status,
                deal_id,
            )

    @start()
    def receive_campaign_brief(self) -> dict[str, Any]:
        """Entry point: validate and store campaign brief."""
        brief = self.state.campaign_brief

        # Validate required fields
        required = ["objectives", "budget", "start_date", "end_date", "target_audience"]
        missing = [f for f in required if f not in brief]

        if missing:
            self.state.errors.append(f"Missing required fields: {missing}")
            self.state.execution_status = ExecutionStatus.VALIDATION_FAILED
            return {"status": "failed", "errors": self.state.errors}

        # Validate budget
        if brief.get("budget", 0) <= 0:
            self.state.errors.append("Budget must be greater than 0")
            self.state.execution_status = ExecutionStatus.VALIDATION_FAILED
            return {"status": "failed", "errors": self.state.errors}

        # Validate the optional deal-type preference
        _, invalid_deal_types = _brief_deal_type_preference(brief)
        if invalid_deal_types:
            self.state.errors.append(
                f"Invalid deal_types {', '.join(invalid_deal_types)}: expected PG, PD or PA"
            )
            self.state.execution_status = ExecutionStatus.VALIDATION_FAILED
            return {"status": "failed", "errors": self.state.errors}

        # Validate the currency and that the price limits are in it
        try:
            currency = self._campaign_currency()
        except ValueError as exc:
            currency_error: str | None = str(exc)
        else:
            currency_error = usd_named_limits_error(brief.get("kpis"), currency)
        if currency_error:
            self.state.errors.append(currency_error)
            self.state.execution_status = ExecutionStatus.VALIDATION_FAILED
            return {"status": "failed", "errors": self.state.errors}

        self.state.execution_status = ExecutionStatus.BRIEF_RECEIVED
        self.state.updated_at = datetime.now(UTC)

        # Emit campaign.created event
        emit_event_sync(
            EventType.CAMPAIGN_CREATED,
            flow_type="deal_booking",
            payload={"name": brief.get("name", ""), "budget": brief.get("budget", 0)},
        )

        return {"status": "success", "brief": brief}

    @listen(receive_campaign_brief)
    def plan_audience(self, brief_result: dict[str, Any]) -> dict[str, Any]:
        """Plan audience targeting strategy using UCP.

        This step analyzes the target_audience from the campaign brief and:
        1. Discovers available signals from sellers via UCP
        2. Matches requirements to inventory capabilities
        3. Estimates coverage per channel
        4. Identifies any audience gaps

        The audience plan is used to inform budget allocation.
        """
        if brief_result.get("status") != "success":
            return brief_result

        target_audience = self.state.campaign_brief.get("target_audience", {})

        if not target_audience:
            # No audience targeting specified - skip planning
            return {
                "status": "success",
                "audience_plan": None,
                "message": "No audience targeting specified",
            }

        try:
            # Create audience plan from campaign requirements
            audience_plan = self._create_audience_plan(target_audience)
            self.state.audience_plan = audience_plan

            # Estimate coverage per channel using UCP
            coverage_estimates = self._estimate_channel_coverage(target_audience)
            self.state.audience_coverage_estimates = coverage_estimates

            # Identify gaps
            gaps = self._identify_audience_gaps(target_audience, coverage_estimates)
            self.state.audience_gaps = gaps

            self.state.updated_at = datetime.now(UTC)

            return {
                "status": "success",
                "audience_plan": audience_plan,
                "coverage_estimates": coverage_estimates,
                "gaps": gaps,
            }

        except Exception as e:  # noqa: BLE001 - audience planning is optional; must not fail the flow
            # Don't fail the flow - audience planning is optional
            self.state.errors.append(f"Audience planning warning: {e}")
            return {"status": "success", "audience_plan": None, "error": str(e)}

    def _create_audience_plan(self, target_audience: dict[str, Any]) -> dict[str, Any]:
        """Create an audience plan from target_audience specification."""
        plan_id = f"plan_{uuid.uuid4().hex[:8]}"

        # Extract targeting components
        demographics = target_audience.get("demographics", {})
        interests = target_audience.get("interests", [])
        behaviors = target_audience.get("behaviors", [])
        exclusions = target_audience.get("exclusions", [])

        # Determine required signal types
        signal_types = []
        if demographics:
            signal_types.append(SignalType.IDENTITY.value)
        if interests or target_audience.get("content_categories"):
            signal_types.append(SignalType.CONTEXTUAL.value)
        if behaviors or target_audience.get("intent"):
            signal_types.append(SignalType.REINFORCEMENT.value)

        return {
            "plan_id": plan_id,
            "target_demographics": demographics,
            "target_interests": interests if isinstance(interests, list) else [],
            "target_behaviors": behaviors if isinstance(behaviors, list) else [],
            "exclusions": exclusions if isinstance(exclusions, list) else [],
            "requested_signal_types": signal_types,
            "audience_expansion_enabled": target_audience.get("expand_audience", True),
            "expansion_factor": target_audience.get("expansion_factor", 1.0),
        }

    def _estimate_channel_coverage(self, target_audience: dict[str, Any]) -> dict[str, float]:
        """Estimate audience coverage per channel."""
        # Base coverage factors
        base_factors = {
            "branding": 0.85,  # Display/video has broad reach
            "ctv": 0.65,  # CTV is more limited
            "mobile_app": 0.70,  # App inventory varies
            "performance": 0.80,  # Remarketing depends on pools
        }

        # Adjust based on targeting complexity
        complexity_penalty = 0.0

        if target_audience.get("demographics"):
            complexity_penalty += 0.10

        if target_audience.get("behaviors"):
            complexity_penalty += 0.20  # Behavioral has lower coverage

        if target_audience.get("interests"):
            complexity_penalty += 0.05  # Contextual is widely available

        # Calculate coverage per channel
        coverage = {}
        for channel, base in base_factors.items():
            adjusted = max(0.1, base - complexity_penalty)
            coverage[channel] = round(adjusted * 100, 1)

        return coverage

    def _identify_audience_gaps(
        self,
        target_audience: dict[str, Any],
        coverage_estimates: dict[str, float],
    ) -> list[str]:
        """Identify audience requirements that may have gaps."""
        gaps = []

        # Check for low-coverage targeting
        if target_audience.get("behaviors"):
            gaps.append("behavioral_targeting: coverage may be limited (35-45%)")

        if target_audience.get("demographics", {}).get("income"):
            gaps.append("income_targeting: coverage typically 50-60%")

        # Check for channels with very low coverage
        for channel, coverage in coverage_estimates.items():
            if coverage < 40:
                gaps.append(f"{channel}: low coverage ({coverage}%), consider broader targeting")

        return gaps

    @listen(plan_audience)
    def allocate_budget(self, audience_result: dict[str, Any]) -> dict[str, Any]:
        """Portfolio manager determines channel budget allocation."""
        if audience_result.get("status") != "success":
            return audience_result

        try:
            # Create and run portfolio crew
            portfolio_crew = create_portfolio_crew(
                client=self._client,
                campaign_brief=self.state.campaign_brief,
            )

            result = portfolio_crew.kickoff()

            # The portfolio crew has two tasks; only the first
            # (budget_allocation_task) carries the allocation output. The crew's
            # top-level ``raw`` reflects the LAST task (channel coordination)
            # which has a different schema and would silently produce zero
            # allocations if used directly.
            allocations = self._extract_allocations(result)

            # Store allocations
            for channel, alloc_data in allocations.items():
                if alloc_data.get("budget", 0) > 0:
                    self.state.budget_allocations[channel] = ChannelAllocation(
                        channel=channel,
                        budget=alloc_data["budget"],
                        percentage=alloc_data.get("percentage", 0),
                        rationale=alloc_data.get("rationale", ""),
                    )

            self.state.execution_status = ExecutionStatus.BUDGET_ALLOCATED
            self.state.updated_at = datetime.now(UTC)

            # Emit budget.allocated event
            emit_event_sync(
                EventType.BUDGET_ALLOCATED,
                flow_type="deal_booking",
                payload={
                    "channels": list(self.state.budget_allocations.keys()),
                    "total_budget": self.state.campaign_brief.get("budget", 0),
                },
            )

            return {
                "status": "success",
                "allocations": {
                    k: v.model_dump() for k, v in self.state.budget_allocations.items()
                },
            }

        except Exception as e:  # noqa: BLE001 - flow step must capture any failure from CrewAI
            self.state.errors.append(f"Budget allocation failed: {e}")
            self.state.execution_status = ExecutionStatus.FAILED
            return {"status": "failed", "error": str(e)}

    def _extract_allocations(self, result: Any) -> dict[str, Any]:
        """Pull the budget allocation from a portfolio_crew kickoff result.

        Prefers the typed ``output_pydantic`` on the first task. Falls back
        to ``json_dict`` on the first task. Final fallback is a default split.

        Note: the crew has two tasks (budget allocation, channel coordination).
        The crew's top-level ``raw``/``str()`` carries the LAST task's output,
        which has the wrong schema. We must read ``tasks_output[0]`` directly.
        """
        first_task = None
        if getattr(result, "tasks_output", None):
            first_task = result.tasks_output[0]

        if first_task is not None:
            # Typed pydantic output is the authoritative source.
            pyd = getattr(first_task, "pydantic", None)
            if pyd is not None and hasattr(pyd, "model_dump"):
                dumped = pyd.model_dump()
                if any(c.get("budget", 0) > 0 for c in dumped.values()):
                    return dumped

            # If output_pydantic didn't capture for some reason, try json_dict.
            json_dict = getattr(first_task, "json_dict", None)
            if isinstance(json_dict, dict) and any(
                c.get("budget", 0) > 0 for c in json_dict.values() if isinstance(c, dict)
            ):
                return json_dict

            # Last resort: extract JSON block from the first task's raw text.
            raw = getattr(first_task, "raw", "") or ""
            parsed = self._extract_json_block(str(raw))
            if parsed is not None:
                return parsed

        self.state.errors.append(
            "Budget allocation: could not extract typed output from portfolio crew; "
            "falling back to default split."
        )
        return self._default_allocations()

    @staticmethod
    def _extract_json_block(text: str) -> dict[str, Any] | None:
        """Find and parse the first ``{...}`` block in text. Returns None on failure."""
        start_idx = text.find("{")
        end_idx = text.rfind("}") + 1
        if start_idx < 0 or end_idx <= start_idx:
            return None
        try:
            parsed = json.loads(text[start_idx:end_idx])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def _default_allocations(self) -> dict[str, Any]:
        """Default channel split used when the portfolio crew output is unusable."""
        total_budget = self.state.campaign_brief.get("budget", 0)
        return {
            "branding": {
                "budget": total_budget * 0.4,
                "percentage": 40,
                "rationale": "Default allocation (portfolio crew output unparseable)",
            },
            "performance": {
                "budget": total_budget * 0.4,
                "percentage": 40,
                "rationale": "Default allocation (portfolio crew output unparseable)",
            },
            "ctv": {
                "budget": total_budget * 0.2,
                "percentage": 20,
                "rationale": "Default allocation (portfolio crew output unparseable)",
            },
            "mobile_app": {"budget": 0, "percentage": 0, "rationale": "Not allocated"},
        }

    @listen(allocate_budget)
    def research_branding(self, allocation_result: dict[str, Any]) -> dict[str, Any]:
        """Branding specialist researches display/video inventory."""
        if allocation_result.get("status") != "success":
            return {"channel": "branding", "status": "skipped"}

        branding_alloc = self.state.budget_allocations.get("branding")
        if not branding_alloc or branding_alloc.budget <= 0:
            return {"channel": "branding", "status": "no_budget"}

        try:
            self.state.execution_status = ExecutionStatus.RESEARCHING

            channel_brief = self._create_channel_brief("branding", branding_alloc)
            crew = create_branding_crew(
                self._client,
                channel_brief,
                audience_plan=self.state.audience_plan,
            )
            result = crew.kickoff()

            recommendations = self._parse_recommendations(str(result), "branding")
            self.state.channel_recommendations["branding"] = recommendations
            self.state.updated_at = datetime.now(UTC)

            return {"channel": "branding", "status": "success", "count": len(recommendations)}

        except Exception as e:  # noqa: BLE001 - flow step must capture any failure from CrewAI
            self.state.errors.append(f"Branding research failed: {e}")
            return {"channel": "branding", "status": "failed", "error": str(e)}

    @listen(allocate_budget)
    def research_ctv(self, allocation_result: dict[str, Any]) -> dict[str, Any]:
        """CTV specialist researches streaming inventory."""
        if allocation_result.get("status") != "success":
            return {"channel": "ctv", "status": "skipped"}

        ctv_alloc = self.state.budget_allocations.get("ctv")
        if not ctv_alloc or ctv_alloc.budget <= 0:
            return {"channel": "ctv", "status": "no_budget"}

        try:
            channel_brief = self._create_channel_brief("ctv", ctv_alloc)
            crew = create_ctv_crew(
                self._client,
                channel_brief,
                audience_plan=self.state.audience_plan,
            )
            result = crew.kickoff()

            recommendations = self._parse_recommendations(str(result), "ctv")
            self.state.channel_recommendations["ctv"] = recommendations
            self.state.updated_at = datetime.now(UTC)

            return {"channel": "ctv", "status": "success", "count": len(recommendations)}

        except Exception as e:  # noqa: BLE001 - flow step must capture any failure from CrewAI
            self.state.errors.append(f"CTV research failed: {e}")
            return {"channel": "ctv", "status": "failed", "error": str(e)}

    @listen(allocate_budget)
    def research_mobile(self, allocation_result: dict[str, Any]) -> dict[str, Any]:
        """Mobile specialist researches app install inventory."""
        if allocation_result.get("status") != "success":
            return {"channel": "mobile_app", "status": "skipped"}

        mobile_alloc = self.state.budget_allocations.get("mobile_app")
        if not mobile_alloc or mobile_alloc.budget <= 0:
            return {"channel": "mobile_app", "status": "no_budget"}

        try:
            channel_brief = self._create_channel_brief("mobile_app", mobile_alloc)
            crew = create_mobile_crew(
                self._client,
                channel_brief,
                audience_plan=self.state.audience_plan,
            )
            result = crew.kickoff()

            recommendations = self._parse_recommendations(str(result), "mobile_app")
            self.state.channel_recommendations["mobile_app"] = recommendations
            self.state.updated_at = datetime.now(UTC)

            return {"channel": "mobile_app", "status": "success", "count": len(recommendations)}

        except Exception as e:  # noqa: BLE001 - flow step must capture any failure from CrewAI
            self.state.errors.append(f"Mobile research failed: {e}")
            return {"channel": "mobile_app", "status": "failed", "error": str(e)}

    @listen(allocate_budget)
    def research_performance(self, allocation_result: dict[str, Any]) -> dict[str, Any]:
        """Performance specialist researches remarketing inventory."""
        if allocation_result.get("status") != "success":
            return {"channel": "performance", "status": "skipped"}

        perf_alloc = self.state.budget_allocations.get("performance")
        if not perf_alloc or perf_alloc.budget <= 0:
            return {"channel": "performance", "status": "no_budget"}

        try:
            channel_brief = self._create_channel_brief("performance", perf_alloc)
            crew = create_performance_crew(
                self._client,
                channel_brief,
                audience_plan=self.state.audience_plan,
            )
            result = crew.kickoff()

            recommendations = self._parse_recommendations(str(result), "performance")
            self.state.channel_recommendations["performance"] = recommendations
            self.state.updated_at = datetime.now(UTC)

            return {"channel": "performance", "status": "success", "count": len(recommendations)}

        except Exception as e:  # noqa: BLE001 - flow step must capture any failure from CrewAI
            self.state.errors.append(f"Performance research failed: {e}")
            return {"channel": "performance", "status": "failed", "error": str(e)}

    @listen(allocate_budget)
    def research_social(self, allocation_result: dict[str, Any]) -> dict[str, Any]:
        """Social specialist researches Meta Ads inventory (port of main PR #87).

        Unlike the other channels this crew does not search OpenDirect
        catalogs — it queries the Meta Graph API for placement reach
        estimates (``MetaInventoryTool``); recommendations use
        ``meta:<placement>`` product ids and book via the Meta path in
        ``_execute_bookings``.
        """
        if allocation_result.get("status") != "success":
            return {"channel": "social", "status": "skipped"}

        social_alloc = self.state.budget_allocations.get("social")
        if not social_alloc or social_alloc.budget <= 0:
            return {"channel": "social", "status": "no_budget"}

        try:
            channel_brief = self._create_channel_brief("social", social_alloc)
            crew = create_social_crew(
                self._client,
                channel_brief,
                audience_plan=self.state.audience_plan,
            )
            result = crew.kickoff()

            recommendations = self._parse_recommendations(str(result), "social")
            self.state.channel_recommendations["social"] = recommendations
            self.state.updated_at = datetime.now(UTC)

            return {"channel": "social", "status": "success", "count": len(recommendations)}

        except Exception as e:  # noqa: BLE001 - flow step must capture any failure from CrewAI
            self.state.errors.append(f"Social research failed: {e}")
            return {"channel": "social", "status": "failed", "error": str(e)}

    def _create_channel_brief(self, channel: str, allocation: ChannelAllocation) -> dict[str, Any]:
        """Create a channel-specific brief from campaign brief and allocation.

        The dict is dumped with snake_case keys (``by_alias=False``) because
        its sole consumer, ``channel_crews._build_channel_crew``, reads the
        Python field names (``start_date``/``end_date``/``target_audience``)
        when rendering the research task the crew agents see. Dumping
        ``by_alias=True`` emitted camelCase keys (``startDate``/``endDate``)
        that the consumer's ``.get("start_date")`` missed, so the flight
        window rendered as "Flight: None to None" and the LLM crew reported
        the dates as missing and refused to finalize.
        """
        return ChannelBrief(
            channel=channel,
            budget=allocation.budget,
            start_date=self.state.campaign_brief.get("start_date", ""),
            end_date=self.state.campaign_brief.get("end_date", ""),
            target_audience=self.state.campaign_brief.get("target_audience", {}),
            objectives=self.state.campaign_brief.get("objectives", []),
            kpis=self.state.campaign_brief.get("kpis", {}),
        ).model_dump()

    def _brief_price_split(self) -> tuple[float | None, float | None]:
        """Return the brief's ``(ceiling, target)`` CPM split, if configured.

        The brief's kpis carry a DISTINCT price ceiling (``max_cpm_usd``,
        the most the buyer will ever pay) and opening target
        (``target_cpm_usd``, the price the buyer asks for first). Keeping
        them distinct is the entire premise of negotiation Stage 3.5: the
        RFQ opens at the target, and quotes landing above the ceiling but
        within the band are negotiated down toward it.

        Reads the CampaignBrief/real-driver shape (``kpis.max_cpm`` /
        ``kpis.target_cpm``, in the brief's ``currency``) first, then the
        USD-named ``kpis.max_cpm_usd`` / ``kpis.target_cpm_usd`` (only for
        a USD brief: they are dollar amounts), falling back to the legacy
        top-level ``max_cpm`` / ``target_cpm`` keys (same idiom as the
        ceiling lookup). A value that is absent or non-positive
        yields None, meaning "not configured".
        """
        brief = self.state.campaign_brief or {}
        kpis = brief.get("kpis")
        kpis = kpis if isinstance(kpis, dict) else {}
        usd = self._campaign_currency() == DEFAULT_CURRENCY

        def _first_positive(*candidates: Any) -> float | None:
            for raw in candidates:
                if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
                    return float(raw)
            return None

        ceiling = _first_positive(
            kpis.get("max_cpm"), kpis.get("max_cpm_usd") if usd else None, brief.get("max_cpm")
        )
        target = _first_positive(
            kpis.get("target_cpm"),
            kpis.get("target_cpm_usd") if usd else None,
            brief.get("target_cpm"),
        )
        return ceiling, target

    def _campaign_currency(self) -> str:
        """ISO 4217 currency the brief's budget and prices are in (USD when unset)."""
        brief = self.state.campaign_brief or {}
        return normalize_currency_code(brief.get("currency") or DEFAULT_CURRENCY)

    def _recommendation_bounds(self, channel: str) -> RecommendationBounds:
        """Build the deterministic clamp bounds for a channel's LLM output.

        The CPM ceiling comes from the brief's ``kpis.max_cpm_usd`` — the
        CampaignBrief/real-driver shape, where constraints ride in the kpis
        dict — falling back to the legacy top-level ``max_cpm`` key
        (reading only the top-level key left the clamp inert on the
        real path). The per-line cost ceiling is the channel's allocated
        budget, falling back to the campaign's total budget (``budget`` is a
        required top-level field, validated at flow entry, so it has no kpis
        analog). A limit that is absent or non-positive disables the
        corresponding clamp (None), preserving behavior for briefs without
        configured limits (EP-4.3).
        """
        brief = self.state.campaign_brief or {}
        max_cpm, _ = self._brief_price_split()

        allocation = self.state.budget_allocations.get(channel)
        max_cost: float | None = None
        if allocation is not None and allocation.budget > 0:
            max_cost = float(allocation.budget)
        else:
            raw_budget = brief.get("budget")
            if isinstance(raw_budget, (int, float)) and raw_budget > 0:
                max_cost = float(raw_budget)

        return RecommendationBounds(max_cpm=max_cpm, max_cost=max_cost)

    def _parse_recommendations(self, result_str: str, channel: str) -> list[ProductRecommendation]:
        """Parse recommendations from crew result.

        Every item crosses the deterministic validation+clamp boundary
        (``validate_and_clamp_recommendation``) before it becomes a typed
        ``ProductRecommendation``: malformed items are rejected and numeric
        fields are clamped to campaign bounds, so an out-of-bounds LLM value
        can never reach the booking primitive (EP-4.3).
        """
        bounds = self._recommendation_bounds(channel)
        recommendations: list[ProductRecommendation] = []

        for item in self._extract_recommendation_items(result_str):
            rec = validate_and_clamp_recommendation(item, channel, bounds)
            if rec is not None:
                recommendations.append(rec)

        return recommendations

    @staticmethod
    def _items_from_parsed(parsed: Any) -> list[Any] | None:
        """Interpret one parsed JSON candidate as a recommendation-item list.

        A bare list IS the items; an object carries them under its
        ``recommendations`` key (the hierarchical crews' final-answer shape).
        Anything else is not a candidate.
        """
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            recommendations = parsed.get("recommendations")
            if isinstance(recommendations, list):
                return recommendations
        return None

    @classmethod
    def _extract_recommendation_items(cls, result_str: str) -> list[Any]:
        """Extract the raw recommendation items from crew output text.

        Deterministic (no LLM) extraction, in order of preference:

        1. Each fenced ``````json`` block, parsed as JSON. A block that
           parses to a list, or to an object with a ``recommendations``
           list, is a candidate; the LAST successful candidate wins (the
           final answer supersedes drafts).
        2. Legacy fallback: the first-``[`` to last-``]`` slice of the whole
           text, parsed as a JSON array. This is easily poisoned by
           bracketed prose (e.g. a Python-repr objectives echo before the
           JSON, or ``[1]``-style references after it), which is why the
           fenced pass runs first.
        3. A bare top-level object: the first-``{`` to last-``}`` slice,
           accepted when it parses to an object with a ``recommendations``
           list.

        Returns an empty list when nothing parses -- non-JSON free text
        yields no recommendations. Item-level validation/clamping stays in
        ``validate_and_clamp_recommendation``.
        """
        # 1. Fenced blocks -- last successfully-parsing candidate wins.
        fenced_items: list[Any] | None = None
        for match in _FENCED_BLOCK_RE.finditer(result_str):
            try:
                parsed = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            items = cls._items_from_parsed(parsed)
            if items is not None:
                fenced_items = items
        if fenced_items is not None:
            return fenced_items

        # 2. Legacy bracket slice across the whole text.
        start_idx = result_str.find("[")
        end_idx = result_str.rfind("]") + 1
        if start_idx >= 0 and end_idx > start_idx:
            try:
                parsed = json.loads(result_str[start_idx:end_idx])
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                return parsed

        # 3. Bare top-level object carrying a "recommendations" list.
        obj_start = result_str.find("{")
        obj_end = result_str.rfind("}") + 1
        if obj_start >= 0 and obj_end > obj_start:
            try:
                parsed = json.loads(result_str[obj_start:obj_end])
            except json.JSONDecodeError:
                return []
            if isinstance(parsed, dict):
                recommendations = parsed.get("recommendations")
                if isinstance(recommendations, list):
                    return recommendations

        return []

    @listen(
        and_(
            research_branding, research_ctv, research_mobile, research_performance, research_social
        )
    )
    def consolidate_recommendations(self, channel_result: dict[str, Any]) -> dict[str, Any]:
        """Consolidate all channel recommendations for approval.

        Trigger note: this MUST be ``and_``, not ``or_``.
        Every research method always returns (success / no_budget / skipped /
        failed all return dicts), so ``and_`` fires exactly once, after ALL
        five have completed. With ``or_``, CrewAI >=1.14 (a) treats the four
        research methods as a "racing group" -- the first to complete WINS
        and the still-running ones are CANCELLED -- and (b) fires a
        multi-source OR listener only ONCE per run. A fast no-budget channel
        therefore triggered consolidation while the funded channel's crew
        was still researching; the "waiting" branch returned, the listener
        never fired again, and ``pending_approvals`` stayed empty -- so
        approval silently approved nothing and jobs "completed" unbooked.
        """
        # Check if all active channels have reported
        active_channels = [
            ch for ch, alloc in self.state.budget_allocations.items() if alloc.budget > 0
        ]
        completed_channels = list(self.state.channel_recommendations.keys())

        # Defensive: with the and_ trigger all research methods have
        # completed, so an active channel can only be missing here if its
        # research failed (the failure is already recorded on state.errors).
        pending = set(active_channels) - set(completed_channels)
        if pending:
            return {"status": "waiting", "pending": list(pending)}

        # All channels complete - consolidate
        self.state.pending_approvals = []

        for channel, recs in self.state.channel_recommendations.items():
            for rec in recs:
                rec.status = "pending_approval"
                self.state.pending_approvals.append(rec)

        self.state.execution_status = ExecutionStatus.AWAITING_APPROVAL
        self.state.updated_at = datetime.now(UTC)

        # Persist awaiting-approval status for each recommendation's deal
        if self._store is not None:
            for rec in self.state.pending_approvals:
                try:
                    # The seller isn't known until booking (the orchestrator
                    # picks it), so seller_url stays empty here and is
                    # filled from the seller that confirms the deal.
                    # ``publisher`` is the LLM's free-text label, not a URL.
                    brief = self.state.campaign_brief or {}
                    deal_id = self._store.save_deal(
                        seller_url="",
                        product_id=rec.product_id,
                        product_name=rec.product_name,
                        deal_type="PD",
                        status="awaiting_approval",
                        impressions=rec.impressions or None,
                        flight_start=brief.get("start_date") or None,
                        flight_end=brief.get("end_date") or None,
                        currency=self._campaign_currency(),
                    )
                    # Stash the store deal_id on the recommendation for
                    # later use when booking
                    rec._store_deal_id = deal_id  # type: ignore[attr-defined]
                except (sqlite3.Error, OSError, ValueError, AttributeError):
                    logger.exception(
                        "Failed to persist deal for recommendation %s",
                        rec.product_id,
                    )

        return {
            "status": "ready_for_approval",
            "total_recommendations": len(self.state.pending_approvals),
            "by_channel": {
                ch: len(recs) for ch, recs in self.state.channel_recommendations.items()
            },
        }

    def approve_recommendations(self, approved_ids: list[str]) -> dict[str, Any]:
        """Approve specific recommendations for booking.

        This method is called externally (from CLI/API) after human review.

        Args:
            approved_ids: List of product IDs to approve for booking

        Returns:
            Status of the approval and next steps
        """
        approved_set = set(approved_ids)
        already_booked = self._booked_product_ids()

        for rec in self.state.pending_approvals:
            if rec.product_id in approved_set or rec.product_id in already_booked:
                # A line booked by an earlier approval stays approved, so a
                # retry naming only the remaining lines doesn't mislabel it.
                rec.status = "approved"
            else:
                rec.status = "rejected"

        self.state.execution_status = ExecutionStatus.EXECUTING_BOOKINGS
        self.state.updated_at = datetime.now(UTC)

        return self._execute_bookings()

    def _record_seller_deal(
        self,
        rec: ProductRecommendation,
        deal: Any,
        seller_id: str | None,
        store_deal_id: str | None,
        *,
        seller_url: str | None = None,
    ) -> BookedLine:
        """Record a seller-issued deal as a booked line, persist it, emit the event.

        The deal row gets the seller-confirmed terms and the ``booked``
        status in one write. ``seller_id`` is the buyer's key for the
        seller (the registry's ``AgentCard.agent_id``, or its URL with the
        static registry), not the seller's own organisation ID.
        """
        # Confirmed terms from the seller's 201 DealResponse take
        # precedence over the researched estimates.
        impressions = deal.terms.impressions or rec.impressions
        final_cpm = deal.pricing.final_cpm
        cost = (
            round(impressions * final_cpm / 1000.0, 2)
            if final_cpm is not None and impressions
            else rec.cost
        )
        rationale = self._pricing_rationale(deal.pricing.base_cpm, final_cpm)
        booked = BookedLine(
            deal_id=deal.deal_id,
            quote_id=deal.quote_id,
            product_id=rec.product_id,
            product_name=rec.product_name,
            channel=rec.channel,
            impressions=impressions,
            cpm=final_cpm,
            cost=cost,
            booking_status=deal.status or "booked",
            booked_at=datetime.now(UTC),
            seller_id=seller_id,
            rationale=rationale,
            currency=deal.pricing.currency,
        )
        self.state.booked_lines.append(booked)

        # Persist the booking record, then the confirmed terms and the
        # booked status together.
        if store_deal_id:
            self._persist_booking(store_deal_id, booked)
            self._persist_deal_status(
                store_deal_id,
                "booked",
                terms={
                    "seller_url": seller_url,
                    "seller_deal_id": deal.deal_id,
                    "seller_id": seller_id,
                    "deal_type": deal.deal_type,
                    "price": final_cpm,
                    "original_price": deal.pricing.base_cpm,
                    "currency": deal.pricing.currency,
                    "impressions": impressions,
                    "flight_start": deal.terms.flight_start,
                    "flight_end": deal.terms.flight_end,
                },
            )

        # Emit deal.booked event keyed by the seller-issued deal id
        emit_event_sync(
            EventType.DEAL_BOOKED,
            flow_type="deal_booking",
            deal_id=deal.deal_id,
            payload={
                "deal_id": deal.deal_id,
                "quote_id": deal.quote_id,
                "product_id": rec.product_id,
                "channel": rec.channel,
                "impressions": impressions,
                "cost": cost,
                "final_cpm": final_cpm,
                "currency": deal.pricing.currency,
                "rationale": rationale,
            },
        )
        return booked

    def _fail_unconfirmed(
        self,
        rec: ProductRecommendation,
        entry: dict[str, Any],
        failed_bookings: list[dict[str, Any]],
        store_deal_id: str | None,
        reason: str | None = None,
    ) -> None:
        """Report a line whose booking is unconfirmed (it stays retryable)."""
        reason = reason or (
            f"booking outcome unknown for quote {entry.get('quote_id')} "
            f"({entry.get('error', 'no answer')}); the seller may have booked it. "
            "A retried approval confirms it with the same idempotency key."
        )
        msg = f"Booking unconfirmed for {rec.product_id}: {reason}"
        logger.warning(msg)
        self.state.errors.append(msg)
        failed_bookings.append(
            {
                "product_id": rec.product_id,
                "error": reason,
                "error_code": "booking_outcome_unknown",
                "quote_id": entry.get("quote_id"),
            }
        )
        if store_deal_id:
            # Not "failed": the seller may have booked it, and failed is
            # terminal, so the retry that confirms the deal couldn't record
            # it as booked. "booking" (outcome unknown) moves on to booked
            # or failed once the retry knows.
            self._persist_deal_status(store_deal_id, "booking")

    def _confirm_unconfirmed(
        self,
        recs: list[ProductRecommendation],
        failed_bookings: list[dict[str, Any]],
    ) -> list[ProductRecommendation]:
        """Confirm unconfirmed bookings by replaying them; return lines to re-quote.

        - ``booked``: recorded as a booked line (the seller's original deal,
          or the booking made now). The entry is cleared.
        - ``held``: the seller is holding the booking for its operator. The
          entry moves to ``seller_pending_approvals``, to be re-submitted
          like any held booking (never re-quoted).
        - ``not_booked``: the seller says no deal exists under that key, so
          the entry is cleared and the line is returned for a normal quote.
        - ``unknown`` / ``error``: stays unconfirmed; reported as failed so
          the job remains retryable.
        - ``already_booked``: a deal exists that the buyer can't read (the
          seller's idempotency record expired). Stays unconfirmed, so a
          retry never re-quotes it; reported for reconciliation.
        """
        orchestrator = self._get_orchestrator()
        entries = [self.state.unconfirmed_bookings[rec.product_id] for rec in recs]

        async def _confirm_all() -> list[dict[str, Any]]:
            return [await orchestrator.confirm_unconfirmed_booking(e) for e in entries]

        outcomes = run_async(_confirm_all())
        requote: list[ProductRecommendation] = []
        for rec, entry, outcome in zip(recs, entries, outcomes, strict=True):
            store_deal_id = getattr(rec, "_store_deal_id", None)
            status = outcome.get("status")
            if status == "booked":
                del self.state.unconfirmed_bookings[rec.product_id]
                self._record_seller_deal(
                    rec,
                    outcome["deal"],
                    entry.get("registry_seller_id") or entry.get("seller_id"),
                    store_deal_id,
                    seller_url=entry.get("seller_url"),
                )
            elif status == "held":
                del self.state.unconfirmed_bookings[rec.product_id]
                self.state.seller_pending_approvals.append(
                    {
                        "product_id": rec.product_id,
                        "quote_id": entry.get("quote_id"),
                        "approval_id": outcome.get("approval_id", ""),
                        "seller_id": entry.get("seller_id"),
                        "registry_seller_id": entry.get("registry_seller_id"),
                        "seller_url": entry.get("seller_url"),
                        "reserved_spend": entry.get("reserved_spend", 0.0),
                        "message": outcome.get("message", ""),
                        "booking_request": outcome.get("booking_request")
                        or entry.get("booking_request"),
                    }
                )
            elif status == "not_booked":
                del self.state.unconfirmed_bookings[rec.product_id]
                requote.append(rec)
            elif status == "already_booked":
                self._fail_unconfirmed(
                    rec,
                    entry,
                    failed_bookings,
                    store_deal_id,
                    reason=(
                        f"seller reports quote {entry.get('quote_id')} already booked, but "
                        "the deal can't be read back; reconcile with the seller. It is "
                        "not re-quoted."
                    ),
                )
            else:
                entry["error"] = outcome.get("error", entry.get("error"))
                self._fail_unconfirmed(rec, entry, failed_bookings, store_deal_id)
        return requote

    def _booked_product_ids(self) -> set[str]:
        """Products already booked by an earlier approval of this flow."""
        return {line.product_id for line in self.state.booked_lines if line.product_id}

    def _held_product_ids(self) -> set[str]:
        """Products a seller is holding for its operator's approval.

        A retried approval leaves them alone: they are re-submitted
        (``resubmit_seller_approvals``), never re-quoted, which would raise
        a second approval request with the seller.
        """
        return {
            str(entry["product_id"])
            for entry in self.state.seller_pending_approvals
            if entry.get("product_id")
        }

    def approve_all(self) -> dict[str, Any]:
        """Approve all pending recommendations.

        Returns:
            Status of the approval and booking execution
        """
        all_ids = [rec.product_id for rec in self.state.pending_approvals]
        return self.approve_recommendations(all_ids)

    def _typed_audience_plan(self) -> AudiencePlan | None:
        """Return the state's audience plan as a typed AudiencePlan, if valid.

        A parent pipeline may pre-seed ``state.audience_plan`` with a typed
        plan (as a dict). When it validates, the plan is threaded onto
        DealParams / InventoryRequirements so it survives the buyer ->
        seller boundary. The flow's own UCP coverage-estimation dict does
        not follow the AudiencePlan schema and coerces to None.
        """
        raw = self.state.audience_plan
        if not raw:
            return None
        if isinstance(raw, AudiencePlan):
            return raw
        if isinstance(raw, dict):
            # CrewAI >=1.14 wraps state dicts in a LockedDictProxy that
            # pydantic cannot introspect; copy into a plain dict first.
            raw = dict(raw)
        try:
            return AudiencePlan.model_validate(raw)
        except ValidationError:
            return None

    def _execute_bookings(self) -> dict[str, Any]:
        """Execute bookings for approved recommendations via the orchestrator.

        Canonical handoff: each approved recommendation is
        translated into DealParams / InventoryRequirements and executed by
        MultiSellerOrchestrator (discover -> quote -> rank ->
        select_and_book). Booking records key on the SELLER-issued deal_id
        + quote_id + confirmed terms; the buyer never mints deal ids or
        placeholder order ids on this path.

        Social/meta-channel recommendations bypass the seller orchestrator
        and book against the Meta Graph API (``_book_via_meta_api``, port
        of main PR #87): campaign + ad set are created PAUSED and the
        META-issued campaign id keys the booking record.
        """
        approved_all = [rec for rec in self.state.pending_approvals if rec.status == "approved"]

        # Deduplicate: if the same product_id was recommended by multiple
        # channel crews, keep the one with the highest impressions so the
        # same inventory is never booked twice (main PR #87).
        deduped: dict[str, ProductRecommendation] = {}
        for rec in approved_all:
            existing = deduped.get(rec.product_id)
            if existing is None or rec.impressions > existing.impressions:
                deduped[rec.product_id] = rec
        # Idempotent retry: a line booked by an earlier approval of this
        # flow is never sent to a seller again.
        already_booked = self._booked_product_ids()
        held = self._held_product_ids()
        approved = [
            rec
            for rec in deduped.values()
            if rec.product_id not in already_booked and rec.product_id not in held
        ]

        if not approved:
            self.state.execution_status = ExecutionStatus.COMPLETED
            if deduped:
                return {
                    "status": "pending_seller_approval" if held else "success",
                    "booked": len(self.state.booked_lines),
                    "booked_now": 0,
                    "failed": [],
                    "pending_seller_approval": list(self.state.seller_pending_approvals),
                    "message": (
                        "All approved recommendations are already booked or held for "
                        "seller approval"
                        if held
                        else "All approved recommendations are already booked"
                    ),
                }
            return {"status": "success", "booked": 0, "message": "No recommendations approved"}

        booked_before = len(self.state.booked_lines)

        # Deterministic spend-ceiling guard (EP-0.1): the
        # approved recommendations come from LLM-parsed crew output, so
        # their total cost must be checked against the campaign budget
        # BEFORE any money is committed to a seller. A missing budget fails
        # open (allow + warning log) — an explicit choice to preserve demo
        # behavior for briefs without a budget; a supplied budget is always
        # enforced.
        budget = self.state.campaign_brief.get("budget")
        total_cost = sum(rec.cost for rec in approved)
        if budget is not None and (already_booked or held):
            # On a retry, lines already booked, and lines a seller is
            # holding (they book if the seller approves), use part of it.
            held_cost = sum(rec.cost for rec in deduped.values() if rec.product_id in held)
            budget = budget - sum(line.cost for line in self.state.booked_lines) - held_cost
        try:
            enforce_spend_ceiling(total_cost=total_cost, budget=budget)
        except SpendCeilingExceeded as e:
            logger.warning("Booking rejected by spend ceiling: %s", e)
            self.state.errors.append(f"Booking rejected: {e}")
            self.state.execution_status = ExecutionStatus.FAILED
            self.state.updated_at = datetime.now(UTC)
            return {
                "status": "rejected",
                "booked": 0,
                "error": str(e),
                "total_cost": total_cost,
                "budget": budget,
            }

        # Partition by counterparty: social/meta recommendations book via
        # the Meta Graph API; everything else goes through the seller
        # orchestrator (quotes -> deals).
        meta_recs = [rec for rec in approved if rec.channel in ("social", "meta")]
        seller_recs = [rec for rec in approved if rec.channel not in ("social", "meta")]

        failed_bookings: list[dict[str, Any]] = []

        for rec in meta_recs:
            store_deal_id = getattr(rec, "_store_deal_id", None)
            try:
                campaign_id, ad_set_id, _kind = self._book_via_meta_api(rec)
            except Exception as e:  # noqa: BLE001 - per-recommendation isolation
                msg = f"Booking failed for {rec.product_id}: {e}"
                logger.warning(msg)
                self.state.errors.append(msg)
                failed_bookings.append({"product_id": rec.product_id, "error": str(e)})
                if store_deal_id:
                    self._persist_deal_status(store_deal_id, "failed")
                continue

            # The campaign id is META-issued (the buyer still never mints
            # booking identifiers); campaign + ad set are created PAUSED.
            booked = BookedLine(
                deal_id=campaign_id,
                quote_id=None,
                product_id=rec.product_id,
                product_name=rec.product_name,
                channel=rec.channel,
                impressions=rec.impressions,
                cpm=rec.cpm if rec.cpm > 0 else None,
                cost=rec.cost,
                booking_status="paused",
                booked_at=datetime.now(UTC),
                seller_id="meta",
                line_id=ad_set_id,
                order_id=campaign_id,
            )
            self.state.booked_lines.append(booked)

            if store_deal_id:
                self._persist_booking(store_deal_id, booked)
                self._persist_deal_status(
                    store_deal_id,
                    "booked",
                    terms={
                        "seller_url": "meta",
                        "seller_deal_id": campaign_id,
                        "seller_id": "meta",
                        "price": booked.cpm,
                        "impressions": rec.impressions,
                    },
                )

            emit_event_sync(
                EventType.DEAL_BOOKED,
                flow_type="deal_booking",
                deal_id=campaign_id,
                payload={
                    "deal_id": campaign_id,
                    "quote_id": None,
                    "product_id": rec.product_id,
                    "channel": rec.channel,
                    "impressions": rec.impressions,
                    "cost": rec.cost,
                    "final_cpm": rec.cpm if rec.cpm > 0 else None,
                },
            )

        # A line whose earlier booking never got an answer is confirmed by
        # replaying that booking (same request, same idempotency key), never
        # re-quoted: a new quote and key could book a second deal.
        unconfirmed_ids = set(self.state.unconfirmed_bookings)
        to_confirm = [rec for rec in seller_recs if rec.product_id in unconfirmed_ids]
        if to_confirm:
            requote = self._confirm_unconfirmed(to_confirm, failed_bookings)
            seller_recs = [
                rec for rec in seller_recs if rec.product_id not in unconfirmed_ids
            ] + requote

        # Real handoff to the multi-seller execution engine. `run_async`
        # bridges this synchronous approval entry point (CLI/API/chat) to
        # the async orchestrator.
        booking_results = run_async(self._book_approved(seller_recs)) if seller_recs else []

        for rec, result, error in booking_results:
            store_deal_id = getattr(rec, "_store_deal_id", None)

            if error is not None or result is None:
                msg = f"Booking failed for {rec.product_id}: {error}"
                logger.warning(msg)
                self.state.errors.append(msg)
                failed_bookings.append({"product_id": rec.product_id, "error": str(error)})
                if store_deal_id:
                    self._persist_deal_status(store_deal_id, "failed")
                continue

            booked_deals = result.selection.booked_deals
            held_now = getattr(result.selection, "pending_approvals", None) or []
            # The buyer's key for each seller (the registry's agent_id), as a
            # booked line records it; the entry's seller_id is the quote's.
            registry_ids = {
                qr.quote.quote_id: qr.seller_id
                for qr in result.quote_results
                if qr.quote is not None
            }
            for entry in held_now:
                self.state.seller_pending_approvals.append(
                    {
                        "product_id": rec.product_id,
                        **entry,
                        "registry_seller_id": registry_ids.get(entry.get("quote_id") or ""),
                    }
                )
            unconfirmed = getattr(result.selection, "unconfirmed_bookings", None) or []
            if not booked_deals and unconfirmed:
                # No answer came back: the seller may have booked. Keep the
                # request + key so a retry confirms it, never re-quotes.
                entry = {
                    "product_id": rec.product_id,
                    **unconfirmed[0],
                    "registry_seller_id": registry_ids.get(unconfirmed[0].get("quote_id") or ""),
                }
                self.state.unconfirmed_bookings[rec.product_id] = entry
                self._fail_unconfirmed(rec, entry, failed_bookings, store_deal_id)
                continue
            if not booked_deals and held_now:
                # The seller holds the booking for its operator (HTTP 202).
                # Not a failure: it is re-submitted once the seller decides.
                logger.info(
                    "Booking for %s is pending seller approval (%d held)",
                    rec.product_id,
                    len(held_now),
                )
                continue
            if not booked_deals:
                # Orchestrator ran but no seller issued a deal (no sellers,
                # no viable quotes, or every booking attempt failed).
                # Say why: booking failures first, else each seller's quote
                # error (e.g. deal_type_not_supported), else no quotes.
                details = (
                    result.selection.failed_bookings
                    or [
                        {"seller_id": qr.seller_id, "error": qr.error}
                        for qr in result.quote_results
                        if qr.quote is None and qr.error
                    ]
                    or [{"error": "no viable quotes from any seller"}]
                )
                msg = f"No deal booked for {rec.product_id}: {details}"
                logger.warning(msg)
                self.state.errors.append(msg)
                failed_bookings.append({"product_id": rec.product_id, "details": details})
                if store_deal_id:
                    self._persist_deal_status(store_deal_id, "failed")
                continue

            quote_seller_ids = {
                qr.quote.quote_id: qr.seller_id
                for qr in result.quote_results
                if qr.quote is not None
            }
            quote_seller_urls = {
                qr.quote.quote_id: qr.seller_url
                for qr in result.quote_results
                if qr.quote is not None
            }
            for deal in booked_deals:
                self._record_seller_deal(
                    rec,
                    deal,
                    quote_seller_ids.get(deal.quote_id or ""),
                    store_deal_id,
                    seller_url=quote_seller_urls.get(deal.quote_id or ""),
                )

        booked_now = len(self.state.booked_lines) - booked_before
        if booked_now > 0:
            self.state.execution_status = ExecutionStatus.COMPLETED
            status = "success"
        elif self.state.seller_pending_approvals:
            # Nothing booked yet, but at least one seller is holding a
            # booking for approval: the flow's work is done; the outcome
            # is pending on the seller side.
            self.state.execution_status = ExecutionStatus.COMPLETED
            status = "pending_seller_approval"
        else:
            # Every approved recommendation in this run failed to book.
            self.state.execution_status = ExecutionStatus.FAILED
            status = "failed"
        self.state.updated_at = datetime.now(UTC)

        return {
            "status": status,
            "booked": len(self.state.booked_lines),
            "booked_now": booked_now,
            "failed": failed_bookings,
            "pending_seller_approval": list(self.state.seller_pending_approvals),
            "total_impressions": sum(b.impressions for b in self.state.booked_lines),
            "total_cost": sum(b.cost for b in self.state.booked_lines),
        }

    async def _book_approved(
        self,
        approved: list[ProductRecommendation],
    ) -> list[tuple[ProductRecommendation, OrchestrationResult | None, str | None]]:
        """Book each approved recommendation through the orchestrator.

        The approved terms are binding on execution: the recommendation's
        cost is the budget ceiling for that line, so the orchestrator
        cannot commit money beyond what the human approved.
        Per-recommendation isolation: one failure records an error tuple
        and the rest continue.

        Price split: the brief's ``max_cpm_usd`` is the
        NEGOTIATION CEILING (``InventoryRequirements.max_cpm``) and its
        ``target_cpm_usd`` is the RFQ OPENING TARGET
        (``DealParams.target_cpm``). Collapsing both onto ``rec.cpm``
        (the crew's recommended price) made Stage 3.5 structurally
        unreachable: the seller grants any target >= floor inside the
        quote, so a quote could never land above a ceiling equal to the
        granted target. ``rec.cpm`` remains only the FALLBACK for a brief
        that configures no explicit split — preserving the historical
        behavior (ceiling = target = rec.cpm) for such briefs.

        Returns:
            List of (recommendation, orchestration_result, error) tuples.
            Exactly one of result/error is non-None per entry.
        """
        orchestrator = self._get_orchestrator()
        audience_plan = self._typed_audience_plan()
        brief = self.state.campaign_brief
        brief_ceiling, brief_target = self._brief_price_split()
        # A deal-type preference on the brief (e.g. PG for display) replaces
        # the per-channel defaults. The orchestrator quotes each seller the
        # first preferred type its product is actually sold as, and skips
        # a seller whose product sells none of them.
        brief_deal_types, _ = _brief_deal_type_preference(brief or {})
        currency = self._campaign_currency()

        results: list[tuple[ProductRecommendation, OrchestrationResult | None, str | None]] = []
        for rec in approved:
            media_type = _CHANNEL_MEDIA_TYPE_MAP.get(rec.channel, rec.channel)
            deal_types = brief_deal_types or _CHANNEL_DEAL_TYPES.get(rec.channel, ["PD"])

            # Fallback: a brief without an explicit target/ceiling keeps
            # the pre-split semantics (both ride on the recommended CPM).
            rec_cpm = rec.cpm if rec.cpm > 0 else None
            max_cpm = brief_ceiling if brief_ceiling is not None else rec_cpm
            target_cpm = brief_target if brief_target is not None else rec_cpm

            inventory_requirements = InventoryRequirements(
                media_type=media_type,
                deal_types=deal_types,
                max_cpm=max_cpm,
                audience_plan=audience_plan,
            )
            deal_params = DealParams(
                product_id=rec.product_id,
                deal_type=deal_types[0],
                impressions=rec.impressions,
                flight_start=brief.get("start_date", ""),
                flight_end=brief.get("end_date", ""),
                target_cpm=target_cpm,
                # DealParams.media_type reaches QuoteRequest/DealRequest,
                # which validate against the shared pricing MediaType enum —
                # translate from discovery vocabulary.
                media_type=_PRICING_MEDIA_TYPE_MAP.get(media_type, "digital"),
                audience_plan=audience_plan,
                # Cross-seller product identity: the recommended
                # name + discovery-vocabulary channel let the orchestrator
                # resolve an EQUIVALENT product on sellers whose catalogs
                # don't contain rec.product_id.
                product_name=rec.product_name,
                channel=media_type,
                preferred_deal_types=brief_deal_types,
                currency=currency,
            )

            try:
                result = await orchestrator.orchestrate(
                    inventory_requirements=inventory_requirements,
                    deal_params=deal_params,
                    budget=rec.cost,
                    max_deals=1,
                )
                results.append((rec, result, None))
            except Exception as exc:  # noqa: BLE001 - per-recommendation isolation
                results.append((rec, None, str(exc)))
        return results

    def resubmit_seller_approvals(self) -> dict[str, Any]:
        """Re-submit every booking a seller is holding for approval.

        Each held booking is re-posted exactly as it was held (same quote,
        same audience plan) through
        ``MultiSellerOrchestrator.resubmit_pending_booking``:

        - ``booked``: recorded as a booked line, like any other deal.
        - ``pending``: kept; the seller's operator hasn't decided yet.
        - ``error``: kept for another try, since it may be transient (a
          re-submit that timed out may have been booked; the next one
          replays that deal under the same idempotency key).
        - ``already_booked``: kept and reported. The seller booked the
          quote but the deal couldn't be read back; it is never recorded
          as failed, since the seller has a live deal.
        - ``rejected`` / ``expired``: dropped from the held list and
          reported, with the store deal marked failed.

        Returns the same shape as ``approve_recommendations``, with a
        ``resubmitted`` list of per-booking outcomes.
        """
        held = list(self.state.seller_pending_approvals)
        if not held:
            return {
                "status": "success" if self.state.booked_lines else "failed",
                "booked": len(self.state.booked_lines),
                "failed": [],
                "pending_seller_approval": [],
                "resubmitted": [],
            }

        orchestrator = self._get_orchestrator()

        async def _resubmit_all() -> list[dict[str, Any]]:
            return [await orchestrator.resubmit_pending_booking(entry) for entry in held]

        outcomes = run_async(_resubmit_all())
        recs = {rec.product_id: rec for rec in self.state.pending_approvals}

        still_held: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        report: list[dict[str, Any]] = []
        for entry, outcome in zip(held, outcomes, strict=True):
            rec = recs.get(entry.get("product_id", ""))
            store_deal_id = getattr(rec, "_store_deal_id", None) if rec else None
            status = outcome.get("status")
            summary = {k: v for k, v in outcome.items() if k != "deal"}
            if status == "booked" and rec is not None:
                line = self._record_seller_deal(
                    rec,
                    outcome["deal"],
                    entry.get("registry_seller_id") or entry.get("seller_id"),
                    store_deal_id,
                    seller_url=entry.get("seller_url"),
                )
                summary["deal_id"] = line.deal_id
            elif status in ("pending", "error", "already_booked"):
                if outcome.get("approval_id"):
                    entry = {**entry, "approval_id": outcome["approval_id"]}
                if status == "already_booked":
                    self.state.errors.append(
                        f"Seller reports quote {entry.get('quote_id')} for "
                        f"{entry.get('product_id')} is already booked, but the deal "
                        "couldn't be read back; it stays held. Re-submit again or "
                        "reconcile with the seller."
                    )
                still_held.append(entry)
            else:
                msg = (
                    f"Seller {status} the held booking of quote {entry.get('quote_id')} "
                    f"for {entry.get('product_id')}: {outcome.get('error_code') or status}"
                )
                self.state.errors.append(msg)
                failed.append({"product_id": entry.get("product_id"), "details": [summary]})
                if store_deal_id:
                    self._persist_deal_status(store_deal_id, "failed")
            report.append(summary)

        self.state.seller_pending_approvals = still_held
        # Same precedence as the approval step: any booked line is success
        # (held ones are listed alongside), else held, else failed.
        if self.state.booked_lines:
            status = "success"
        elif still_held:
            status = "pending_seller_approval"
        else:
            status = "failed"
        return {
            "status": status,
            "booked": len(self.state.booked_lines),
            "failed": failed,
            "pending_seller_approval": list(still_held),
            "resubmitted": report,
            "total_impressions": sum(b.impressions for b in self.state.booked_lines),
            "total_cost": sum(b.cost for b in self.state.booked_lines),
        }

    def _book_via_meta_api(self, rec: ProductRecommendation) -> tuple[str, str, str]:
        """Book a social recommendation as a PAUSED Meta Ads campaign + ad set.

        Port of main PR #87 in v2 idiom. Steps against the Graph API:

            1. create campaign  -> campaign_id  (PAUSED)
            2. create ad set    -> ad_set_id    (PAUSED)

        Creative + ad creation are intentionally skipped: they require a
        real image asset; campaign + ad set created PAUSED are sufficient
        to record the booking, with creative added later via Meta Ads
        Manager or a follow-up call.

        Returns:
            (campaign_id, ad_set_id, "meta")

        Raises:
            ValueError: when Meta credentials are not configured or the
                Graph API returns a response without an id.
        """
        from ..config.settings import settings as _settings

        if not _settings.meta_access_token or not _settings.meta_ad_account_id:
            raise ValueError("Meta not configured: set META_ACCESS_TOKEN + META_AD_ACCOUNT_ID")
        if not _settings.meta_page_id:
            raise ValueError("META_PAGE_ID required — set in .env (Business Manager → Pages)")

        from ..clients.meta_ads_client import MetaAdsClient

        brief = self.state.campaign_brief
        target_audience = brief.get("target_audience", {})
        geo_locations = target_audience.get("geo_locations", ["US"])

        obj_map = {
            "brand_awareness": "OUTCOME_AWARENESS",
            "reach": "OUTCOME_AWARENESS",
            "traffic": "OUTCOME_TRAFFIC",
            "conversions": "OUTCOME_SALES",
            "video_views": "OUTCOME_ENGAGEMENT",
            "lead_generation": "OUTCOME_LEADS",
        }
        objectives = brief.get("objectives", ["brand_awareness"])
        meta_obj = obj_map.get(
            objectives[0] if objectives else "brand_awareness", "OUTCOME_AWARENESS"
        )

        optimization_goal = "LINK_CLICKS" if rec.channel == "performance" else "REACH"
        daily_budget_cents = max(int((rec.cost / _flight_days(brief)) * 100), 100)
        campaign_name = f"{brief.get('name', 'Campaign')} — {rec.product_name}"
        targeting_countries = geo_locations if isinstance(geo_locations, list) else ["US"]

        if _settings.meta_use_mcp:
            return run_async(
                self._book_via_meta_mcp(
                    campaign_name,
                    meta_obj,
                    daily_budget_cents,
                    rec.product_name,
                    optimization_goal,
                    targeting_countries,
                )
            )

        client = MetaAdsClient(
            access_token=_settings.meta_access_token,
            ad_account_id=_settings.meta_ad_account_id,
            page_id=_settings.meta_page_id,
            api_version=_settings.meta_api_version,
        )

        camp = client.create_campaign(
            name=campaign_name,
            objective=meta_obj,
        )
        campaign_id = camp.get("id") or camp.get("campaign_id", "")
        if not campaign_id:
            raise ValueError(f"Campaign creation failed — no id in response: {camp}")

        adset = client.create_adset(
            campaign_id=campaign_id,
            name=f"{rec.product_name} Ad Set",
            optimization_goal=optimization_goal,
            billing_event="IMPRESSIONS",
            daily_budget_cents=daily_budget_cents,
            targeting_countries=targeting_countries,
        )
        ad_set_id = adset.get("id") or adset.get("adset_id", "")
        if not ad_set_id:
            raise ValueError(f"Ad set creation failed — no id in response: {adset}")

        return campaign_id, ad_set_id, "meta"

    async def _book_via_meta_mcp(
        self,
        campaign_name: str,
        objective: str,
        daily_budget_cents: int,
        adset_name: str,
        optimization_goal: str,
        targeting_countries: list[str],
    ) -> tuple[str, str, str]:
        """MCP counterpart of ``_book_via_meta_api``.

        create_adset() takes no bid_amount here: create_campaign() always
        creates CBO campaigns, which reject ad-set-level bid fields.
        """
        from ..clients.meta_ads_mcp_client import MetaAdsMCPClient
        from ..config.settings import settings as _settings

        async with MetaAdsMCPClient(
            access_token=_settings.meta_access_token,
            ad_account_id=_settings.meta_ad_account_id,
            page_id=_settings.meta_page_id,
        ) as client:
            camp = await client.create_campaign(
                name=campaign_name,
                objective=objective,
                daily_budget_cents=daily_budget_cents,
            )
            campaign_id = camp.get("campaign_id") or camp.get("id", "")
            if not campaign_id:
                raise ValueError(f"Campaign creation failed — no id in response: {camp}")

            goal = _pick_optimization_goal(optimization_goal, camp)
            try:
                adset = await client.create_adset(
                    campaign_id=campaign_id,
                    name=f"{adset_name} Ad Set",
                    optimization_goal=goal,
                    billing_event="IMPRESSIONS",
                    targeting_countries=targeting_countries,
                )
                ad_set_id = adset.get("ad_set_id") or adset.get("id", "")
                if not ad_set_id:
                    raise ValueError(f"Ad set creation failed — no id in response: {adset}")
            except Exception:
                try:
                    await client.delete(campaign_id)
                except Exception:
                    logger.exception("Could not delete orphaned Meta campaign %s", campaign_id)
                raise

            stored_goal = (adset.get("created_ad_set") or {}).get("optimization_goal")
            if stored_goal and stored_goal != goal:
                logger.warning(
                    "Meta stored optimization_goal %s for ad set %s (requested %s)",
                    stored_goal,
                    ad_set_id,
                    goal,
                )

            return campaign_id, ad_set_id, "meta"

    def get_status(self) -> dict[str, Any]:
        """Get current flow status.

        Returns:
            Current state summary
        """
        return {
            "execution_status": self.state.execution_status.value,
            "budget_allocations": {
                k: v.model_dump() for k, v in self.state.budget_allocations.items()
            },
            "recommendations_by_channel": {
                ch: len(recs) for ch, recs in self.state.channel_recommendations.items()
            },
            "pending_approvals": len(self.state.pending_approvals),
            "booked_lines": len(self.state.booked_lines),
            "errors": self.state.errors,
            "updated_at": self.state.updated_at.isoformat(),
        }
