# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Multi-seller deal orchestration for Campaign Automation.

Coordinates the multi-seller flow described in the Campaign Automation
Strategic Plan, Section 7.2:

  1. Discover sellers via agent registry
  2. Request quotes from qualifying sellers in parallel
  3. Normalize and rank quotes using QuoteNormalizer
  4. Select optimal deals within budget constraints
  5. Book selected deals through the deals API

This module is the core of Campaign Automation's "shop the market"
capability.  It enables the buyer agent to simultaneously contact
multiple sellers, compare pricing on an apples-to-apples basis, and
book the best deals for a campaign channel.

Integration points:
  - RegistryClient: seller discovery
  - DealsClient: quote requests and deal booking
  - QuoteNormalizer: cross-seller quote comparison
  - EventBus: event emission at each stage

Reference: Campaign Automation Strategic Plan, Section 7.2
2A: Multi-Seller Deal Orchestration.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..auth.key_store import ApiKeyStore
from ..booking.quote_normalizer import NormalizedQuote, QuoteNormalizer
from ..clients.capability_client import (
    CapabilityClient,
    CapabilityDiscoveryResult,
)
from ..clients.contract_mappers import _money_from_float
from ..clients.deals_client import (
    DealBookingOutcomeUnknown,
    DealBookingPendingApproval,
    DealsClientError,
)
from ..clients.sgp_client import SGPClient
from ..events.models import Event, EventType
from ..models.audience_plan import AudiencePlan, AudienceStrictness
from ..models.deals import (
    DealBookingRequest,
    DealResponse,
    QuoteRequest,
    QuoteResponse,
)
from ..models.sgp import normalize_unknown_policy
from ..registry.models import AgentCard, TrustLevel
from ..storage import audience_audit_log
from .audience_degradation import (
    CannotFulfillPlan,
    DegradationLog,
    DegradationLogEntry,
    degrade_plan_for_seller,
    synthesize_capabilities_from_unsupported,
)

logger = logging.getLogger(__name__)


def _failure_reason(
    exc: BaseException,
    *,
    timeout: float | None = None,
    context: str = "",
) -> str:
    """Describe a failed call: exception class + bound + operation + detail.

    ``str(httpx.ReadTimeout)`` is EMPTY (S2 live proof 2026-07-21, Bug K),
    so a bare ``str(exc)`` left the ``negotiation.concluded`` "unavailable"
    outcome causeless. The class name and operation context are therefore
    always included; the bounding timeout is added for timeout-class
    failures (e.g. ``"ReadTimeout after 720s (POST .../proposals)"``).
    """
    parts = [type(exc).__name__]
    if timeout is not None and isinstance(exc, TimeoutError | httpx.TimeoutException):
        parts.append(f"after {timeout:g}s")
    if context:
        parts.append(f"({context})")
    base = " ".join(parts)
    detail = str(exc).strip()
    return f"{base}: {detail}" if detail else base


# Valid values for ``sgp_unknown_policy`` (how to treat sellers absent from
# the buyer's SGP portfolio while enforcing) now live with the client as
# ``UNKNOWN_VENDOR_POLICIES`` / ``normalize_unknown_policy``, so
# SGP_UNKNOWN_VENDOR_POLICY means the same thing everywhere.


# Error code emitted by the seller per proposal §5.7 layer 3 when the
# AudiencePlan carries parts the seller can't honor. Used by the retry-on-
# rejection path in `select_and_book` to detect the structured rejection.
_AUDIENCE_PLAN_UNSUPPORTED_CODE = "audience_plan_unsupported"

# 409 codes an approval-gated seller returns when a re-submitted booking
# will never succeed (seller-agent#156): stop re-submitting on these.
_TERMINAL_BOOKING_REJECTIONS = frozenset(
    {"booking_rejected", "proposal_rejected", "quote_already_booked"}
)
# Final rejections of a re-submitted held booking. ``quote_already_booked``
# is not one: on a re-submit it means an earlier re-submit of this same
# booking was booked (e.g. it timed out after the seller booked it).
_TERMINAL_RESUBMIT_REJECTIONS = frozenset({"booking_rejected", "proposal_rejected"})
# Tolerance for float rounding when comparing a deal's cost to the budget.
_BUDGET_EPSILON = 0.005


def _deal_cost(cpm: float | None, impressions: int | None) -> float | None:
    """Cost of a deal: CPM x impressions / 1000, or None when either is unknown."""
    if cpm is None or not impressions:
        return None
    return round(cpm * impressions / 1000.0, 2)


class _SellerIncompatibleForCampaign(Exception):
    """Internal signal: seller cannot fulfill the campaign's audience plan.

    Raised inside `_book_with_audience_retry` after the degrade-and-retry
    path has been exhausted. Caught by `select_and_book`, which records
    the seller in `DealSelection.incompatible_sellers`. NOT a public type
    -- the higher-level orchestrator surfaces incompatibility via the
    selection result, not by exception type.
    """


def _agreed_cpms_by_quote(negotiations: list[dict[str, Any]]) -> dict[str, float]:
    """Map each bookable negotiated quote id to the price agreed for it.

    In book-original mode that is the original quote (``quote_id``); in
    re-quote mode it is the fresh quote (``requoted_quote_id``). Only
    accepted negotiations with a price count.
    """
    agreed: dict[str, float] = {}
    for record in negotiations:
        if record.get("outcome") != "accepted" or record.get("agreed_cpm") is None:
            continue
        quote_id = record.get("requoted_quote_id") or record.get("quote_id")
        if quote_id:
            agreed[str(quote_id)] = float(record["agreed_cpm"])
    return agreed


def _booked_price_mismatch(agreed: float, deal: DealResponse, max_cpm: float | None) -> str | None:
    """Explain why a negotiated booking was NOT struck at the agreed price.

    Returns None when the seller struck exactly ``agreed`` (compared as
    integer micros, the unit money is defined in on the wire, so a ragged
    float that round-tripped through micros still matches while one micro
    of real difference does not) and, when ``max_cpm`` is given, at or
    below it. Otherwise returns the reason. Fails closed: an unpriced deal
    or an unconvertible price is a mismatch.
    """
    struck = deal.pricing.final_cpm
    if struck is None:
        return (
            f"deal {deal.deal_id} came back unpriced but the negotiated price was "
            f"{agreed:.2f}; the deal exists and needs reconciliation"
        )
    agreed_money = _money_from_float(agreed)
    struck_money = _money_from_float(struck)
    if (
        agreed_money is None
        or struck_money is None
        or struck_money.amount_micros != agreed_money.amount_micros
    ):
        return (
            f"deal {deal.deal_id} was struck at {struck:.2f} CPM but the negotiated "
            f"price was {agreed:.2f}; the deal exists and needs reconciliation"
        )
    if max_cpm is not None and struck > max_cpm:
        # Unreachable while the walk guard keeps agreed <= max_cpm, kept so a
        # future regression there still cannot book above the ceiling quietly.
        return (
            f"deal {deal.deal_id} was struck at {struck:.2f} CPM, above the buyer's "
            f"ceiling {max_cpm:.2f}; the deal exists and needs reconciliation"
        )
    return None


def _merge_negotiated_results(
    quote_results: list[SellerQuoteResult],
    negotiated_results: list[SellerQuoteResult],
) -> list[SellerQuoteResult]:
    """Fold negotiated results into the quote pool.

    A result re-priced on the ORIGINAL quote id replaces that quote's entry,
    so the pool never carries two prices for one quote id (downstream
    quote-id lookups such as ``quote_seller_map`` would otherwise see
    whichever came last). A fresh re-quote (legacy mode) has its own id and
    is appended, leaving the original above-ceiling entry in place for the
    ranking filter to discard as before.
    """
    by_quote_id = {r.quote.quote_id: r for r in negotiated_results if r.quote is not None}
    merged = [
        by_quote_id.pop(r.quote.quote_id, r) if r.quote is not None else r for r in quote_results
    ]
    merged.extend(by_quote_id.values())
    return merged


def _is_audience_plan_unsupported(exc: DealsClientError) -> bool:
    """True when the seller error is the structured audience-plan rejection.

    The check is forgiving: we accept a 400 with `error_code` matching the
    spec's code, OR a 400 whose payload contained an `unsupported` list (in
    case a seller variant emits a different top-level code but still carries
    the structured list). Either way, we have a list of `{path, reason}`
    entries to drive `degrade_plan_for_seller`.
    """

    if exc.status_code != 400:
        return False
    if exc.error_code == _AUDIENCE_PLAN_UNSUPPORTED_CODE:
        return True
    return bool(exc.unsupported)


# ---------------------------------------------------------------------------
# Pre-flight strictness gating helpers (proposal §5.7 layer 2)
# ---------------------------------------------------------------------------

# Map the path prefix in a `DegradationLogEntry` to the role whose strictness
# governs whether the orchestrator skips the seller. Anything that isn't a
# top-level role (e.g., "primary.taxonomy") is treated as "primary" so a
# version-mismatch on the primary triggers the primary's strictness.
_ROLE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("primary", "primary"),
    ("constraints", "constraints"),
    ("extensions", "extensions"),
    ("exclusions", "exclusions"),
)


def _entry_role(entry: DegradationLogEntry) -> str:
    """Return the top-level role name from a degradation entry's path.

    "primary" -> "primary"; "primary.taxonomy" -> "primary";
    "extensions[0]" -> "extensions"; "constraints[2]" -> "constraints".
    Falls back to "primary" if the path doesn't match a known role -- the
    safest interpretation, since unrecognized drops shouldn't silently
    pass through a relaxed role's policy.
    """

    path = entry.path or ""
    for prefix, role in _ROLE_PREFIXES:
        if path == prefix or path.startswith(f"{prefix}.") or path.startswith(f"{prefix}["):
            return role
    return "primary"


def _entry_is_agentic(entry: DegradationLogEntry) -> bool:
    """True when the dropped ref had `type=agentic`.

    Agentic refs are governed by their own strictness key (regardless of
    which role they sat in) per proposal §5.7's policy table.
    """

    if entry.original_ref is None:
        return False
    return entry.original_ref.get("type") == "agentic"


def _strictness_skip_required(
    log: DegradationLog, strictness: AudienceStrictness
) -> tuple[bool, str | None]:
    """Decide whether to skip a seller given a pre-flight degradation log.

    Walks each `DegradationLogEntry`, classifies it (agentic vs. role),
    looks up the matching strictness level, and returns True if any entry
    has its level set to "required". Per proposal §5.7's recommendation:

    - `primary=required` and primary got dropped -> skip seller.
    - `constraints=preferred` and constraints got dropped -> proceed (log).
    - `extensions=optional` and extensions got dropped -> proceed.
    - `agentic=optional` and agentic ref got dropped -> proceed.

    Returns (skip, reason). `reason` is set when skip=True so the caller
    can surface a human-readable cause into the failed_bookings list.
    """

    for entry in log:
        if _entry_is_agentic(entry):
            level = strictness.agentic
            role_label = "agentic"
        else:
            role = _entry_role(entry)
            level = getattr(strictness, role, "optional")
            role_label = role
        if level == "required":
            return True, (
                f"audience_strictness.{role_label}=required but seller dropped "
                f"{entry.path} ({entry.reason})"
            )
    return False, None


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class NegotiationConfig:
    """Config for the above-ceiling negotiation stage.

    When a seller's quote exceeds the buyer's ``max_cpm`` ceiling but is
    within the negotiation band (``effective_cpm <= max_cpm * band``),
    the orchestrator attempts a deterministic negotiation via the
    seller's negotiation surface before discarding the quote. No LLM is
    in the loop for the negotiation decision itself.

    Attributes:
        enabled: Master switch. When False, the legacy strict filter is
            restored: above-ceiling quotes are discarded without any
            negotiation attempt.
        band: Negotiation band as a multiplier on ``max_cpm``. Default
            1.25 mirrors the reference SDK's
            ``negotiation_band_per_mille=1250`` (iab-agentic-primitives
            harness, commit 981b19d). ``band=1.0`` restores the strict
            legacy filter behavior.
        max_rounds: Bounded number of seller responses (the proposal's
            round-1 counter included) before the buyer walks away.
        timeout_seconds: HTTP timeout for the negotiation surface
            (proposal open + counter rounds), SEPARATE from the quote
            timeout. Sellers may answer ``POST /proposals``
            with a synchronous LLM crew measured at ~646 s on the live
            rig, so the quote timeout (30 s, deterministic engine) must
            not bound negotiation calls. Default 720 s mirrors
            ``Settings.negotiation_timeout_seconds``
            (env ``NEGOTIATION_TIMEOUT_SECONDS``).
        requote_after_agreement: How the buyer books after a negotiation
            concludes accepted at price P. Default True (re-quote): the
            buyer re-requests a quote with ``target_cpm`` = P and books
            that fresh quote, refusing to book unless it comes back at
            exactly P as integer micros (``_requote_at_agreed_price``).
            When False (book-original): the buyer books the ORIGINAL
            quote id and relies on the seller striking P at booking
            (seller-agent ``deal_service.book_deal`` resolves the accepted
            negotiation from the quote id, seller #96).

            Why re-quote is still the default: seller ``main`` indexes an
            accepted negotiation by quote only when it went through a
            counter-offer (``negotiation_service.submit_proposal`` persists
            the negotiation only when a ``NegotiationHistory`` was opened).
            When the seller accepts the buyer's opening proposal outright,
            nothing is indexed, and booking the original quote strikes
            the QUOTED price, above the buyer's ceiling. Until the seller
            indexes accepted proposals too (seller-agent #199, which needs
            ``quote_id`` on the opening ``POST /proposals``; the buyer now
            sends it), re-quote is the safe mode: against a seller that
            prices from its rate card
            and ignores ``target_cpm`` (seller #91) it refuses to book
            (``requote_price_mismatch``) rather than overpaying. In
            book-original mode, ``select_and_book`` compares the struck
            ``final_cpm`` with P after booking and reports a mismatch as
            ``booked_price_mismatch`` instead of a clean booking.
    """

    enabled: bool = True
    band: float = 1.25
    max_rounds: int = 3
    timeout_seconds: float = 720.0
    requote_after_agreement: bool = True

    @classmethod
    def from_settings(cls, settings: Any) -> NegotiationConfig:
        """Build from application ``Settings`` (env-driven, default ON)."""
        return cls(
            enabled=settings.negotiation_enabled,
            band=settings.negotiation_band,
            max_rounds=settings.negotiation_max_rounds,
            timeout_seconds=settings.negotiation_timeout_seconds,
            requote_after_agreement=settings.negotiation_requote_after_agreement,
        )


@dataclass
class InventoryRequirements:
    """Describes what inventory the campaign needs.

    Used by discover_sellers to find qualifying sellers in the
    agent registry.

    Attributes:
        media_type: Type of media inventory needed (ctv, display, audio).
        deal_types: Acceptable deal types (PG, PD, PA).
        content_categories: Optional IAB content category codes.
        excluded_sellers: Seller IDs to exclude from discovery.
        min_impressions: Minimum impression volume needed.
        max_cpm: Maximum acceptable CPM for filtering quotes.
        audience_plan: Typed audience plan from the brief / Audience Planner.
            None on legacy paths that have not yet been wired through.
            Threaded onto DealParams / QuoteRequest / DealBookingRequest so
            the audience surface survives all the way to the seller. See
            proposal §5.2 + §5.3.
        audience_strictness: Per-role strictness policy (`primary`,
            `constraints`, `extensions`, `agentic`). Defaults to None;
            `select_and_book` falls back to `AudienceStrictness()` defaults
            when None. Threaded from the campaign brief so the
            orchestrator's pre-flight gate (§5.7 layer 2 + §13) knows
            which roles must be preserved when degrading per seller.
    """

    media_type: str
    deal_types: list[str]
    content_categories: list[str] = field(default_factory=list)
    excluded_sellers: list[str] = field(default_factory=list)
    min_impressions: int | None = None
    max_cpm: float | None = None
    audience_plan: AudiencePlan | None = None
    audience_strictness: AudienceStrictness | None = None


def _currency_mismatch(seller_currency: str, campaign_currency: str) -> str:
    return (
        f"currency_mismatch: seller priced in {seller_currency}, campaign is in "
        f"{campaign_currency}; prices in different currencies are not compared"
    )


@dataclass
class DealParams:
    """Parameters for requesting quotes from sellers.

    Maps to the QuoteRequest model used by the deals API client.

    Attributes:
        product_id: Seller product to request a quote for.
        deal_type: Desired deal type (PG, PD, PA).
        impressions: Desired impression volume.
        flight_start: Campaign start date (ISO string).
        flight_end: Campaign end date (ISO string).
        target_cpm: Optional target CPM to include in the request.
        media_type: Media type (digital, ctv, linear_tv).
        audience_plan: Typed audience plan threaded from
            InventoryRequirements / CampaignPlan. None on legacy paths
            that have not yet been wired through. Forwarded to QuoteRequest
            so the seller receives the campaign's audience targeting.
        product_name: Human-readable name of the recommended product.
            Used by cross-seller product resolution to
            find an equivalent product by name on a seller whose catalog
            does not contain ``product_id``. None on legacy paths.
        channel: Discovery-vocabulary channel/media type of the
            recommendation (e.g. "display", "ctv" -- NOT the pricing
            enum in ``media_type``). Used by cross-seller product
            resolution's channel/ad-format fallback. When None,
            resolution falls back to ``media_type``.
        allow_product_substitution: When False (the default), a quote for
            a product other than ``product_id`` -- an equivalent found by
            name or channel on a seller whose catalog lacks the approved
            product -- is quoted and ranked but NOT booked: it is reported
            in ``failed_bookings`` as ``product_substitution_requires_approval``
            so the substitute can be re-approved. Set True only when the
            caller has approved substitution.
        preferred_deal_types: The campaign brief's deal-type preference,
            most preferred first (e.g. ``["PG", "PD"]``). When set, each
            seller is quoted the first preferred type its resolved product
            sells (the catalog's ``ext.deal_types``), and a seller whose
            product sells none of them is skipped with a
            ``deal_type_not_supported`` error. None keeps ``deal_type``.
        currency: ISO 4217 currency of the campaign. Every price the buyer
            sends is labelled with it, and its CPM ceiling is in it; a
            seller price in another currency is never compared with them.
    """

    product_id: str
    deal_type: str
    impressions: int
    flight_start: str
    flight_end: str
    target_cpm: float | None = None
    media_type: str = "digital"
    audience_plan: AudiencePlan | None = None
    product_name: str | None = None
    channel: str | None = None
    preferred_deal_types: list[str] | None = None
    allow_product_substitution: bool = False
    currency: str = "USD"


def _product_deal_types(product: Any) -> list[str]:
    """Deal types a catalog product is sold as (``ext.deal_types``), upper-cased.

    Empty when the seller doesn't say, so the caller can't check.
    """
    ext = getattr(product, "ext", None) or {}
    raw = ext.get("deal_types") if isinstance(ext, dict) else None
    if not isinstance(raw, list):
        return []
    return [str(v).strip().upper() for v in raw if isinstance(v, str) and v.strip()]


def _choose_deal_type(
    deal_params: DealParams, product: Any | None
) -> tuple[str | None, str | None]:
    """Pick the deal type to quote one seller: ``(deal_type, error)``.

    Without a brief preference, ``deal_params.deal_type`` is used as before.
    With one, the first preferred type the resolved product is sold as
    wins; if it sells none of them, ``deal_type`` is None and ``error``
    says why. When the product's deal types are unknown (no catalog, or
    the seller doesn't list them) the most preferred type is used.
    """
    preferred = deal_params.preferred_deal_types
    if not preferred:
        return deal_params.deal_type, None
    sold = _product_deal_types(product) if product is not None else []
    if not sold:
        return preferred[0], None
    for deal_type in preferred:
        if deal_type in sold:
            return deal_type, None
    product_id = getattr(product, "id", None) or deal_params.product_id
    return None, (
        f"deal_type_not_supported: product {product_id!r} is sold as "
        f"{', '.join(sold)}; the brief asks for {', '.join(preferred)}"
    )


def _is_unapproved_substitute(result: SellerQuoteResult, deal_params: DealParams) -> bool:
    """Whether ``result``'s seller was asked to quote a product other than
    the approved one, without the caller allowing substitution.

    Decided by how the product was resolved, not by comparing IDs again:
    only an ``exact_id`` match (the approved ID is in this seller's
    catalog) is the approved product. A name or channel match is a
    substitute, even when its ID looks like the approved one (``PROD-A``
    on another seller is a different product from ``prod-a``).
    """
    if deal_params.allow_product_substitution or result.requested_product_id is None:
        return False
    if result.resolution_outcome is not None:
        return result.resolution_outcome != "exact_id"
    return result.requested_product_id != deal_params.product_id.strip()


# The pricing MediaType a seller's product is sold as, from its catalog
# ``ext.inventory_type`` (or declared ad_formats). Anything else is digital.
_LINEAR_INVENTORY = frozenset({"linear_tv", "linear"})


def _product_media_type(product: Any, deal_params: DealParams) -> tuple[str | None, str | None]:
    """The wire media type to quote ``product`` with: ``(media_type, error)``.

    The seller's own catalog decides, not the caller's default: a CTV
    product is quoted as ``ctv`` and any other typed product as
    ``digital``, whatever the caller sent. Linear TV is refused: it is
    bought on daypart, CPP and GRP terms the buyer doesn't send, and
    quoting it as a digital CPM deal books the wrong commercial terms.
    Without a catalog entry (no catalog client), ``deal_params.media_type``
    is used as before.
    """
    if product is None:
        return deal_params.media_type, None
    ext = getattr(product, "ext", None) or {}
    inventory_type = str(ext.get("inventory_type") or "").strip().lower()
    from ..clients.opendirect_client import _normalize_ad_format

    formats = {_normalize_ad_format(str(f)) for f in ext.get("ad_formats") or []}
    if inventory_type in _LINEAR_INVENTORY or (not inventory_type and formats & _LINEAR_INVENTORY):
        product_id = getattr(product, "id", None) or deal_params.product_id
        return None, (
            f"media_type_not_supported: product {product_id!r} is linear TV, which needs "
            "daypart, CPP and GRP terms this booking path doesn't send; book it with the "
            "seller's linear TV terms instead"
        )
    if inventory_type == "ctv" or (not inventory_type and formats == {"ctv"}):
        return "ctv", None
    if inventory_type or formats:
        return "digital", None
    return deal_params.media_type, None


@dataclass
class SellerQuoteResult:
    """Result of requesting a quote from a single seller.

    Captures either a successful QuoteResponse or an error string
    for sellers that failed to respond.

    Attributes:
        seller_id: The seller's agent ID.
        seller_url: The seller's base URL.
        quote: The QuoteResponse if successful, None on failure.
        deal_type: The deal type that was requested.
        error: Error message if the request failed, None on success.
        requested_product_id: The product the buyer asked THIS seller to
            quote after cross-seller product resolution. Differs from the
            approved ``DealParams.product_id`` when resolution substituted
            an equivalent product. None when resolution did not run. A
            negotiated re-quote carries its original quote's value.
        resolution_outcome: How ``requested_product_id`` was resolved
            (``exact_id``, ``name_match``, ``channel_match``); only
            ``exact_id`` is the approved product. None when resolution did
            not run. A negotiated re-quote carries its original quote's value.
    """

    seller_id: str
    seller_url: str
    quote: QuoteResponse | None
    deal_type: str
    error: str | None
    requested_product_id: str | None = None
    resolution_outcome: str | None = None


@dataclass
class DealSelection:
    """Result of the deal selection and booking phase.

    Attributes:
        booked_deals: List of successfully booked DealResponses.
        failed_bookings: List of dicts with quote_id and error details.
            Includes ``error_code: "booked_price_mismatch"`` entries for
            negotiated quotes the seller booked at a price other than the
            agreed one (``agreed_cpm``, ``struck_cpm``, ``deal_id``). Those
            deals EXIST on the seller and are not in ``booked_deals``; they
            need operator reconciliation.
        total_spend: Total estimated spend across booked deals.
        remaining_budget: Budget remaining after booking.
        incompatible_sellers: Seller IDs the orchestrator decided not to
            route this campaign to because their audience-plan capabilities
            cannot be reconciled even after degradation+retry. Surfaced for
            the higher-level error path; this orchestrator does not auto-
            route to a different seller (that's a higher-level concern).
        degradation_logs: Per-deal degradation logs produced when
            `degrade_plan_for_seller` fired during a retry-on-rejection.
            Keyed by quote_id; absent when the original plan booked
            cleanly. Surfaced into the audit-trail surface (proposal §13a).
        unconfirmed_bookings: Bookings whose answer never came back
            (``DealBookingOutcomeUnknown``): the seller may have booked.
            Each keeps the request and ``idempotency_key`` sent, so
            ``confirm_unconfirmed_booking`` can replay it; re-quoting
            instead could book a second deal. Each takes a deal slot and
            reserves its minimum spend, like a booked deal.
        pending_approvals: Bookings the seller is holding for operator
            approval (HTTP 202 ``pending_approval``). Each entry carries
            ``quote_id``, ``approval_id``, ``seller_id``, ``seller_url``,
            ``reserved_spend`` and the seller's ``message``. They are not
            deals yet: pass an entry to
            ``MultiSellerOrchestrator.resubmit_pending_booking`` once the
            seller has decided. Each one counts toward the deal count and
            reserves what it will cost if approved (CPM x impressions, or
            the minimum spend if larger), so an approval later can't take
            the campaign past ``count`` or the budget.
    """

    booked_deals: list[DealResponse]
    failed_bookings: list[dict[str, Any]]
    total_spend: float
    remaining_budget: float
    incompatible_sellers: list[str] = field(default_factory=list)
    degradation_logs: dict[str, DegradationLog] = field(default_factory=dict)
    unconfirmed_bookings: list[dict[str, Any]] = field(default_factory=list)
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class OrchestrationResult:
    """Complete result from an end-to-end orchestration run.

    Captures data from every stage of the orchestration flow so
    the caller can inspect what happened.

    Attributes:
        discovered_sellers: Sellers found via registry discovery.
        quote_results: Raw results from parallel quote requests. When a
            negotiation concluded accepted, that seller's entry is the
            original quote re-priced at the agreed CPM (the negotiation
            record keeps the quoted price). In legacy re-quote mode the
            fresh re-quote appears here alongside the original results.
        ranked_quotes: Quotes after normalization and ranking.
        selection: The deal selection and booking result.
        negotiations: One record per negotiation attempt on an
            above-ceiling-within-band quote: seller,
            original quote, opening price, per-round history, outcome
            (``accepted`` / ``walked_away`` / ``rejected`` /
            ``unavailable`` / ``requote_failed`` /
            ``requote_above_ceiling`` / ``requote_price_mismatch``),
            agreed CPM, and the fresh quote id when re-quoted (legacy
            re-quote mode only; None when the original quote is booked).
    """

    discovered_sellers: list[AgentCard]
    quote_results: list[SellerQuoteResult]
    ranked_quotes: list[NormalizedQuote]
    selection: DealSelection
    negotiations: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# MultiSellerOrchestrator
# ---------------------------------------------------------------------------


class MultiSellerOrchestrator:
    """Coordinates multi-seller deal discovery, quoting, and booking.

    This is the core orchestration engine for Campaign Automation's
    multi-seller flow.  It connects the registry client (for seller
    discovery), deals client (for quoting and booking), quote
    normalizer (for cross-seller comparison), and event bus (for
    observability).

    Usage::

        orchestrator = MultiSellerOrchestrator(
            registry_client=registry,
            deals_client_factory=lambda url, **kw: DealsClient(url, **kw),
            event_bus=bus,
        )

        result = await orchestrator.orchestrate(
            inventory_requirements=InventoryRequirements(
                media_type="ctv",
                deal_types=["PD", "PG"],
            ),
            deal_params=DealParams(
                product_id="prod-ctv-001",
                deal_type="PD",
                impressions=500_000,
                flight_start="2026-04-01",
                flight_end="2026-04-30",
            ),
            budget=100_000.0,
            max_deals=3,
        )

    Args:
        registry_client: RegistryClient instance for seller discovery.
        deals_client_factory: Callable that creates a DealsClient for a
            given seller URL.  Signature: ``(seller_url, **kwargs) -> DealsClient``.
        event_bus: Optional EventBus for emitting events.  When None,
            events are silently skipped.
        quote_normalizer: Optional QuoteNormalizer for comparing quotes.
            When None, a default normalizer with no supply-path data is used.
        quote_timeout: Timeout in seconds for individual quote requests.
            Defaults to 30.0 seconds.
        catalog_client_factory: Optional factory for per-seller catalog
            clients (``(seller_url) -> client`` with an async
            ``list_products``). When provided, the orchestrator resolves
            the recommended product onto EACH seller's own catalog before
            quoting it -- a product ID is only ever sent to
            the seller it came from. When None, the legacy passthrough
            behavior is preserved (same product_id sent to every seller).
        key_store: Optional ApiKeyStore used to attach a per-seller
            credential to outbound quote/negotiation/booking requests.
            Defaults to ``ApiKeyStore()`` (``~/.ad_buyer/seller_keys.json``)
            when not injected, matching the lookup already used by the MCP
            server's key-management tools. A seller with no stored key is
            sent no credential -- unchanged from today's behavior -- but
            that is logged so a resulting 401 is locally diagnosable.
        sgp_client: Optional SGP (IAB Diligence Platform) client used by
            the vendor-approval gate. Only consulted when ``sgp_enforce``
            is True; with enforcement off (the default) no SGP calls are
            made and behavior is unchanged.
        sgp_enforce: When True, ``discover_sellers`` excludes sellers
            whose IAB buyer-agent approval is not positively verified on
            the buyer's SGP tenant, and fails closed (excludes ALL
            sellers, with a causeful ``sgp.vendor_gate`` reason) when the
            approval check cannot complete -- including when no
            ``sgp_client`` is configured at all.
        sgp_unknown_policy: How to treat sellers absent from the buyer's
            SGP portfolio while enforcing. One of ``"block"`` (default),
            ``"warn"`` (keep, with a warning event), ``"allow"``.
    """

    def __init__(
        self,
        registry_client: Any,
        deals_client_factory: Callable[..., Any],
        event_bus: Any | None = None,
        quote_normalizer: QuoteNormalizer | None = None,
        quote_timeout: float = 30.0,
        capability_client: CapabilityClient | None = None,
        negotiation_client: Any | None = None,
        negotiation_config: NegotiationConfig | None = None,
        catalog_client_factory: Callable[..., Any] | None = None,
        key_store: ApiKeyStore | None = None,
        sgp_client: Any | None = None,
        sgp_enforce: bool = False,
        sgp_unknown_policy: str = "block",
    ) -> None:
        self._registry = registry_client
        self._deals_client_factory = deals_client_factory
        self._key_store = key_store if key_store is not None else ApiKeyStore()
        self._event_bus = event_bus
        self._normalizer = quote_normalizer or QuoteNormalizer()
        self._quote_timeout = quote_timeout
        # Optional pre-flight capability client. When provided alongside an
        # `audience_plan` and `audience_strictness` on `select_and_book`,
        # the orchestrator runs the §5.7 layer 1+2 pre-flight before booking.
        # When None, it falls back to the layer-3 retry-only path.
        self._capability_client = capability_client
        # Negotiation stage: client speaking the seller's
        # proposal + shared-NegotiationMessage surface. Lazily constructed
        # from `ad_buyer.negotiation.NegotiationClient` when None and the
        # stage is enabled; injectable for tests.
        self._negotiation_client = negotiation_client
        self._negotiation_config = negotiation_config or NegotiationConfig()
        # Cross-seller product resolution. Optional, same
        # injection idiom as `capability_client`: when None, no resolution
        # runs and the quote path behaves exactly as before.
        self._catalog_client_factory = catalog_client_factory
        # SGP vendor-approval gate. Inert
        # unless ``sgp_enforce`` is True: with enforcement off there are
        # ZERO SGP calls and discovery behavior is byte-identical to the
        # pre-gate orchestrator, even when a client is injected. When
        # enforcing, `discover_sellers` excludes sellers whose IAB
        # buyer-agent approval cannot be positively verified on the
        # buyer's SGP (IAB Diligence Platform) tenant -- and FAILS CLOSED
        # (no seller passes) when the check itself cannot complete.
        self._sgp_client = sgp_client
        self._sgp_enforce = sgp_enforce
        # Shared canonicalizer, so "BLOCK" from an env var resolves the same
        # way here as in the buyer-deal tools instead of raising in one place
        # and being reinterpreted in another.
        self._sgp_unknown_policy = normalize_unknown_policy(sgp_unknown_policy)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        """Release resources this orchestrator owns.

        Closes the SGP client's connection pool. Idempotent and best-effort:
        teardown must never be the thing that raises, so a failure to close is
        logged and swallowed. Callers that build an orchestrator per process
        can skip this; anything constructing them repeatedly should call it.
        """
        client = self._sgp_client
        if client is None:
            return
        closer = getattr(client, "aclose", None)
        if closer is None:
            return
        try:
            await closer()
        except Exception as exc:  # noqa: BLE001 - teardown must not raise
            logger.warning("Failed to close the SGP client: %s", exc)

    async def __aenter__(self) -> MultiSellerOrchestrator:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    # ------------------------------------------------------------------
    # Event helpers
    # ------------------------------------------------------------------

    async def _emit(
        self,
        event_type: EventType,
        payload: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Emit an event to the event bus.  Fail-open."""
        if self._event_bus is None:
            return
        try:
            event = Event(
                event_type=event_type,
                payload=payload or {},
                metadata=kwargs,
            )
            await self._event_bus.publish(event)
        except Exception as exc:  # noqa: BLE001 - event emission is fail-open by design
            logger.warning("Failed to emit event %s: %s", event_type, exc)

    # ------------------------------------------------------------------
    # Credentialed client construction
    # ------------------------------------------------------------------

    def _client_for_booking(self, seller_url: str) -> Any:
        """Build a DealsClient for *seller_url*, attaching any stored key.

        Looks up a per-seller API key from ``self._key_store`` and forwards
        it to the deals-client factory (as ``api_key``) so outbound quote,
        negotiation, and booking requests carry the credential the seller
        expects. When no key is stored for this seller, the client is
        built exactly as before the credential wiring existed -- no
        credential attached -- but that is logged here so a resulting
        401 from the seller has a local, immediate explanation instead of
        being a bare surprise.
        """
        api_key = self._key_store.get_key(seller_url)
        if api_key is None:
            logger.info(
                "No stored API key for seller %s; sending request without a "
                "credential. If the seller requires one, this will surface "
                "as a 401 from the seller.",
                seller_url,
            )
        return self._deals_client_factory(seller_url, api_key=api_key)

    # ------------------------------------------------------------------
    # Stage 1: Discover sellers
    # ------------------------------------------------------------------

    async def discover_sellers(self, requirements: InventoryRequirements) -> list[AgentCard]:
        """Discover qualifying sellers from the agent registry.

        Queries the registry for sellers matching the media type and
        capabilities filter, then applies exclusion rules:
        - Removes sellers in the excluded_sellers list
        - Removes sellers with BLOCKED trust level
        - When ``sgp_enforce`` is on: removes sellers whose IAB
          buyer-agent approval is not verified on the buyer's SGP tenant
          (fail-closed when the check cannot complete). The
          ``inventory.discovered`` event reflects the POST-gate list so
          downstream counts stay truthful.

        Args:
            requirements: Inventory requirements for filtering sellers.

        Returns:
            List of AgentCards for qualifying sellers.
        """
        # Build capabilities filter from media type
        capabilities_filter = [requirements.media_type]

        sellers = await self._registry.discover_sellers(
            capabilities_filter=capabilities_filter,
        )

        # Filter out excluded sellers
        excluded_set = set(requirements.excluded_sellers)
        sellers = [s for s in sellers if s.agent_id not in excluded_set]

        # Filter out blocked sellers
        sellers = [s for s in sellers if s.trust_level != TrustLevel.BLOCKED]

        # SGP vendor-approval gate. Only entered when
        # enforcement is on: the disabled default makes zero SGP calls and
        # leaves the discovery result byte-identical.
        if self._sgp_enforce:
            sellers = await self._apply_sgp_gate(sellers)

        # Emit discovery event
        await self._emit(
            EventType.INVENTORY_DISCOVERED,
            payload={
                "media_type": requirements.media_type,
                "sellers_found": len(sellers),
                "seller_ids": [s.agent_id for s in sellers],
            },
        )

        logger.info(
            "Discovered %d sellers for media_type=%s",
            len(sellers),
            requirements.media_type,
        )
        return sellers

    # ------------------------------------------------------------------
    # Stage 1 gate: SGP vendor approval
    # ------------------------------------------------------------------

    async def _emit_sgp_gate(
        self,
        seller: AgentCard,
        *,
        domain: str | None,
        outcome: str,
        reason: str | None = None,
        company_name: str | None = None,
    ) -> None:
        """Emit one ``sgp.vendor_gate`` event for a per-seller decision."""
        await self._emit(
            EventType.SGP_VENDOR_GATE,
            payload={
                "seller_id": seller.agent_id,
                "seller_url": seller.url,
                "domain": domain,
                "outcome": outcome,
                "reason": reason,
                "company_name": company_name,
            },
        )

    async def _apply_sgp_gate(self, sellers: list[AgentCard]) -> list[AgentCard]:
        """Filter discovered sellers by SGP IAB buyer-agent approval.

        Only called when ``sgp_enforce`` is True. Decisions, all emitted
        as ``sgp.vendor_gate`` events with a truthful outcome + reason:

        - ``approved``: SGP verifies the seller's approval -> kept.
        - ``denied``: SGP says NOT approved -> excluded.
        - ``unknown_*``: seller not in the buyer's SGP portfolio ->
          per ``sgp_unknown_policy`` (block / warn / allow).
        - ``no_domain``: no domain derivable from the seller URL ->
          unverifiable -> excluded (fail closed for that seller).
        - ``check_failed``: the SGP lookup itself failed -> ALL sellers
          excluded (fail closed), reason carries the exception class and
          detail via ``_failure_reason`` -- never an empty string.
        - ``unconfigured``: enforcing with no SGP client at all (e.g.
          SGP_ENFORCE set without SGP_API_KEY) -> ALL sellers excluded.
          Enforcement without a way to verify must not book blind.

        Domains are normalized with ``SGPClient.normalize_domain`` (the
        static helper, so injected test doubles only need
        ``check_approvals``) and looked up in ONE batched call; the client
        chunks by 10 and caches per ``SGP_CACHE_TTL_SECONDS``.
        """
        if not sellers:
            return []

        if self._sgp_client is None:
            reason = (
                "SGP_ENFORCE is on but no SGP client is configured "
                "(SGP_API_KEY missing?): vendor approval is unverifiable, "
                "failing closed -- no sellers pass the vendor-approval gate"
            )
            logger.error(reason)
            for seller in sellers:
                await self._emit_sgp_gate(
                    seller, domain=None, outcome="unconfigured", reason=reason
                )
            return []

        # Derive one normalized domain per seller; sellers with no
        # derivable domain are unverifiable and excluded immediately.
        pairs: list[tuple[AgentCard, str]] = []
        for seller in sellers:
            domain = SGPClient.normalize_domain(seller.url)
            if not domain:
                reason = (
                    f"Cannot derive a domain from seller URL {seller.url!r}; "
                    f"vendor approval is unverifiable while SGP_ENFORCE is on, "
                    f"failing closed for this seller"
                )
                logger.warning("SGP gate excluding seller %s: %s", seller.agent_id, reason)
                await self._emit_sgp_gate(seller, domain=None, outcome="no_domain", reason=reason)
                continue
            pairs.append((seller, domain))

        if not pairs:
            return []

        try:
            approvals = await self._sgp_client.check_approvals(
                sorted({domain for _, domain in pairs})
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on ANY lookup failure
            reason = _failure_reason(exc, context="SGP approval check")
            logger.error(
                "SGP approval check failed while enforcing; failing closed for all %d sellers: %s",
                len(pairs),
                reason,
            )
            for seller, domain in pairs:
                await self._emit_sgp_gate(
                    seller, domain=domain, outcome="check_failed", reason=reason
                )
            return []

        kept: list[AgentCard] = []
        for seller, domain in pairs:
            record = approvals.get(domain)
            if record is None:
                if self._sgp_unknown_policy == "allow":
                    await self._emit_sgp_gate(
                        seller,
                        domain=domain,
                        outcome="unknown_allowed",
                        reason=(
                            f"Seller domain {domain} is not in the buyer's SGP "
                            f"portfolio; allowed by SGP_UNKNOWN_VENDOR_POLICY=allow"
                        ),
                    )
                    kept.append(seller)
                elif self._sgp_unknown_policy == "warn":
                    reason = (
                        f"Seller domain {domain} is not in the buyer's SGP "
                        f"portfolio; proceeding with warning per "
                        f"SGP_UNKNOWN_VENDOR_POLICY=warn"
                    )
                    logger.warning("SGP gate: %s", reason)
                    await self._emit_sgp_gate(
                        seller, domain=domain, outcome="unknown_warned", reason=reason
                    )
                    kept.append(seller)
                else:  # "block" (default)
                    reason = (
                        f"Seller domain {domain} is not in the buyer's SGP "
                        f"portfolio; excluded per SGP_UNKNOWN_VENDOR_POLICY=block. "
                        f"Onboard and approve the vendor in SGP to include it."
                    )
                    logger.warning("SGP gate excluding seller %s: %s", seller.agent_id, reason)
                    await self._emit_sgp_gate(
                        seller, domain=domain, outcome="unknown_blocked", reason=reason
                    )
                continue

            if record.iab_buyer_agent_approval:
                await self._emit_sgp_gate(
                    seller,
                    domain=domain,
                    outcome="approved",
                    company_name=record.company_name or None,
                )
                kept.append(seller)
            else:
                reason = (
                    f"Seller domain {domain} "
                    f"({record.company_name or 'unnamed vendor'}) is NOT "
                    f"approved for IAB buyer-agent transactions on the "
                    f"buyer's SGP tenant; excluded from booking"
                )
                logger.warning("SGP gate excluding seller %s: %s", seller.agent_id, reason)
                await self._emit_sgp_gate(
                    seller,
                    domain=domain,
                    outcome="denied",
                    reason=reason,
                    company_name=record.company_name or None,
                )

        logger.info(
            "SGP vendor-approval gate: %d of %d sellers passed",
            len(kept),
            len(sellers),
        )
        return kept

    # ------------------------------------------------------------------
    # Stage 1.5: Cross-seller product resolution
    # ------------------------------------------------------------------

    async def _fetch_seller_catalog(
        self, catalog_client: Any
    ) -> tuple[list[Any], list[dict[str, Any]]]:
        """Fetch one seller's catalog, tolerantly when the client supports it.

        Clients exposing ``list_products_tolerant`` (the real
        ``OpenDirectClient``) parse PER-PRODUCT and return
        ``(valid_products, rejects)`` -- one invalid catalog item must
        never fail the whole fetch. Anything else (test
        fakes, alternative clients) falls back to the strict
        ``list_products`` with no rejects. The result shape is checked
        rather than trusted so auto-mocking fakes cannot masquerade as
        tolerant clients.
        """
        lister = getattr(catalog_client, "list_products_tolerant", None)
        if callable(lister):
            result = await asyncio.wait_for(lister(top=500), timeout=self._quote_timeout)
            if (
                isinstance(result, tuple)
                and len(result) == 2
                and isinstance(result[0], list)
                and isinstance(result[1], list)
            ):
                return result[0], result[1]
        products = await asyncio.wait_for(
            catalog_client.list_products(top=500),
            timeout=self._quote_timeout,
        )
        return list(products), []

    @staticmethod
    def _describe_invalid_products(invalid_products: list[dict[str, Any]]) -> str:
        """One-line, attributable summary of catalog reject records."""
        return "; ".join(
            f"{p.get('product_id') or p.get('name') or '<unidentified>'} ({p.get('reason')})"
            for p in invalid_products
        )

    async def _resolve_product_for_seller(
        self,
        seller: AgentCard,
        deal_params: DealParams,
    ) -> tuple[str | None, str, str | None, list[dict[str, Any]]]:
        """Resolve the recommended product onto ONE seller's catalog (id only).

        See ``_resolve_catalog_product``; this returns the product's id in
        place of the product.
        """
        product, outcome, error, invalid = await self._resolve_catalog_product(seller, deal_params)
        return (product.id if product is not None else None), outcome, error, invalid

    async def _resolve_catalog_product(
        self,
        seller: AgentCard,
        deal_params: DealParams,
    ) -> tuple[Any | None, str, str | None, list[dict[str, Any]]]:
        """Resolve the recommended product onto ONE seller's own catalog.

        Invariant enforced: a product ID is only ever sent to the seller
        it came from. The recommended ``deal_params.product_id`` was read
        from a single research catalog (one seller in the rig), so before
        quoting any seller the orchestrator re-resolves an equivalent
        product against THAT seller's catalog:

        1. ``exact_id`` -- the seller's catalog contains the recommended
           ID (this is the seller the recommendation came from).
        2. ``name_match`` -- a product with the same name
           (case-insensitive) exists; deterministic tie-break by id.
        3. ``channel_match`` -- products whose declared ``ad_formats``
           normalize onto the campaign's channel (undeclared formats stay
           eligible). Deterministic pick: cheapest
           declared base_price first (unpriced last), tie-break by id.
        4. No candidates -> ``unresolved``: the seller is skipped with a
           clear per-seller error instead of receiving a foreign ID that
           would 404 as ``product_not_found``.

        The catalog is parsed tolerantly: individually
        invalid products are SKIPPED with a logged warning and surfaced as
        reject records, and the tiers operate on the valid subset. A
        catalog whose EVERY product is invalid resolves to a clear
        ``catalog_error`` carrying the per-product reasons.

        Returns:
            (resolved_product, outcome, error, invalid_products).
            ``resolved_product`` is None when the seller must be
            skipped; ``error`` then holds a ``product_not_resolvable: ...``
            message for the SellerQuoteResult. ``outcome`` is one of
            "exact_id" / "name_match" / "channel_match" / "unresolved" /
            "catalog_error". ``invalid_products`` lists one
            ``{"product_id", "name", "reason"}`` record per catalog item
            that failed validation (empty on clean catalogs).
        """
        assert self._catalog_client_factory is not None  # narrowed by _request_one
        try:
            catalog_client = self._catalog_client_factory(seller.url)
            products, invalid_products = await self._fetch_seller_catalog(catalog_client)
        except Exception as exc:  # noqa: BLE001 - per-seller isolation; skip honestly
            logger.warning(
                "Catalog fetch failed for seller %s (%s): %s",
                seller.agent_id,
                seller.url,
                exc,
            )
            return (
                None,
                "catalog_error",
                f"product_not_resolvable: catalog fetch failed for seller {seller.agent_id}: {exc}",
                [],
            )

        if invalid_products:
            # Surface the drops loudly: which products, and why. Silent
            # per-product drops would hide seller-catalog conformance bugs.
            logger.warning(
                "Seller %s catalog contained %d invalid product(s), skipped during resolution: %s",
                seller.agent_id,
                len(invalid_products),
                self._describe_invalid_products(invalid_products),
            )

        if not products and invalid_products:
            # The ENTIRE catalog failed validation -- a clear catalog-level
            # outcome carrying the reasons, not a bare "unresolved".
            return (
                None,
                "catalog_error",
                f"product_not_resolvable: all {len(invalid_products)} products in "
                f"seller {seller.agent_id}'s catalog failed validation: "
                f"{self._describe_invalid_products(invalid_products)}",
                invalid_products,
            )

        # Tier 1: the recommended ID is native to this seller's catalog.
        # Surrounding spaces (an LLM artefact) are ignored; case is not:
        # a "PROD-A" isn't "prod-a", and resolves as a substitute.
        wanted_id = deal_params.product_id.strip()
        for product in products:
            if product.id == wanted_id:
                return product, "exact_id", None, invalid_products

        # Tier 2: equivalent product by name (case-insensitive exact).
        if deal_params.product_name:
            wanted = deal_params.product_name.strip().casefold()
            named = sorted(
                (p for p in products if p.name and p.name.strip().casefold() == wanted),
                key=lambda p: p.id or "",
            )
            if named:
                return named[0], "name_match", None, invalid_products

        # Tier 3: equivalent product by channel/ad-format. Both sides are
        # normalized through the shared alias table so the buyer's channel
        # vocabulary reconciles with seller format declarations; products
        # with EMPTY/absent ad_formats are "undeclared -- do not exclude"
        # (undeclared-means-eligible semantics, mirroring the catalog filter).
        from ..clients.opendirect_client import _normalize_ad_format

        requested = _normalize_ad_format(deal_params.channel or deal_params.media_type)
        candidates = []
        for product in products:
            formats = (product.ext or {}).get("ad_formats") or []
            if not formats or requested in {_normalize_ad_format(f) for f in formats}:
                candidates.append(product)
        if candidates:
            # Deterministic, buyer-favorable pick: cheapest declared price
            # first (unpriced/on-request products sort last), then by id.
            candidates.sort(key=lambda p: (p.base_price <= 0, p.base_price, p.id or ""))
            return candidates[0], "channel_match", None, invalid_products

        return (
            None,
            "unresolved",
            f"product_not_resolvable: no equivalent of product "
            f"{deal_params.product_id!r} in seller {seller.agent_id}'s catalog "
            f"(name={deal_params.product_name!r}, channel={requested!r})",
            invalid_products,
        )

    # ------------------------------------------------------------------
    # Stage 2: Request quotes in parallel
    # ------------------------------------------------------------------

    async def _guard_target_overpay(
        self,
        client: Any,
        quote_request: QuoteRequest,
        quote: QuoteResponse,
        seller_id: str,
    ) -> QuoteResponse:
        """Never pay the buyer's target when the seller's own price is lower.

        A seller may adopt an "acceptable" ``target_cpm`` as the quoted
        price even when its own tier price is lower (seller-agent
        ``quote_service``), so a target above the tier price makes the buyer
        overpay. When the quote comes back AT the target, re-quote without
        it and keep the cheaper quote. A failed re-quote keeps the original.
        """
        target = quote_request.target_cpm
        quoted = quote.pricing.final_cpm
        if target is None or quoted is None:
            return quote
        quoted_money, target_money = _money_from_float(quoted), _money_from_float(target)
        if (
            quoted_money is None
            or target_money is None
            or quoted_money.amount_micros != target_money.amount_micros
        ):
            return quote
        try:
            untargeted = await asyncio.wait_for(
                client.request_quote(quote_request.model_copy(update={"target_cpm": None})),
                timeout=self._quote_timeout,
            )
        except Exception as exc:  # noqa: BLE001 - the targeted quote stands
            logger.info(
                "Seller %s: untargeted re-quote failed (%s); keeping %.2f",
                seller_id,
                exc,
                quoted,
            )
            return quote
        own_price = untargeted.pricing.final_cpm
        if own_price is not None and own_price < quoted:
            logger.info(
                "Seller %s quoted the buyer's target %.2f but its own price is %.2f; "
                "using the lower quote %s",
                seller_id,
                quoted,
                own_price,
                untargeted.quote_id,
            )
            return untargeted
        return quote

    async def _quote_pg_once(
        self,
        client: Any,
        quote_request: QuoteRequest,
        product: Any | None,
    ) -> QuoteResponse:
        """Send ONE PG quote: with the target only if it can lower the price.

        A PG quote reserves the seller's capacity (seller-agent#159), so a
        second PG quote for the same volume holds it twice and can be refused
        for capacity (``insufficient_avails`` / ``pg_hold_limit_exceeded``).
        So PG sends exactly one quote, and the seller's catalog decides
        whether it carries the target:

        - **Target at or above the product's list price** (catalog
          ``base_price``): the seller can't use it to lower its price, only
          to raise it, so the quote is sent without it.
        - **Target below list, or no list price known** (no catalog entry,
          unpriced product): the quote carries the target, as before, so a
          target the seller accepts still lowers the price.

        What's left: a target between the buyer's tier price and list can
        still be adopted above the tier price; that overpay is at most the
        tier discount.
        """
        list_price = getattr(product, "base_price", None) if product is not None else None
        list_money = _money_from_float(list_price) if list_price and list_price > 0 else None
        target_money = _money_from_float(quote_request.target_cpm)
        if (
            list_money is not None
            and target_money is not None
            and target_money.amount_micros >= list_money.amount_micros
        ):
            quote_request = quote_request.model_copy(update={"target_cpm": None})
        return await asyncio.wait_for(
            client.request_quote(quote_request), timeout=self._quote_timeout
        )

    async def request_quotes_parallel(
        self,
        sellers: list[AgentCard],
        deal_params: DealParams,
    ) -> list[SellerQuoteResult]:
        """Send quote requests to multiple sellers concurrently.

        Creates a DealsClient for each seller via the factory, sends
        a QuoteRequest, and collects results.  Sellers that fail or
        time out are recorded as errors rather than crashing the flow.

        Args:
            sellers: List of seller AgentCards to request quotes from.
            deal_params: Parameters for the quote request.

        Returns:
            List of SellerQuoteResult (one per seller, success or failure).
        """
        if not sellers:
            return []

        async def _request_one(seller: AgentCard) -> SellerQuoteResult:
            """Request a single quote from one seller."""
            seller_url = seller.url

            # Cross-seller product identity: resolve the
            # recommended product onto THIS seller's catalog before quoting.
            # Without a catalog client factory, legacy passthrough applies.
            product_id = deal_params.product_id
            resolved_for_seller: str | None = None
            resolution_outcome: str | None = None
            resolved_product: Any | None = None
            if self._catalog_client_factory is not None:
                (
                    resolved_product,
                    outcome,
                    resolve_error,
                    invalid_products,
                ) = await self._resolve_catalog_product(seller, deal_params)
                resolved_id = resolved_product.id if resolved_product is not None else None
                await self._emit(
                    EventType.PRODUCT_RESOLUTION,
                    payload={
                        "seller_id": seller.agent_id,
                        "seller_url": seller_url,
                        "requested_product_id": deal_params.product_id,
                        "resolved_product_id": resolved_id,
                        "outcome": outcome,
                        "error": resolve_error,
                        # Per-product catalog rejects: count +
                        # details so drops are observable, never silent.
                        "invalid_products": len(invalid_products),
                        "invalid_product_details": invalid_products,
                    },
                )
                if resolved_id is None:
                    # Graceful per-seller skip: a clear, attributable error
                    # instead of a seller-side 404 product_not_found.
                    logger.info("Skipping seller %s: %s", seller.agent_id, resolve_error)
                    return SellerQuoteResult(
                        seller_id=seller.agent_id,
                        seller_url=seller_url,
                        quote=None,
                        deal_type=deal_params.deal_type,
                        error=resolve_error,
                    )
                if resolved_id != deal_params.product_id:
                    logger.info(
                        "Resolved product %s -> %s for seller %s (%s)",
                        deal_params.product_id,
                        resolved_id,
                        seller.agent_id,
                        outcome,
                    )
                product_id = resolved_id
                resolved_for_seller = resolved_id
                resolution_outcome = outcome

            # The seller's catalog says what the product is sold as: quote it
            # with that media type, and never quote linear TV as digital CPM.
            media_type, media_error = _product_media_type(resolved_product, deal_params)
            # The brief's deal-type preference, against what THIS seller's
            # product is sold as: never quote a type the product isn't sold as.
            deal_type, deal_type_error = _choose_deal_type(deal_params, resolved_product)
            skip_error = None
            if media_type is None:
                skip_error = media_error
            elif deal_type is None:
                skip_error = deal_type_error
            if skip_error is not None:
                logger.info("Skipping seller %s: %s", seller.agent_id, skip_error)
                return SellerQuoteResult(
                    seller_id=seller.agent_id,
                    seller_url=seller_url,
                    quote=None,
                    deal_type=deal_params.deal_type,
                    error=skip_error,
                )

            try:
                client = self._client_for_booking(seller_url)

                quote_request = QuoteRequest(
                    product_id=product_id,
                    deal_type=deal_type,
                    impressions=deal_params.impressions,
                    flight_start=deal_params.flight_start,
                    flight_end=deal_params.flight_end,
                    target_cpm=deal_params.target_cpm,
                    currency=deal_params.currency,
                    media_type=media_type,
                    audience_plan=deal_params.audience_plan,
                )

                if quote_request.target_cpm is not None and (
                    (quote_request.deal_type or "").upper() == "PG"
                ):
                    quote = await self._quote_pg_once(client, quote_request, resolved_product)
                else:
                    # Apply timeout
                    quote = await asyncio.wait_for(
                        client.request_quote(quote_request),
                        timeout=self._quote_timeout,
                    )
                    quote = await self._guard_target_overpay(
                        client, quote_request, quote, seller.agent_id
                    )

                cpm_display = (
                    f"{quote.pricing.final_cpm:.2f}"
                    if quote.pricing.final_cpm is not None
                    else "unavailable"
                )  # noqa: E501
                logger.info(
                    "Received quote %s from seller %s (CPM: %s)",
                    quote.quote_id,
                    seller.agent_id,
                    cpm_display,
                )

                if quote.pricing.currency != deal_params.currency:
                    return SellerQuoteResult(
                        seller_id=seller.agent_id,
                        seller_url=seller_url,
                        quote=None,
                        deal_type=deal_type,
                        error=_currency_mismatch(quote.pricing.currency, deal_params.currency),
                    )

                return SellerQuoteResult(
                    seller_id=seller.agent_id,
                    seller_url=seller_url,
                    quote=quote,
                    deal_type=deal_type,
                    error=None,
                    requested_product_id=resolved_for_seller,
                    resolution_outcome=resolution_outcome,
                )

            except TimeoutError:
                msg = f"Quote request timed out after {self._quote_timeout}s"
                logger.warning("Seller %s timed out on quote request", seller.agent_id)
                return SellerQuoteResult(
                    seller_id=seller.agent_id,
                    seller_url=seller_url,
                    quote=None,
                    deal_type=deal_type,
                    error=msg,
                )
            except Exception as exc:  # noqa: BLE001 - per-seller isolation; one failure must not block others
                msg = f"Quote request failed: {exc}"
                logger.warning(
                    "Seller %s quote request failed: %s",
                    seller.agent_id,
                    exc,
                )
                return SellerQuoteResult(
                    seller_id=seller.agent_id,
                    seller_url=seller_url,
                    quote=None,
                    deal_type=deal_type,
                    error=msg,
                )

        # Fire all quote requests concurrently
        results = await asyncio.gather(
            *[_request_one(seller) for seller in sellers],
            return_exceptions=False,
        )

        # Emit events for collected quotes
        successful = [r for r in results if r.quote is not None]
        failed = [r for r in results if r.error is not None]

        await self._emit(
            EventType.QUOTE_RECEIVED,
            payload={
                "quotes_received": len(successful),
                "quotes_failed": len(failed),
                "seller_ids_success": [r.seller_id for r in successful],
                "seller_ids_failed": [r.seller_id for r in failed],
            },
        )

        logger.info(
            "Parallel quote collection complete: %d received, %d failed",
            len(successful),
            len(failed),
        )
        return list(results)

    # ------------------------------------------------------------------
    # Stage 3: Evaluate and rank quotes
    # ------------------------------------------------------------------

    async def evaluate_and_rank(
        self,
        quote_results: list[SellerQuoteResult],
        max_cpm: float | None = None,
    ) -> list[NormalizedQuote]:
        """Normalize and rank collected quotes.

        Filters out failed quotes, applies the QuoteNormalizer for
        cross-seller comparison, and optionally filters by max CPM.

        Args:
            quote_results: Raw results from request_quotes_parallel.
            max_cpm: Optional maximum effective CPM to filter by.

        Returns:
            List of NormalizedQuote sorted by score descending
            (best quote first).
        """
        # Filter to successful quotes only
        valid_results = [r for r in quote_results if r.quote is not None]

        if not valid_results:
            return []

        # Build (QuoteResponse, deal_type) tuples for the normalizer
        quote_tuples: list[tuple[QuoteResponse, str]] = [
            (r.quote, r.deal_type) for r in valid_results
        ]

        # Normalize and rank
        ranked = self._normalizer.compare_quotes(quote_tuples)

        # Apply max CPM filter (skip unpriced quotes — they have effective_cpm=None)
        if max_cpm is not None:
            ranked = [
                nq for nq in ranked if nq.effective_cpm is not None and nq.effective_cpm <= max_cpm
            ]

        logger.info(
            "Evaluated %d quotes, %d passed filters",
            len(valid_results),
            len(ranked),
        )
        return ranked

    # ------------------------------------------------------------------
    # Stage 3.5: Negotiate above-ceiling quotes within the band
    # ------------------------------------------------------------------

    def _get_negotiation_client(self, seller_url: str | None = None) -> Any:
        """Return the negotiation client for *seller_url*.

        An injected ``negotiation_client`` is returned as-is. Otherwise a
        client is built per seller with that seller's stored API key (the
        same ``ApiKeyStore`` lookup ``_client_for_booking`` uses), so the
        proposal open and every negotiation message carry the buyer's
        credential: the seller prices the negotiation at the key's tier and
        ties it to the buyer that owns the quote.

        The default client is bounded by the DEDICATED negotiation timeout
        (``NegotiationConfig.timeout_seconds``), NOT the quote timeout:
        quotes come from a deterministic engine, while a seller may answer
        the proposal open with a synchronous LLM crew measured at ~646 s
        live.
        """
        if self._negotiation_client is not None:
            return self._negotiation_client

        from ..negotiation.client import NegotiationClient

        api_key = self._key_store.get_key(seller_url) if seller_url else None
        if seller_url and api_key is None:
            logger.info(
                "No stored API key for seller %s; negotiating without a "
                "credential. If the seller requires one, this will surface "
                "as a 401 from the seller.",
                seller_url,
            )
        return NegotiationClient(
            timeout=self._negotiation_config.timeout_seconds,
            api_key=api_key,
        )

    async def negotiate_above_ceiling(
        self,
        quote_results: list[SellerQuoteResult],
        deal_params: DealParams,
        max_cpm: float,
    ) -> tuple[list[SellerQuoteResult], list[dict[str, Any]]]:
        """Attempt negotiation for quotes above the ceiling but within band.

        For each successful quote whose effective CPM lands in
        ``(max_cpm, max_cpm * band]``, run the deterministic negotiation
        policy (`_negotiate_quote`). Quotes at/below the ceiling and
        quotes beyond the band are untouched (the latter are discarded by
        the ranking filter exactly as before).

        Returns:
            (new_quote_results, negotiation_records): one bookable result
            per successful negotiation -- the original quote re-priced at
            the agreed CPM (or, in legacy re-quote mode, a fresh re-quote
            at that price) -- plus one record per attempt for
            observability.
        """
        band_limit = max_cpm * self._negotiation_config.band
        new_results: list[SellerQuoteResult] = []
        records: list[dict[str, Any]] = []

        for result in quote_results:
            if result.quote is None:
                continue
            nq = self._normalizer.normalize_quote(result.quote, result.deal_type)
            cpm = nq.effective_cpm
            if cpm is None or cpm <= max_cpm or cpm > band_limit:
                continue
            if _is_unapproved_substitute(result, deal_params):
                # It won't be booked without approval, so don't open a
                # proposal the seller may accept (or queue for its
                # operator) for a product the buyer never approved.
                logger.info(
                    "Not negotiating quote %s from seller %s: substitute product %s, "
                    "not the approved %s",
                    result.quote.quote_id,
                    result.seller_id,
                    result.requested_product_id,
                    deal_params.product_id,
                )
                continue

            negotiated, record = await self._negotiate_quote(
                seller_url=result.seller_url,
                seller_id=result.seller_id,
                quote=result.quote,
                quote_cpm=cpm,
                # Negotiate (and re-quote) the deal type this seller was quoted.
                deal_params=dataclasses.replace(deal_params, deal_type=result.deal_type),
                max_cpm=max_cpm,
                requested_product_id=result.requested_product_id,
                resolution_outcome=result.resolution_outcome,
            )
            records.append(record)
            if negotiated is not None:
                new_results.append(negotiated)

        return new_results, records

    async def _negotiate_quote(
        self,
        *,
        seller_url: str,
        seller_id: str,
        quote: QuoteResponse,
        quote_cpm: float,
        deal_params: DealParams,
        max_cpm: float,
        requested_product_id: str | None = None,
        resolution_outcome: str | None = None,
    ) -> tuple[SellerQuoteResult | None, dict[str, Any]]:
        """Deterministically negotiate one above-ceiling quote.

        Policy (no LLM in the loop; mirrors the reference SDK's
        ReferenceBuyer band pattern, iab-agentic-primitives 981b19d):

        1. Open a proposal at the buyer's target CPM, clamped to never
           exceed ``max_cpm``. The seller's proposal response is round 1
           (its ``counter_terms.proposed_price`` is the seller's first
           counter). The proposal-led open is required by the seller's
           contract: its negotiation surface rejects quote-led opens.
        2. Hold the standing offer while evaluating seller counters via
           ``POST /api/v1/negotiations/messages``; accept the FIRST
           seller price <= ``max_cpm``; walk after
           ``NegotiationConfig.max_rounds`` seller responses, on a
           terminal reject, or when the seller's final offer stays above
           the ceiling.
        3. On agreement at price P (always <= ``max_cpm``), make P the
           price of the quote that gets booked. Which quote that is depends
           on ``NegotiationConfig.requote_after_agreement``:

           Re-quote mode (default True): re-request a quote with
           ``target_cpm=P`` and book that fresh quote, which must clear
           TWO independent guards before it enters the ranked list:
           <= ``max_cpm`` (never book above the ceiling) and ``final_cpm``
           EQUAL to P as integer micros (never book a price we did not
           agree to). See ``_requote_at_agreed_price``.

           Book-original mode (False): book the ORIGINAL quote. Every
           negotiation message carried this quote's id, so a seller that
           indexes the accepted negotiation by quote strikes P at booking,
           not the quoted price (seller-agent ``deal_service.book_deal``).
           Locally the quote is re-priced to P so ranking, the ceiling
           filter and budget accounting all see the price that should be
           struck. Because the seller may NOT have indexed it (seller
           ``main`` only indexes negotiations that went through a counter),
           ``select_and_book`` checks the struck ``final_cpm`` against P
           after booking and flags a mismatch (``booked_price_mismatch``).

        Returns:
            (negotiated_result, record). ``negotiated_result`` is a
            SellerQuoteResult wrapping the bookable at-agreed-price quote,
            or None when the buyer walked (the original quote stays
            discarded by the ceiling filter).
        """
        from ..negotiation.models import NegotiationSession

        config = self._negotiation_config
        target = deal_params.target_cpm
        # Never open above the ceiling: a misconfigured target is clamped.
        open_price = min(target, max_cpm) if target is not None else max_cpm

        # Cross-seller product identity: negotiate and
        # re-quote the product the SELLER quoted, never the campaign's
        # original recommendation ID -- which may belong to a different
        # seller's catalog when resolution substituted an equivalent.
        product_id = quote.product.product_id

        record: dict[str, Any] = {
            "seller_id": seller_id,
            "quote_id": quote.quote_id,
            "product_id": product_id,
            "quote_cpm": quote_cpm,
            "max_cpm": max_cpm,
            "open_cpm": open_price,
            "outcome": "walked_away",
            "agreed_cpm": None,
            "rounds": [],
            "requoted_quote_id": None,
        }

        await self._emit(
            EventType.NEGOTIATION_STARTED,
            payload={
                "seller_id": seller_id,
                "quote_id": quote.quote_id,
                "product_id": product_id,
                "quote_cpm": quote_cpm,
                "max_cpm": max_cpm,
                "band_limit": max_cpm * config.band,
                "open_cpm": open_price,
            },
        )

        client = self._get_negotiation_client(seller_url)

        # ---- Round 1: proposal-led open at the buyer's target ----
        try:
            proposal = await client.submit_proposal(
                seller_url=seller_url,
                product_id=product_id,
                deal_type=deal_params.deal_type,
                price=open_price,
                impressions=deal_params.impressions,
                start_date=deal_params.flight_start,
                end_date=deal_params.flight_end,
                # Name the quote on the OPENING call too: an outright accept
                # has no later message to carry it, and a seller that indexes
                # accepted proposals by quote (seller-agent #199) needs it to
                # strike the accepted price when this quote is booked.
                quote_id=quote.quote_id,
            )
        except Exception as exc:  # noqa: BLE001 - negotiation is best-effort; walk honestly
            reason = _failure_reason(
                exc,
                timeout=config.timeout_seconds,
                context=f"POST {seller_url}/proposals",
            )
            logger.warning(
                "Negotiation unavailable for quote %s (seller %s): %s",
                quote.quote_id,
                seller_id,
                reason,
            )
            record["outcome"] = "unavailable"
            record["error"] = reason
            await self._emit_negotiation_concluded(record)
            return None, record

        proposal = proposal or {}
        proposal_id = str(proposal.get("proposal_id") or f"prop-{quote.quote_id}")
        recommendation = proposal.get("recommendation")
        counter_terms = proposal.get("counter_terms") or {}
        raw_price = counter_terms.get("proposed_price")
        seller_price = float(raw_price) if raw_price is not None else None
        rounds_used = 1

        await self._record_negotiation_round(
            record, rounds_used, open_price, seller_price, str(recommendation)
        )

        session = NegotiationSession(
            proposal_id=proposal_id,
            seller_url=seller_url,
            negotiation_id=str(counter_terms.get("negotiation_id") or proposal_id),
            current_seller_price=seller_price if seller_price is not None else 0.0,
            our_last_offer=open_price,
            # Correlation: every message of this negotiation carries the quote
            # it concerns, so the seller can resolve the agreed price from the
            # quote that gets booked. DealBookingRequest has no negotiation_id,
            # so the quote is the only correlation key the contract offers.
            quote_id=quote.quote_id,
            currency=deal_params.currency,
        )

        agreed: float | None = None
        terminal = False

        if recommendation == "accept":
            # Seller accepted the buyer's opening offer as-is.
            agreed = open_price
        elif seller_price is None:
            # No counter to evaluate: rejected outright, or the proposal
            # went to a pending/failed state the buyer cannot negotiate.
            record["outcome"] = "rejected" if recommendation == "reject" else "unavailable"
            record["error"] = (
                f"proposal response carried no counter price "
                f"(recommendation={recommendation!r}, status={proposal.get('status')!r})"
            )
            terminal = True
        elif seller_price <= max_cpm:
            # Accept the FIRST seller price at/below the ceiling.
            agreed = seller_price
            await self._best_effort(client.accept, session)

        # ---- Rounds 2..max: hold the standing offer, seller concedes ----
        while agreed is None and not terminal and rounds_used < config.max_rounds:
            try:
                round_result = await client.counter_offer(session, open_price)
            except Exception as exc:  # noqa: BLE001 - seller surface failed; walk honestly
                reason = _failure_reason(
                    exc,
                    timeout=config.timeout_seconds,
                    context=f"POST {seller_url}/api/v1/negotiations/messages",
                )
                logger.warning(
                    "Negotiation round failed for proposal %s (seller %s): %s",
                    proposal_id,
                    seller_id,
                    reason,
                )
                record["outcome"] = "unavailable"
                record["error"] = reason
                terminal = True
                break

            rounds_used += 1
            action = getattr(round_result, "action", "counter")
            raw = getattr(round_result, "seller_price", None)
            price = float(raw) if raw is not None else None
            await self._record_negotiation_round(
                record, rounds_used, open_price, price, str(action)
            )

            round_currency = getattr(round_result, "currency", None)
            if round_currency and round_currency != deal_params.currency:
                record["outcome"] = "currency_mismatch"
                record["error"] = _currency_mismatch(round_currency, deal_params.currency)
                break

            if action == "accept":
                # Seller accepted our standing offer. Guard the invariant
                # anyway: never treat an above-ceiling echo as agreement.
                if price is not None and price <= max_cpm:
                    agreed = price
                else:
                    await self._best_effort(client.decline, session)
                    terminal = True
                break

            if price is not None and price <= max_cpm:
                agreed = price
                await self._best_effort(client.accept, session)
                break

            if action == "reject":
                record["outcome"] = "rejected"
                terminal = True
                break

            if action == "final_offer":
                # The seller's best -- and it's still above the ceiling.
                break

        if agreed is None or agreed > max_cpm:
            # Honest walk: close an abandoned-active negotiation with a
            # recorded reject so the seller isn't left hanging.
            if not terminal:
                await self._best_effort(client.decline, session)
            await self._emit_negotiation_concluded(record)
            return None, record

        record["agreed_cpm"] = agreed

        if config.requote_after_agreement:
            return await self._requote_at_agreed_price(
                seller_url=seller_url,
                seller_id=seller_id,
                product_id=product_id,
                deal_params=deal_params,
                agreed=agreed,
                max_cpm=max_cpm,
                quote_cpm=quote_cpm,
                record=record,
                requested_product_id=requested_product_id,
                resolution_outcome=resolution_outcome,
            )

        # ---- Book the ORIGINAL quote; the seller strikes the agreed price ----
        # A seller that indexes the accepted negotiation by quote honors it at
        # booking: booking ``quote_id`` strikes the AGREED price, not the quoted
        # one. So the bookable quote is the original one, re-priced locally to
        # the agreed CPM so ranking, the ceiling filter and budget accounting
        # all see the price that should be struck. Re-quoting at
        # ``target_cpm=agreed`` (the default mode above) stops working once the
        # seller prices from its rate card and ignores ``target_cpm``.
        #
        # ``agreed <= max_cpm`` is guaranteed by the walk guard above, so the
        # re-priced quote always clears the ceiling filter; the budget gates in
        # select_and_book remain the final arbiter. What the seller actually
        # strikes is checked there too, after booking (``booked_price_mismatch``).
        negotiated_quote = quote.model_copy(
            update={"pricing": quote.pricing.model_copy(update={"final_cpm": agreed})}
        )

        record["outcome"] = "accepted"
        await self._emit_negotiation_concluded(record)

        logger.info(
            "Negotiation succeeded with seller %s: %.2f -> %.2f (ceiling %.2f); "
            "booking quote %s at the agreed price",
            seller_id,
            quote_cpm,
            agreed,
            max_cpm,
            quote.quote_id,
        )
        return (
            SellerQuoteResult(
                seller_id=seller_id,
                seller_url=seller_url,
                quote=negotiated_quote,
                deal_type=deal_params.deal_type,
                error=None,
                # Same quote, same product: keep the resolution fields so the
                # substitute check still sees them on the re-priced entry.
                requested_product_id=requested_product_id,
                resolution_outcome=resolution_outcome,
            ),
            record,
        )

    async def _requote_at_agreed_price(
        self,
        *,
        seller_url: str,
        seller_id: str,
        product_id: str,
        deal_params: DealParams,
        agreed: float,
        max_cpm: float,
        quote_cpm: float,
        record: dict[str, Any],
        requested_product_id: str | None = None,
        resolution_outcome: str | None = None,
    ) -> tuple[SellerQuoteResult | None, dict[str, Any]]:
        """Re-quote post-agreement path: re-quote at the agreed price and book that.

        The default mode (``NegotiationConfig.requote_after_agreement``), and
        the only safe one against a seller that may not honor an accepted
        negotiation when the original quote is booked. The fresh quote must
        clear the ceiling AND equal the agreed price as integer micros before
        it may enter the ranked list; otherwise nothing is booked.
        """
        # ---- Re-quote at the agreed price; booking uses the fresh quote ----
        try:
            deals_client = self._client_for_booking(seller_url)
            requote = await asyncio.wait_for(
                deals_client.request_quote(
                    QuoteRequest(
                        product_id=product_id,
                        deal_type=deal_params.deal_type,
                        impressions=deal_params.impressions,
                        flight_start=deal_params.flight_start,
                        flight_end=deal_params.flight_end,
                        target_cpm=agreed,
                        currency=deal_params.currency,
                        media_type=deal_params.media_type,
                        audience_plan=deal_params.audience_plan,
                    )
                ),
                timeout=self._quote_timeout,
            )
        except Exception as exc:  # noqa: BLE001 - re-quote failed; walk honestly
            reason = _failure_reason(
                exc,
                timeout=self._quote_timeout,
                context=f"post-negotiation re-quote {seller_url}",
            )
            logger.warning("Post-negotiation re-quote failed for seller %s: %s", seller_id, reason)
            record["outcome"] = "requote_failed"
            record["error"] = reason
            await self._emit_negotiation_concluded(record)
            return None, record

        if requote is not None and requote.pricing.currency != deal_params.currency:
            record["outcome"] = "requote_currency_mismatch"
            record["error"] = _currency_mismatch(requote.pricing.currency, deal_params.currency)
            await self._emit_negotiation_concluded(record)
            return None, record

        final_cpm = requote.pricing.final_cpm if requote is not None else None
        if final_cpm is None or final_cpm > max_cpm:
            # Money invariant: NEVER book above the ceiling, even if the
            # seller reneges on the agreed price at re-quote time.
            logger.warning(
                "Re-quote from seller %s came back at %s, above ceiling %.2f; "
                "refusing to book (negotiated %.2f)",
                seller_id,
                f"{final_cpm:.2f}" if final_cpm is not None else "unpriced",
                max_cpm,
                agreed,
            )
            record["outcome"] = "requote_above_ceiling"
            await self._emit_negotiation_concluded(record)
            return None, record

        # Money invariant, INDEPENDENT of the ceiling check above: the bookable
        # quote must carry the price that was actually AGREED, not merely some
        # price under the buyer's ceiling. The ceiling test alone passes for any
        # price below the limit, including the seller's undiscounted list price,
        # so a dropped negotiation books silently and logs as a success. This is
        # the assertion that makes that class of defect loud.
        #
        # It is checked BEFORE the quote enters the ranked list -- i.e. before
        # the booking call -- so a mismatch refuses to book rather than
        # surfacing once the money is committed.
        #
        # The two guards are deliberately separate and separately reported. The
        # ceiling breach is checked first because it is the more severe and more
        # specific diagnosis ("the seller reneged and went above our limit"),
        # and because it also disposes of the unpriced (`final_cpm is None`)
        # case. Collapsing the two would lose that distinction; reordering them
        # would require handling the unpriced case here instead.
        #
        # The comparison is on integer micros, NOT on floats with a tolerance
        # window. Micros are the unit money is actually defined in on the wire
        # (the shared `Money`), so quantizing both sides and comparing integers
        # asks exactly the right question: "is this the same money?" There is no
        # chosen fudge factor to widen, and no band in which a real pricing
        # difference stays silent. It is also the only comparison that is robust
        # for the right reason: a bit-exact `!=` on floats happens to be correct
        # today only because both sides use the same two operations, and would
        # refuse a perfectly good booking if `agreed` ever carried more than six
        # decimal places, because the micros quantization then produces a real
        # ~1e-7 delta. Quantizing first absorbs that -- the only delta this path
        # can actually produce -- while still rejecting a difference of one
        # micro and upward.
        agreed_money = _money_from_float(agreed)
        final_money = _money_from_float(final_cpm)
        # Both inputs are non-None floats by the guards above, so neither
        # conversion can return None. The None arms are spelled out anyway so
        # the guard fails CLOSED rather than booking an unverifiable price.
        if (
            agreed_money is None
            or final_money is None
            or final_money.amount_micros != agreed_money.amount_micros
        ):
            logger.warning(
                "Re-quote from seller %s came back at %.2f but the negotiated "
                "price was %.2f; refusing to book a price we did not agree to "
                "(ceiling %.2f)",
                seller_id,
                final_cpm,
                agreed,
                max_cpm,
            )
            record["outcome"] = "requote_price_mismatch"
            record["error"] = (
                f"re-quote priced at {final_cpm:.2f} but the agreed price was "
                f"{agreed:.2f}; the negotiated price did not reach the bookable quote"
            )
            await self._emit_negotiation_concluded(record)
            return None, record

        record["outcome"] = "accepted"
        record["requoted_quote_id"] = requote.quote_id
        await self._emit_negotiation_concluded(record)

        logger.info(
            "Negotiation succeeded with seller %s: %.2f -> %.2f (ceiling %.2f), fresh quote %s",
            seller_id,
            quote_cpm,
            final_cpm,
            max_cpm,
            requote.quote_id,
        )
        return (
            SellerQuoteResult(
                seller_id=seller_id,
                seller_url=seller_url,
                quote=requote,
                deal_type=deal_params.deal_type,
                error=None,
                # The re-quote is for the product the original quote was
                # for: keep it, so the substitute check sees it too.
                requested_product_id=requested_product_id,
                resolution_outcome=resolution_outcome,
            ),
            record,
        )

    async def _record_negotiation_round(
        self,
        record: dict[str, Any],
        round_number: int,
        buyer_price: float,
        seller_price: float | None,
        action: str,
    ) -> None:
        """Append a round to the record and emit NEGOTIATION_ROUND."""
        entry = {
            "round": round_number,
            "buyer_price": buyer_price,
            "seller_price": seller_price,
            "action": action,
        }
        record["rounds"].append(entry)
        await self._emit(
            EventType.NEGOTIATION_ROUND,
            payload={
                "seller_id": record["seller_id"],
                "quote_id": record["quote_id"],
                **entry,
            },
        )

    async def _emit_negotiation_concluded(self, record: dict[str, Any]) -> None:
        """Emit NEGOTIATION_CONCLUDED for a finished attempt.

        ``reason`` carries the failure cause (exception class + detail,
        see ``_failure_reason``) for unavailable/failed attempts so the
        events surface says WHY a negotiation concluded without a
        deal; None on clean outcomes.
        """
        await self._emit(
            EventType.NEGOTIATION_CONCLUDED,
            payload={
                "seller_id": record["seller_id"],
                "quote_id": record["quote_id"],
                "outcome": record["outcome"],
                "agreed_cpm": record["agreed_cpm"],
                "rounds": len(record["rounds"]),
                "requoted_quote_id": record["requoted_quote_id"],
                "reason": record.get("error"),
            },
        )

    @staticmethod
    async def _best_effort(func: Callable[..., Any], *args: Any) -> None:
        """Await a terminal negotiation move, swallowing failures.

        Accept/decline messages are courtesy signals on the negotiation
        surface; the booking commit happens on the deals surface. A
        failure here must not abort the flow (today's real seller cannot
        even receive them for fresh negotiations -- see contract notes).
        """
        try:
            await func(*args)
        except Exception as exc:  # noqa: BLE001 - courtesy signal only
            logger.debug("Best-effort negotiation signal failed: %s", exc)

    # ------------------------------------------------------------------
    # Stage 4: Select and book deals
    # ------------------------------------------------------------------

    async def select_and_book(
        self,
        ranked_quotes: list[NormalizedQuote],
        budget: float,
        count: int,
        quote_seller_map: dict[str, str],
        audience_plan: AudiencePlan | None = None,
        audience_strictness: AudienceStrictness | None = None,
        agreed_cpms: dict[str, float] | None = None,
        max_cpm: float | None = None,
    ) -> DealSelection:
        """Select and book optimal deals from ranked quotes.

        Iterates through ranked quotes (best first), skipping any whose
        commitment exceeds the remaining budget, and books up to ``count``
        deals. The commitment is the larger of the quoted cost (CPM x
        impressions / 1000) and the minimum spend; a quote without a price
        or a volume can only be checked on its minimum spend.

        A quote listed in ``agreed_cpms`` was negotiated: after the seller
        books it, the struck ``final_cpm`` must equal the agreed price as
        integer micros (and stay at or below ``max_cpm`` when given). A
        deal that fails that check exists on the seller but is NOT a clean
        booking: it goes to ``failed_bookings`` as ``booked_price_mismatch``
        with the agreed and struck prices and the deal id, takes a deal
        slot, reserves its cost at the struck price (``reserved_spend``;
        ``over_budget`` is set when that exceeds the remaining budget the
        agreed commitment had cleared), and is left to the operator to
        reconcile.

        When `audience_plan` and a configured `capability_client` are both
        present, the orchestrator runs the §5.7 layer 1+2 pre-flight before
        each booking: discover capabilities, degrade the plan, and decide
        whether to skip the seller per `audience_strictness`. The §5.7
        layer-3 retry path remains in place to catch stale-cache cases.

        Args:
            ranked_quotes: Quotes sorted by score (best first), from
                evaluate_and_rank.
            budget: Total budget available for booking.
            count: Maximum number of deals to book.
            quote_seller_map: Mapping of quote_id to seller URL, needed
                to create the correct DealsClient for booking AND to
                pre-flight the seller's capability discovery.
            audience_plan: Optional typed audience plan to attach to each
                DealBookingRequest. Forwarded as deal-level targeting
                metadata so the seller can enforce audience targeting at
                impression-fulfillment time. See proposal §5.1 Step 1.
            audience_strictness: Optional per-role strictness policy from
                the campaign brief. When omitted, defaults are applied
                (primary=required, constraints=preferred, extensions=
                optional, agentic=optional) per proposal §5.7.
            agreed_cpms: quote_id -> CPM agreed in negotiation, for the
                quotes whose booking must strike exactly that price.
            max_cpm: The buyer's ceiling, used with ``agreed_cpms`` to flag
                a negotiated booking struck above it.

        Returns:
            DealSelection with booked deals, failures, and budget info.
        """
        # Default strictness if the caller didn't pass one. Matches
        # `AudienceStrictness()`'s pydantic defaults so unwired callers and
        # explicit-default callers behave identically.
        effective_strictness = audience_strictness or AudienceStrictness()
        booked_deals: list[DealResponse] = []
        failed_bookings: list[dict[str, Any]] = []
        incompatible_sellers: list[str] = []
        degradation_logs: dict[str, DegradationLog] = {}
        unconfirmed_bookings: list[dict[str, Any]] = []
        pending_approvals: list[dict[str, Any]] = []
        # Negotiated deals the seller struck at the wrong price. They exist,
        # so they take a slot, but they are reported, not booked.
        mispriced_bookings: list[dict[str, Any]] = []
        remaining_budget = budget
        total_spend = 0.0

        for nq in ranked_quotes:
            # A held, unconfirmed or mispriced booking may still become (or
            # already be) a deal, so each takes a slot.
            if (
                len(booked_deals)
                + len(pending_approvals)
                + len(unconfirmed_bookings)
                + len(mispriced_bookings)
                >= count
            ):
                break

            # Cost the deal (CPM x impressions / 1000), not just its minimum
            # spend: the budget is a hard bound on what is committed.
            # Currency: this compares the seller's CPM with the budget
            # directly, so both must be in the campaign currency (buyer-agent#172
            # requests quotes in it). A quote in another currency must be
            # converted, or refused, before this point.
            if nq.raw_cpm is not None and not (math.isfinite(nq.raw_cpm) and nq.raw_cpm >= 0):
                # A NaN CPM slips past the budget check (NaN > x is false)
                # and a negative one costs less than nothing: neither is a
                # price that can be checked, so refuse the quote.
                logger.warning("Skipping quote %s: invalid CPM %r", nq.quote_id, nq.raw_cpm)
                failed_bookings.append(
                    {
                        "quote_id": nq.quote_id,
                        "seller_id": nq.seller_id,
                        "error": f"invalid CPM {nq.raw_cpm!r}: the cost can't be checked",
                        "error_code": "invalid_price",
                    }
                )
                continue
            quoted_cost = _deal_cost(nq.raw_cpm, nq.impressions)
            if quoted_cost is None:
                # No volume (open-volume deal) or no price: only the minimum
                # spend can be checked, so the budget does not cap this deal.
                logger.warning(
                    "Quote %s has no %s; budget checks only its minimum spend %.2f",
                    nq.quote_id,
                    "CPM" if nq.raw_cpm is None else "impression volume",
                    nq.minimum_spend,
                )
            commitment = max(quoted_cost or 0.0, nq.minimum_spend)
            if commitment > remaining_budget + _BUDGET_EPSILON:
                logger.info(
                    "Skipping quote %s: cost %.2f exceeds remaining budget %.2f",
                    nq.quote_id,
                    commitment,
                    remaining_budget,
                )
                if quoted_cost is not None and quoted_cost >= nq.minimum_spend:
                    what = f"{nq.impressions:,} impressions at {nq.raw_cpm:,.2f} CPM"
                else:
                    what = "minimum spend"
                failed_bookings.append(
                    {
                        "quote_id": nq.quote_id,
                        "seller_id": nq.seller_id,
                        "error": (
                            f"cost {commitment:,.2f} ({what}) exceeds remaining budget "
                            f"{remaining_budget:,.2f}"
                        ),
                        "error_code": "budget_exceeded",
                    }
                )
                continue

            seller_url = quote_seller_map.get(nq.quote_id)
            if seller_url is None:
                logger.warning("No seller URL for quote %s, skipping", nq.quote_id)
                failed_bookings.append(
                    {
                        "quote_id": nq.quote_id,
                        "error": "No seller URL mapping found",
                    }
                )
                continue

            try:
                client = self._client_for_booking(seller_url)
                if self._capability_client is not None and audience_plan is not None:
                    deal, deg_log = await self._book_with_preflight_then_retry(
                        client=client,
                        quote_id=nq.quote_id,
                        seller_id=nq.seller_id,
                        seller_url=seller_url,
                        audience_plan=audience_plan,
                        audience_strictness=effective_strictness,
                    )
                else:
                    deal, deg_log = await self._book_with_audience_retry(
                        client=client,
                        quote_id=nq.quote_id,
                        seller_id=nq.seller_id,
                        audience_plan=audience_plan,
                    )

                agreed = (agreed_cpms or {}).get(nq.quote_id)
                mismatch = (
                    _booked_price_mismatch(agreed, deal, max_cpm) if agreed is not None else None
                )
                if mismatch is not None:
                    # The deal exists at the seller, at a price the buyer did
                    # not agree to. Not a clean booking: report it with both
                    # prices and the deal id, reserve its spend and slot, and
                    # leave reconciliation to the operator.
                    #
                    # Reserve what the deal actually costs: the struck CPM x
                    # the confirmed impressions (falling back to the quoted
                    # volume), floored at the minimum spend, as every clean
                    # branch reserves its commitment (buyer-agent#163). The
                    # agreed commitment was checked above but nothing was
                    # deducted for it, so this is the quote's only
                    # reservation and there is nothing to net off. An
                    # unpriced deal can't be costed: it reserves the
                    # commitment that was checked.
                    struck_cost = _deal_cost(
                        deal.pricing.final_cpm,
                        deal.terms.impressions or nq.impressions,
                    )
                    reserved = (
                        max(struck_cost, nq.minimum_spend)
                        if struck_cost is not None
                        else commitment
                    )
                    # The budget check cleared the AGREED commitment, not the
                    # struck cost, so the deal may have put the line over
                    # budget. It exists regardless: record it and flag it.
                    budget_before = remaining_budget
                    over_budget = reserved > budget_before + _BUDGET_EPSILON
                    remaining_budget -= reserved
                    entry = {
                        "quote_id": nq.quote_id,
                        "seller_id": nq.seller_id,
                        "seller_url": seller_url,
                        "deal_id": deal.deal_id,
                        "error_code": "booked_price_mismatch",
                        "agreed_cpm": agreed,
                        "struck_cpm": deal.pricing.final_cpm,
                        "max_cpm": max_cpm,
                        "reserved_spend": reserved,
                        "over_budget": over_budget,
                        "error": mismatch,
                    }
                    if deg_log:
                        degradation_logs[nq.quote_id] = deg_log
                    mispriced_bookings.append(entry)
                    failed_bookings.append(entry)
                    logger.warning(
                        "Deal %s from seller %s (quote %s) was struck at %s CPM, not the "
                        "negotiated %.2f: flagged as booked_price_mismatch, not counted as "
                        "booked; reserved %.2f (its cost at the struck price); the deal "
                        "exists and needs reconciliation",
                        deal.deal_id,
                        nq.seller_id,
                        nq.quote_id,
                        f"{deal.pricing.final_cpm:.2f}"
                        if deal.pricing.final_cpm is not None
                        else "an unpriced",
                        agreed,
                        reserved,
                    )
                    if over_budget:
                        logger.warning(
                            "Deal %s (quote %s) costs %.2f at the struck price, over the "
                            "%.2f remaining budget that cleared its agreed commitment of "
                            "%.2f; the deal exists, the line is over budget and the "
                            "remaining budget is now %.2f",
                            deal.deal_id,
                            nq.quote_id,
                            reserved,
                            budget_before,
                            commitment,
                            remaining_budget,
                        )
                    continue

                booked_deals.append(deal)
                if deg_log:
                    degradation_logs[nq.quote_id] = deg_log

                # Track spend from the seller's confirmed terms; fall back to
                # the quote's, then to the minimum spend.
                booked_cost = _deal_cost(
                    deal.pricing.final_cpm,
                    deal.terms.impressions or nq.impressions,
                )
                deal_spend = max(
                    booked_cost if booked_cost is not None else (quoted_cost or 0.0),
                    nq.minimum_spend if nq.minimum_spend > 0 else 0.0,
                )
                total_spend += deal_spend
                remaining_budget -= deal_spend
                if deal_spend > commitment + _BUDGET_EPSILON:
                    # The seller confirmed more than was checked (a higher
                    # CPM or volume). The deal is booked; say so rather than
                    # let the remaining budget go negative silently.
                    logger.warning(
                        "Deal %s confirmed cost %.2f, above the %.2f checked against the "
                        "budget; remaining budget is now %.2f",
                        deal.deal_id,
                        deal_spend,
                        commitment,
                        remaining_budget,
                    )

                # Emit deal.booked event
                await self._emit(
                    EventType.DEAL_BOOKED,
                    payload={
                        "deal_id": deal.deal_id,
                        "quote_id": nq.quote_id,
                        "seller_id": nq.seller_id,
                        "deal_type": deal.deal_type,
                        "final_cpm": deal.pricing.final_cpm,
                    },
                )

                deal_cpm_display = (
                    f"{deal.pricing.final_cpm:.2f}"
                    if deal.pricing.final_cpm is not None
                    else "unavailable"
                )  # noqa: E501
                logger.info(
                    "Booked deal %s from seller %s (CPM: %s)",
                    deal.deal_id,
                    nq.seller_id,
                    deal_cpm_display,
                )

            except DealBookingOutcomeUnknown as unknown:
                # No answer came back: the seller may have booked. Keep the
                # exact request and key so the booking can be confirmed by
                # replaying it, and don't book another seller in its place.
                # Reserve its full cost (the commitment checked above), as for
                # a held booking: if the seller did book it, a later quote in
                # this call must not spend the same budget.
                reserved = commitment
                remaining_budget -= reserved
                unconfirmed_bookings.append(
                    {
                        "quote_id": nq.quote_id,
                        "seller_id": nq.seller_id,
                        "seller_url": seller_url,
                        "idempotency_key": unknown.idempotency_key,
                        "booking_request": unknown.booking_request.model_dump(
                            mode="json", exclude_none=True
                        ),
                        "reserved_spend": reserved,
                        "error": str(unknown),
                    }
                )
                logger.warning(
                    "Booking of quote %s with seller %s is unconfirmed (%s); it will be "
                    "confirmed with the same idempotency key, never re-quoted",
                    nq.quote_id,
                    nq.seller_id,
                    unknown.error_code,
                )

            except DealBookingPendingApproval as pending:
                # The seller holds the booking for its operator (HTTP 202).
                # Not a failure and not a deal: keep it so the caller can
                # re-submit once the seller decides. Reserve what it will
                # cost if approved (the same commitment checked above), so a
                # later quote in this call can't spend the same budget: a
                # re-submit books without checking the budget again.
                reserved = commitment
                remaining_budget -= reserved
                held_request = pending.booking_request or DealBookingRequest(
                    quote_id=nq.quote_id, audience_plan=audience_plan
                )
                entry = {
                    "quote_id": nq.quote_id,
                    "approval_id": pending.approval_id,
                    "seller_id": nq.seller_id,
                    "seller_url": seller_url,
                    "reserved_spend": reserved,
                    "message": pending.message,
                    # The seller's approval covers the terms it was asked
                    # for, audience plan included (original or degraded):
                    # a re-submission sends exactly this request.
                    "booking_request": held_request.model_dump(mode="json", exclude_none=True),
                }
                if pending.degradation_log:
                    entry["degradation_log"] = [
                        e.model_dump(mode="json") if hasattr(e, "model_dump") else e
                        for e in pending.degradation_log
                    ]
                pending_approvals.append(entry)
                logger.info(
                    "Booking of quote %s held by seller %s for approval %s",
                    nq.quote_id,
                    nq.seller_id,
                    pending.approval_id or "(no id)",
                )

            except _SellerIncompatibleForCampaign as exc:
                # Audience-plan negotiation exhausted -- the seller stays in the
                # ranked list for other campaigns but is marked incompatible
                # for this one. The orchestrator does NOT auto-route to a
                # different seller; that's a higher-level concern.
                logger.warning(
                    "Seller %s incompatible for quote %s: %s",
                    nq.seller_id,
                    nq.quote_id,
                    exc,
                )
                if nq.seller_id not in incompatible_sellers:
                    incompatible_sellers.append(nq.seller_id)
                failed_bookings.append(
                    {
                        "quote_id": nq.quote_id,
                        "error": str(exc),
                        "error_code": "audience_plan_unsupported",
                        "seller_id": nq.seller_id,
                    }
                )

            except Exception as exc:  # noqa: BLE001 - per-deal isolation; continue booking remaining deals
                logger.warning(
                    "Failed to book deal from quote %s: %s",
                    nq.quote_id,
                    exc,
                )
                failed_bookings.append(
                    {
                        "quote_id": nq.quote_id,
                        "error": str(exc),
                    }
                )

        return DealSelection(
            booked_deals=booked_deals,
            failed_bookings=failed_bookings,
            total_spend=total_spend,
            remaining_budget=remaining_budget,
            incompatible_sellers=incompatible_sellers,
            degradation_logs=degradation_logs,
            pending_approvals=pending_approvals,
            unconfirmed_bookings=unconfirmed_bookings,
        )

    async def confirm_unconfirmed_booking(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Find out whether an unconfirmed booking became a deal.

        Re-posts the exact request with the SAME ``idempotency_key``. The
        seller dedupes on the key before it checks the quote, so:

        - ``booked``: it had booked (the original deal is returned), or it
          hadn't and books it now; ``deal`` holds the DealResponse. Either
          way there is exactly one deal for the quote.
        - ``unknown``: still no answer; try again later. Never re-quote.
        - ``already_booked``: 409 ``quote_already_booked`` without a replay
          (the key's record expired): a deal exists that the buyer can't
          read. Never re-quote; reconcile with the seller.
        - ``held``: the seller is holding the booking for its operator
          (HTTP 202); ``approval_id`` and ``booking_request`` say which. It
          is re-submitted like any held booking, never re-quoted.
        - ``not_booked``: the quote is gone (404 / 410), so no deal exists
          under this key and the line can be re-quoted.
        - ``error``: any other answer (a 400, auth, conflict, connection);
          keep it unconfirmed and try again. A 400 doesn't prove nothing
          was booked, so it is not ``not_booked``.

        Args:
            entry: An entry from ``DealSelection.unconfirmed_bookings``.
        """
        outcome: dict[str, Any] = {"quote_id": entry["quote_id"]}
        client = self._client_for_booking(entry["seller_url"])
        request = DealBookingRequest.model_validate(entry["booking_request"])
        try:
            deal = await client.book_deal(request, idempotency_key=entry["idempotency_key"])
        except DealBookingOutcomeUnknown as exc:
            outcome.update(status="unknown", error_code=exc.error_code, error=str(exc))
            return outcome
        except DealBookingPendingApproval as held:
            outcome.update(
                status="held",
                approval_id=held.approval_id,
                message=held.message,
                booking_request=request.model_dump(mode="json", exclude_none=True),
            )
            return outcome
        except DealsClientError as exc:
            if exc.status_code == 409 and exc.error_code == "quote_already_booked":
                status = "already_booked"
            elif exc.status_code in (404, 410):
                status = "not_booked"
            else:
                status = "error"
            outcome.update(status=status, error_code=exc.error_code, error=str(exc))
            return outcome

        outcome.update(status="booked", deal=deal)
        await self._emit(
            EventType.DEAL_BOOKED,
            payload={
                "deal_id": deal.deal_id,
                "quote_id": entry["quote_id"],
                "seller_id": entry.get("seller_id", ""),
                "deal_type": deal.deal_type,
                "final_cpm": deal.pricing.final_cpm,
            },
        )
        return outcome

    async def resubmit_pending_booking(self, pending: dict[str, Any]) -> dict[str, Any]:
        """Re-submit a booking the seller held for approval.

        Call this after the seller's operator has had time to decide (on a
        schedule or a trigger; this method does not wait). It re-posts the
        request the seller is holding (``booking_request``: the same
        ``quote_id`` and the same audience plan, original or degraded),
        because the seller's approval covers those terms.

        Every re-submit of one held booking carries the same idempotency
        key (``resubmit_idempotency_key``, set on the entry the first time).
        The seller doesn't record a held (202) answer under the key, so an
        undecided booking is re-evaluated each time; once one re-submit is
        booked, a repeat (after a timeout, or a concurrent request) replays
        that deal instead of booking again or failing with
        ``quote_already_booked``. The seller's answer is classified:

        - ``booked``: the deal was issued (``deal`` holds the DealResponse).
        - ``pending``: still awaiting the operator; try again later.
        - ``already_booked``: 409 ``quote_already_booked`` that a replay
          under the key didn't resolve: the quote was booked, but this
          buyer can't see the deal yet. Keep it held and reconcile; never
          treat it as a rejection.
        - ``rejected``: 409 ``booking_rejected`` or ``proposal_rejected``.
          Stop retrying.
        - ``expired``: 410 ``quote_expired``. Stop retrying; re-quote.
        - ``error``: any other failure (``error`` holds the message).

        Args:
            pending: An entry from ``DealSelection.pending_approvals``.

        Returns:
            Dict with ``status``, ``quote_id``, ``approval_id`` and, by
            outcome, ``deal``, ``error_code`` or ``error``.
        """
        quote_id = pending["quote_id"]
        outcome: dict[str, Any] = {
            "quote_id": quote_id,
            "approval_id": pending.get("approval_id", ""),
        }
        client = self._client_for_booking(pending["seller_url"])
        held_request = pending.get("booking_request")
        request = (
            DealBookingRequest.model_validate(held_request)
            if held_request
            else DealBookingRequest(quote_id=quote_id)
        )
        # One key for every re-submit of this held booking (stored on the
        # entry, so it survives across calls).
        key = pending.setdefault("resubmit_idempotency_key", uuid.uuid4().hex)
        try:
            try:
                deal = await client.book_deal(request, idempotency_key=key)
            except DealsClientError as exc:
                if not (exc.status_code == 409 and exc.error_code == "quote_already_booked"):
                    raise
                # Booked by a concurrent re-submit that hadn't recorded its
                # key yet: one replay under the same key returns that deal.
                deal = await client.book_deal(request, idempotency_key=key)
        except DealBookingPendingApproval as still_pending:
            outcome["status"] = "pending"
            outcome["approval_id"] = still_pending.approval_id or outcome["approval_id"]
            return outcome
        except DealsClientError as exc:
            if exc.status_code == 409 and exc.error_code == "quote_already_booked":
                outcome.update(status="already_booked", error_code=exc.error_code)
            elif exc.status_code == 409 and exc.error_code in _TERMINAL_RESUBMIT_REJECTIONS:
                outcome.update(status="rejected", error_code=exc.error_code)
            elif exc.status_code == 410 and exc.error_code == "quote_expired":
                outcome.update(status="expired", error_code=exc.error_code)
            else:
                outcome.update(status="error", error_code=exc.error_code, error=str(exc))
            return outcome

        outcome.update(status="booked", deal=deal)
        reserved = float(pending.get("reserved_spend") or 0.0)
        booked_cost = _deal_cost(deal.pricing.final_cpm, deal.terms.impressions)
        if booked_cost is not None and booked_cost > reserved + _BUDGET_EPSILON:
            # The approved deal costs more than the hold reserved (the seller
            # confirmed a higher CPM or volume): it is booked, but say so.
            logger.warning(
                "Held booking of quote %s was approved as deal %s costing %.2f, above "
                "the %.2f reserved for it",
                quote_id,
                deal.deal_id,
                booked_cost,
                reserved,
            )
        if pending.get("degradation_log"):
            outcome["degradation_log"] = pending["degradation_log"]
        await self._emit(
            EventType.DEAL_BOOKED,
            payload={
                "deal_id": deal.deal_id,
                "quote_id": quote_id,
                "seller_id": pending.get("seller_id", ""),
                "deal_type": deal.deal_type,
                "final_cpm": deal.pricing.final_cpm,
            },
        )
        return outcome

    # ------------------------------------------------------------------
    # Internal: retry-on-audience_plan_unsupported wrapper around book_deal
    # ------------------------------------------------------------------

    async def _book_with_audience_retry(
        self,
        *,
        client: Any,
        quote_id: str,
        seller_id: str,
        audience_plan: AudiencePlan | None,
    ) -> tuple[DealResponse, DegradationLog]:
        """Book a deal with one retry on `audience_plan_unsupported`.

        Implements proposal §5.7 layer 2's retry path. On the first attempt,
        the buyer's plan goes to the seller as-is. If the seller responds
        with the structured ``audience_plan_unsupported`` error, the buyer
        synthesizes a downgraded capability view from the rejection,
        runs ``degrade_plan_for_seller``, and retries ONCE with the
        degraded plan. Other errors propagate unchanged.

        If the retry also fails (any reason -- second
        ``audience_plan_unsupported``, primary stripped, network error,
        etc.) the seller is marked incompatible for this campaign by
        raising `_SellerIncompatibleForCampaign`. The caller surfaces it
        to `DealSelection.incompatible_sellers`.

        Returns (deal_response, degradation_log). The log is empty when
        the original plan booked cleanly (no retry needed).
        """

        # First attempt with the original plan.
        booking_request = DealBookingRequest(
            quote_id=quote_id,
            audience_plan=audience_plan,
        )
        unsupported: list[dict[str, Any]]
        try:
            deal = await client.book_deal(booking_request)
            return deal, []
        except DealsClientError as exc:
            if not _is_audience_plan_unsupported(exc):
                # Not an audience-negotiation rejection -- surface as-is.
                raise

            # Cannot retry without a plan to degrade.
            if audience_plan is None:
                raise

            logger.info(
                "Seller %s rejected audience_plan on quote %s; degrading and "
                "retrying once. Unsupported parts: %s",
                seller_id,
                quote_id,
                exc.unsupported,
            )
            # Stash the unsupported list so the post-except block can use it
            # (Python does not preserve `except` variable bindings outside
            # the block).
            unsupported = list(exc.unsupported)

            # Surface the seller's structured rejection into the audit trail
            # (proposal §13a). Keyed by the plan id so a reviewer can pull
            # this event alongside the matching `degradation` entry.
            if audience_plan is not None:
                audience_audit_log.log_event(
                    plan_id=audience_plan.audience_plan_id,
                    event_type=audience_audit_log.EVENT_CAPABILITY_REJECTION,
                    payload={
                        "seller_id": seller_id,
                        "quote_id": quote_id,
                        "unsupported": unsupported,
                        "error_code": exc.error_code,
                        "status_code": exc.status_code,
                    },
                )

        # Synthesize what the seller doesn't support, run degradation, retry.
        try:
            caps = synthesize_capabilities_from_unsupported(unsupported)
            degraded_plan, degradation_log = degrade_plan_for_seller(audience_plan, caps)
        except CannotFulfillPlan as cfp:
            # Degradation stripped the primary -- no usable plan to retry.
            # Record the would-be degradation log so the audit trail still
            # captures what was attempted before the seller was marked
            # incompatible (proposal §13a).
            if cfp.log:
                audience_audit_log.log_event(
                    plan_id=audience_plan.audience_plan_id,
                    event_type=audience_audit_log.EVENT_DEGRADATION,
                    payload={
                        "seller_id": seller_id,
                        "quote_id": quote_id,
                        "deal_id": None,
                        "outcome": "cannot_fulfill",
                        "reason": cfp.reason,
                        "log": [entry.model_dump(mode="json") for entry in cfp.log],
                    },
                )
            raise _SellerIncompatibleForCampaign(
                f"Cannot reconcile audience_plan with seller {seller_id}: {cfp.reason}"
            ) from cfp

        retry_request = DealBookingRequest(
            quote_id=quote_id,
            audience_plan=degraded_plan,
        )
        try:
            deal = await client.book_deal(retry_request)
        except DealBookingOutcomeUnknown:
            # Not a rejection: the seller may have booked the degraded plan.
            raise
        except DealBookingPendingApproval as held:
            # Held on the degraded plan: the hold carries that request, and
            # the log of what was degraded to get there.
            held.degradation_log = list(degradation_log)
            raise
        except DealsClientError as retry_exc:
            # The retry failed too. Per scope: mark seller incompatible for
            # this campaign so the higher-level error path can route around
            # it. We do NOT auto-route here.
            raise _SellerIncompatibleForCampaign(
                f"Seller {seller_id} rejected even the degraded plan: {retry_exc}"
            ) from retry_exc

        logger.info(
            "Booked deal from seller %s on retry after degrading audience_plan (%d log entries)",
            seller_id,
            len(degradation_log),
        )

        # Audit-trail entry for the degradation that produced the retry.
        # We key the entry by the ORIGINAL plan id (what the user briefed)
        # rather than the degraded plan's id so a reviewer can find every
        # event for a campaign by looking up the planner's plan id. The
        # degraded plan id is recorded in the payload for traceability.
        if degradation_log:
            audience_audit_log.log_event(
                plan_id=audience_plan.audience_plan_id,
                event_type=audience_audit_log.EVENT_DEGRADATION,
                payload={
                    "seller_id": seller_id,
                    "quote_id": quote_id,
                    "deal_id": deal.deal_id,
                    "degraded_plan_id": degraded_plan.audience_plan_id,
                    "log": [entry.model_dump(mode="json") for entry in degradation_log],
                },
            )

        return deal, degradation_log

    # ------------------------------------------------------------------
    # Internal: pre-flight capability discovery + degradation + retry
    # ------------------------------------------------------------------

    async def _book_with_preflight_then_retry(
        self,
        *,
        client: Any,
        quote_id: str,
        seller_id: str,
        seller_url: str,
        audience_plan: AudiencePlan,
        audience_strictness: AudienceStrictness,
    ) -> tuple[DealResponse, DegradationLog]:
        """Pre-flight a seller's capabilities, degrade the plan, then book.

        Implements proposal §5.7 layer 1+2 and composes with layer 3
        (the existing retry-on-rejection path):

        1. Call `capability_client.discover_capabilities(seller_url)` to
           get the seller's `audience_capabilities` (cached up to 1h,
           honoring `Cache-Control: max-age`).
        2. Run `degrade_plan_for_seller(plan, capabilities)` to produce
           a degraded plan + structured log of what was stripped.
        3. Apply `audience_strictness`: if any role marked "required"
           was dropped, raise `_SellerIncompatibleForCampaign` so the
           caller marks the seller incompatible. Otherwise proceed with
           the degraded plan.
        4. Delegate to `_book_with_audience_retry` with the degraded plan.
           If the seller still rejects (e.g., the cache was stale and
           the seller's caps tightened), the §12 retry path catches it
           and applies a second degradation pass against the seller's
           structured rejection.

        Audit-trail emissions (§13a):

        - One `EVENT_PREFLIGHT_CACHE` event per call with the cache
          status, seller, and capability summary.
        - One `EVENT_DEGRADATION` event when the pre-flight degraded
          the plan (separate from the retry's own degradation event).

        Args:
            client: Per-seller `DealsClient`.
            quote_id / seller_id: Booking identifiers.
            seller_url: Seller's base URL for capability discovery.
            audience_plan: Original plan from the campaign.
            audience_strictness: Per-role strictness policy.

        Returns:
            (deal_response, combined_degradation_log). The combined log
            stitches together pre-flight + retry-time entries so the
            caller's audit surface sees both.

        Raises:
            _SellerIncompatibleForCampaign: When pre-flight degradation
                strips a role marked "required" in the strictness
                policy, or when `degrade_plan_for_seller` cannot keep a
                primary at all.
        """

        assert self._capability_client is not None  # narrowed by select_and_book

        # ---- 1. capability discovery ----
        discovery: CapabilityDiscoveryResult = await self._capability_client.discover_capabilities(
            seller_url
        )

        # Audit: every pre-flight call lands in the trail keyed by plan id.
        # Failures here MUST NOT fail the booking -- audience_audit_log is
        # already fail-open, so we just call it and move on.
        audience_audit_log.log_event(
            plan_id=audience_plan.audience_plan_id,
            event_type=audience_audit_log.EVENT_PREFLIGHT_CACHE,
            payload={
                "seller_id": seller_id,
                "seller_url": seller_url,
                "quote_id": quote_id,
                "cache_status": discovery.cache_status,
                "fetched_at": discovery.fetched_at,
                "capabilities": discovery.capabilities.model_dump(mode="json"),
            },
        )

        # ---- 2. degrade per pre-flight caps ----
        try:
            degraded_plan, preflight_log = degrade_plan_for_seller(
                audience_plan, discovery.capabilities
            )
        except CannotFulfillPlan as cfp:
            # Pre-flight stripped the primary entirely. No retry would help;
            # the seller advertises caps that can't carry this campaign.
            raise _SellerIncompatibleForCampaign(
                f"Pre-flight: seller {seller_id} cannot fulfill plan: {cfp.reason}"
            ) from cfp

        # ---- 3. apply strictness gate ----
        skip, reason = _strictness_skip_required(preflight_log, audience_strictness)
        if skip:
            logger.info(
                "Pre-flight strictness skip seller=%s quote=%s reason=%s",
                seller_id,
                quote_id,
                reason,
            )
            raise _SellerIncompatibleForCampaign(f"Pre-flight strictness gate: {reason}")

        # Audit: when the pre-flight produced any drops we record them.
        # The retry path emits its own degradation event keyed by the same
        # plan id, so a reviewer pulling events for a plan sees both.
        if preflight_log:
            audience_audit_log.log_event(
                plan_id=audience_plan.audience_plan_id,
                event_type=audience_audit_log.EVENT_DEGRADATION,
                payload={
                    "phase": "preflight",
                    "seller_id": seller_id,
                    "seller_url": seller_url,
                    "quote_id": quote_id,
                    "degraded_plan_id": degraded_plan.audience_plan_id,
                    "log": [entry.model_dump(mode="json") for entry in preflight_log],
                },
            )
            logger.info(
                "Pre-flight degraded plan for seller=%s quote=%s (%d log entries)",
                seller_id,
                quote_id,
                len(preflight_log),
            )

        # ---- 4. book with retry on stale-cache rejection ----
        # §12's retry path takes care of layer 3: if the seller still
        # rejects (cache went stale between pre-flight and booking), it
        # synthesizes a tighter cap view, runs another degradation, and
        # retries once.
        try:
            deal, retry_log = await self._book_with_audience_retry(
                client=client,
                quote_id=quote_id,
                seller_id=seller_id,
                audience_plan=degraded_plan,
            )
        except _SellerIncompatibleForCampaign:
            # The retry path already decided incompatibility. Surface
            # unchanged so the caller marks the seller.
            raise
        except DealBookingPendingApproval as held:
            # Held: record the pre-flight drops ahead of any retry-time ones.
            held.degradation_log = list(preflight_log) + list(held.degradation_log)
            raise

        # The combined log: pre-flight drops first, then retry-time drops
        # (if any). This is what the caller surfaces as `degradation_logs`
        # so the audit-trail downstream sees the full sequence of strips.
        combined_log: DegradationLog = list(preflight_log) + list(retry_log)
        return deal, combined_log

    # ------------------------------------------------------------------
    # End-to-end orchestration
    # ------------------------------------------------------------------

    @staticmethod
    def _hold_back_substitutes(
        ranked: list[NormalizedQuote],
        quote_results: list[SellerQuoteResult],
        deal_params: DealParams,
    ) -> tuple[list[NormalizedQuote], list[dict[str, Any]]]:
        """Split ranked quotes into bookable ones and unapproved substitutes.

        A seller is substituted when cross-seller product resolution asked
        it to quote a product other than the approved
        ``deal_params.product_id`` (matched by name or channel because its
        catalog lacks the approved product). Every quote from that seller,
        including a negotiated re-quote, is held back and returned as a
        ``failed_bookings`` record describing the substitute, so a human can
        approve it explicitly. With ``allow_product_substitution`` (or when
        resolution did not run) everything stays bookable.
        """
        substituted: dict[str, str] = {
            qr.seller_url: qr.requested_product_id
            for qr in quote_results
            if qr.requested_product_id is not None and _is_unapproved_substitute(qr, deal_params)
        }
        if not substituted:
            return ranked, []
        by_quote: dict[str, SellerQuoteResult] = {
            qr.quote.quote_id: qr for qr in quote_results if qr.quote is not None
        }
        bookable: list[NormalizedQuote] = []
        held: list[dict[str, Any]] = []
        for nq in ranked:
            qr = by_quote.get(nq.quote_id)
            substitute = substituted.get(qr.seller_url) if qr is not None else None
            if qr is None or substitute is None:
                bookable.append(nq)
                continue
            name = qr.quote.product.name if qr.quote is not None else None
            logger.info(
                "Not booking quote %s: seller %s offered %s instead of the approved %s",
                nq.quote_id,
                nq.seller_id,
                substitute,
                deal_params.product_id,
            )
            held.append(
                {
                    "quote_id": nq.quote_id,
                    "seller_id": nq.seller_id,
                    "seller_url": qr.seller_url,
                    "error": (
                        f"substitute product {substitute!r} ({name}) instead of the "
                        f"approved {deal_params.product_id!r}; needs approval before booking"
                    ),
                    "error_code": "product_substitution_requires_approval",
                    "approved_product_id": deal_params.product_id,
                    "substitute_product_id": substitute,
                    "substitute_product_name": name,
                    "substitute_cpm": nq.raw_cpm,
                }
            )
        return bookable, held

    async def orchestrate(
        self,
        inventory_requirements: InventoryRequirements,
        deal_params: DealParams,
        budget: float,
        max_deals: int = 3,
    ) -> OrchestrationResult:
        """Run the complete multi-seller orchestration flow.

        Executes all stages in sequence:
        1. Discover sellers matching inventory requirements
        2. Request quotes from all discovered sellers in parallel
        3. Normalize, rank, and filter quotes
        4. Select and book the top deals within budget

        Args:
            inventory_requirements: What inventory the campaign needs.
            deal_params: Parameters for the quote requests.
            budget: Total budget available for this channel.
            max_deals: Maximum number of deals to book.

        Returns:
            OrchestrationResult capturing data from every stage.
        """
        # Stage 1: Discover
        sellers = await self.discover_sellers(inventory_requirements)

        if not sellers:
            logger.info("No sellers discovered, returning empty result")
            return OrchestrationResult(
                discovered_sellers=[],
                quote_results=[],
                ranked_quotes=[],
                selection=DealSelection(
                    booked_deals=[],
                    failed_bookings=[],
                    total_spend=0.0,
                    remaining_budget=budget,
                ),
            )

        # Stage 2: Quote
        quote_results = await self.request_quotes_parallel(sellers, deal_params)

        # Stage 3: Evaluate
        ranked = await self.evaluate_and_rank(
            quote_results,
            max_cpm=inventory_requirements.max_cpm,
        )

        # Stage 3.5: Negotiate above-ceiling quotes within the band
        # Successful negotiations yield bookable quotes at the agreed
        # price, which join the pool and are re-ranked; above-ceiling
        # quotes that did not negotiate down stay filtered out.
        negotiations: list[dict[str, Any]] = []
        if self._negotiation_config.enabled and inventory_requirements.max_cpm is not None:
            negotiated_results, negotiations = await self.negotiate_above_ceiling(
                quote_results,
                deal_params,
                max_cpm=inventory_requirements.max_cpm,
            )
            if negotiated_results:
                quote_results = _merge_negotiated_results(quote_results, negotiated_results)
                ranked = await self.evaluate_and_rank(
                    quote_results,
                    max_cpm=inventory_requirements.max_cpm,
                )

        if not ranked:
            logger.info("No viable quotes after evaluation")
            return OrchestrationResult(
                discovered_sellers=sellers,
                quote_results=quote_results,
                ranked_quotes=[],
                selection=DealSelection(
                    booked_deals=[],
                    failed_bookings=[],
                    total_spend=0.0,
                    remaining_budget=budget,
                ),
                negotiations=negotiations,
            )

        # Build quote -> seller URL map from quote results
        quote_seller_map: dict[str, str] = {}
        for qr in quote_results:
            if qr.quote is not None:
                quote_seller_map[qr.quote.quote_id] = qr.seller_url

        # A substitute product was never approved: keep it out of booking
        # and report it so the caller can ask for re-approval.
        bookable, substitutions = self._hold_back_substitutes(ranked, quote_results, deal_params)

        # Stage 4: Select and book. A negotiated quote (the original, re-priced,
        # or the fresh re-quote) must be struck at the agreed price; the seller's
        # answer is checked against it after booking.
        selection = await self.select_and_book(
            ranked_quotes=bookable,
            budget=budget,
            count=max_deals,
            quote_seller_map=quote_seller_map,
            audience_plan=deal_params.audience_plan,
            audience_strictness=inventory_requirements.audience_strictness,
            agreed_cpms=_agreed_cpms_by_quote(negotiations),
            max_cpm=inventory_requirements.max_cpm,
        )
        if substitutions:
            selection.failed_bookings.extend(substitutions)

        # Emit campaign booking completed event
        await self._emit(
            EventType.CAMPAIGN_BOOKING_COMPLETED,
            payload={
                "deals_booked": len(selection.booked_deals),
                # A held substitute isn't a failed booking: it was never sent.
                "deals_failed": len(selection.failed_bookings) - len(substitutions),
                "substitutes_held": len(substitutions),
                "deals_pending_approval": len(selection.pending_approvals),
                "total_spend": selection.total_spend,
                "remaining_budget": selection.remaining_budget,
            },
        )

        return OrchestrationResult(
            discovered_sellers=sellers,
            quote_results=quote_results,
            ranked_quotes=ranked,
            selection=selection,
            negotiations=negotiations,
        )
