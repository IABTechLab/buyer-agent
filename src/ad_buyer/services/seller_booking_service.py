# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Quote and book with sellers through the canonical orchestrator.

Backs the MCP ``request_quotes`` / ``book_deals`` tools. Everything goes
through ``MultiSellerOrchestrator`` (discover -> quote -> rank -> book), the
same pipeline as REST and chat, and booked deals are recorded in the
DealStore with the seller-confirmed terms, so ``list_deals`` and
``inspect_deal`` see them.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from ..flows.deal_booking_flow import _PRICING_MEDIA_TYPE_MAP
from ..orchestration.multi_seller import (
    DealParams,
    InventoryRequirements,
    MultiSellerOrchestrator,
)

logger = logging.getLogger(__name__)

VALID_DEAL_TYPES = ("PG", "PD", "PA")

# Media types these tools accept, and the shared pricing MediaType each is
# sent as. The seller's catalog has the final say per product (the
# orchestrator quotes a CTV product as ctv, and refuses linear TV).
_MEDIA_TYPES: dict[str, str] = {
    **{k: v for k, v in _PRICING_MEDIA_TYPE_MAP.items() if v != "linear_tv"},
    "mobile_app": "digital",
    "native": "digital",
}
_LINEAR_WORDS = frozenset({"linear", "linear_tv", "linear tv", "broadcast"})


def _media_type(media_type: str) -> tuple[str, str]:
    """``(channel, wire_media_type)`` for a tool's media type, or ValueError."""
    channel = " ".join((media_type or "display").strip().lower().split())
    if channel in _LINEAR_WORDS:
        raise ValueError(
            "linear TV can't be booked with these tools: it needs daypart, CPP and GRP "
            "terms they don't send"
        )
    wire = _MEDIA_TYPES.get(channel)
    if wire is None:
        raise ValueError(
            f"unsupported media_type {media_type!r}; use display, video, mobile_app, native or ctv"
        )
    return channel, wire


def _flight_date(name: str, value: str) -> date:
    """Parse a required flight date, as the quote request will send it."""
    if not value or not value.strip():
        raise ValueError(f"{name} is required (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"{name} must be a date in YYYY-MM-DD form, got {value!r}") from None


def build_request(
    *,
    product_id: str,
    impressions: int,
    media_type: str,
    deal_type: str,
    flight_start: str,
    flight_end: str,
    max_cpm: float | None,
    target_cpm: float | None,
) -> tuple[InventoryRequirements, DealParams]:
    """Validate tool input and build the orchestrator request.

    ``media_type`` takes the buyer vocabulary (display, video, mobile_app,
    native, ctv; any case); the wire value is the shared pricing MediaType.
    Linear TV and unknown values are refused. ``max_cpm`` is a ceiling only: it is NOT
    sent as the target, so it can never become the price.

    Raises:
        ValueError: On invalid input.
    """
    if not product_id:
        raise ValueError("product_id is required")
    if impressions <= 0:
        raise ValueError("impressions must be greater than 0")
    start = _flight_date("flight_start", flight_start)
    end = _flight_date("flight_end", flight_end)
    if end < start:
        raise ValueError(f"flight_end {end} is before flight_start {start}")
    deal_type = (deal_type or "PD").strip().upper()
    if deal_type not in VALID_DEAL_TYPES:
        raise ValueError(f"deal_type must be PG, PD or PA, got {deal_type!r}")
    channel, wire_media_type = _media_type(media_type)
    requirements = InventoryRequirements(
        media_type=channel,
        deal_types=[deal_type],
        max_cpm=max_cpm if max_cpm and max_cpm > 0 else None,
    )
    params = DealParams(
        product_id=product_id,
        deal_type=deal_type,
        impressions=impressions,
        flight_start=start.isoformat(),
        flight_end=end.isoformat(),
        target_cpm=target_cpm if target_cpm and target_cpm > 0 else None,
        media_type=wire_media_type,
        channel=channel,
    )
    return requirements, params


async def request_quotes(
    orchestrator: MultiSellerOrchestrator,
    requirements: InventoryRequirements,
    params: DealParams,
) -> dict[str, Any]:
    """Discover sellers, request quotes and rank them, without booking."""
    sellers = await orchestrator.discover_sellers(requirements)
    if not sellers:
        return {
            "sellers": 0,
            "quotes": [],
            "errors": ["no sellers found: pass seller_url or configure discovery"],
        }
    results = await orchestrator.request_quotes_parallel(sellers, params)
    ranked = await orchestrator.evaluate_and_rank(results, max_cpm=requirements.max_cpm)
    by_quote = {r.quote.quote_id: r for r in results if r.quote is not None}
    quotes = []
    for nq in ranked:
        result = by_quote.get(nq.quote_id)
        quote = result.quote if result else None
        quotes.append(
            {
                "quote_id": nq.quote_id,
                "seller_id": nq.seller_id,
                "seller_url": result.seller_url if result else None,
                "product_id": quote.product.product_id if quote else None,
                "product_name": quote.product.name if quote else None,
                "deal_type": nq.deal_type,
                "final_cpm": nq.raw_cpm,
                "effective_cpm": nq.effective_cpm,
                "impressions": quote.terms.impressions if quote else None,
                "expires_at": quote.expires_at if quote else None,
                "score": round(nq.score, 1),
            }
        )
    return {
        "sellers": len(sellers),
        "quotes": quotes,
        "errors": [f"{r.seller_id}: {r.error}" for r in results if r.error],
    }


def _record_deal(
    store: Any, deal: Any, seller_url: str | None, seller_id: str | None
) -> str | None:
    """Save a booked deal with its confirmed terms. Best effort; returns the row id."""
    if store is None:
        return None
    try:
        return store.save_deal(
            seller_url=seller_url or "",
            seller_deal_id=deal.deal_id,
            seller_id=seller_id,
            product_id=deal.product.product_id,
            product_name=deal.product.name or "",
            deal_type=deal.deal_type,
            status="booked",
            price=deal.pricing.final_cpm,
            original_price=deal.pricing.base_cpm,
            impressions=deal.terms.impressions,
            flight_start=deal.terms.flight_start,
            flight_end=deal.terms.flight_end,
            currency=getattr(deal.pricing, "currency", None) or "USD",
        )
    except (sqlite3.Error, OSError, ValueError, AttributeError):
        logger.exception("Failed to record booked deal %s", deal.deal_id)
        return None


async def book_deals(
    orchestrator: MultiSellerOrchestrator,
    requirements: InventoryRequirements,
    params: DealParams,
    *,
    budget: float,
    max_deals: int,
    store: Any,
) -> dict[str, Any]:
    """Book the best quotes within ``budget`` and record them locally.

    The budget is enforced here, not left to the orchestrator: every deal
    books ``impressions``, so no quote above ``budget * 1000 /
    (impressions * max_deals)`` CPM is ranked, negotiated or booked (the
    caller's ``max_cpm`` applies too, whichever is lower).
    """
    if budget <= 0:
        raise ValueError("budget must be greater than 0")
    if max_deals < 1:
        raise ValueError("max_deals must be at least 1")
    budget_ceiling = budget * 1000 / (params.impressions * max_deals)
    if requirements.max_cpm is None or requirements.max_cpm > budget_ceiling:
        requirements = dataclasses.replace(requirements, max_cpm=budget_ceiling)
    result = await orchestrator.orchestrate(
        inventory_requirements=requirements,
        deal_params=params,
        budget=budget,
        max_deals=max_deals,
    )
    by_quote = {r.quote.quote_id: r for r in result.quote_results if r.quote is not None}
    booked = []
    for deal in result.selection.booked_deals:
        origin = by_quote.get(deal.quote_id or "")
        seller_url = origin.seller_url if origin else None
        seller_id = origin.seller_id if origin else None
        booked.append(_booked_entry(deal, seller_url, seller_id, store))
    held = [
        _held_entry(entry, by_quote.get(entry.get("quote_id") or ""), params.impressions)
        for entry in (getattr(result.selection, "pending_approvals", None) or [])
    ]
    # No answer came back for these: the seller may have booked. Kept with
    # the request and its idempotency key, so a repeat confirms them.
    unconfirmed = [
        _held_entry(entry, by_quote.get(entry.get("quote_id") or ""), params.impressions)
        for entry in (getattr(result.selection, "unconfirmed_bookings", None) or [])
    ]
    over_budget = [
        r.quote
        for r in result.quote_results
        if r.quote is not None
        and r.quote.pricing.final_cpm is not None
        and r.quote.pricing.final_cpm > requirements.max_cpm
    ]
    notes = []
    if not booked and not held and not unconfirmed and over_budget:
        notes.append(
            f"{len(over_budget)} quote(s) were above ${requirements.max_cpm:.2f} CPM, the most "
            f"{params.impressions:,} impressions x {max_deals} deal(s) can cost within the "
            f"${budget:,.2f} budget (or your max_cpm), so they weren't booked"
        )
    return {
        "booked": booked,
        "pending_seller_approval": held,
        "unconfirmed": unconfirmed,
        "committed_cost": _total_cost(booked),
        "held_cost": _total_cost(held),
        "unconfirmed_cost": _total_cost(unconfirmed),
        "budget": budget,
        "max_cpm_applied": round(requirements.max_cpm, 4),
        **({"notes": notes} if notes else {}),
        "failed": result.selection.failed_bookings,
        "total_spend": result.selection.total_spend,
        "remaining_budget": result.selection.remaining_budget,
        "sellers": len(result.discovered_sellers),
        "quote_errors": [f"{r.seller_id}: {r.error}" for r in result.quote_results if r.error],
    }


def _booked_entry(
    deal: Any, seller_url: str | None, seller_id: str | None, store: Any
) -> dict[str, Any]:
    """A booked deal as the tool reports it; also records it in the DealStore."""
    return {
        "deal_id": deal.deal_id,
        "issued_by": "seller",
        "quote_id": deal.quote_id,
        "status": deal.status,
        "seller_id": seller_id,
        "seller_url": seller_url,
        "product_id": deal.product.product_id,
        "product_name": deal.product.name,
        "deal_type": deal.deal_type,
        "final_cpm": deal.pricing.final_cpm,
        "impressions": deal.terms.impressions,
        "flight_start": deal.terms.flight_start,
        "flight_end": deal.terms.flight_end,
        "currency": getattr(deal.pricing, "currency", None) or "USD",
        "cost": _deal_cost(deal),
        "local_record_id": _record_deal(store, deal, seller_url, seller_id),
    }


def _held_entry(entry: dict[str, Any], origin: Any, impressions: int) -> dict[str, Any]:
    """A held (HTTP 202) or unconfirmed (no answer) booking, as the tool reports it.

    Keeps what a re-submit or confirmation needs (``seller_url``, the
    ``booking_request`` and its idempotency key): the same request is
    re-posted, never re-quoted.
    """
    quote = origin.quote if origin is not None else None
    cpm = quote.pricing.final_cpm if quote is not None else None
    return {
        **entry,
        # The buyer's key for the seller (as on a booked deal), not the quote's.
        "seller_id": origin.seller_id if origin is not None else entry.get("seller_id"),
        "product_id": quote.product.product_id if quote is not None else None,
        "final_cpm": cpm,
        "impressions": impressions,
        "cost": round(cpm * impressions / 1000, 2) if cpm is not None else None,
    }


def _total_cost(lines: list[dict[str, Any]]) -> float:
    return round(sum(line.get("cost") or 0.0 for line in lines), 2)


async def resubmit_held(
    orchestrator: MultiSellerOrchestrator, prior: dict[str, Any], *, store: Any
) -> dict[str, Any]:
    """Re-submit held bookings and confirm unconfirmed ones in ``prior``.

    Unconfirmed bookings (no answer came back) are confirmed first, by
    re-posting the request under its original idempotency key: ``booked``
    moves to ``booked``, ``held`` to ``pending_seller_approval``,
    ``not_booked`` (the quote is gone, no deal exists) to ``failed``; the
    rest stay unconfirmed. Nothing is re-quoted.

    Each held request is re-posted as it was held (same quote, same key on
    every re-submit), so a seller that has approved it issues the deal and
    one that hasn't keeps holding it; nothing is re-quoted, so the seller
    never gets a second approval request. Booked ones move to ``booked``
    (and the DealStore), rejected or expired ones to ``failed``; the rest
    stay held.
    """
    booked = list(prior.get("booked") or [])
    failed = list(prior.get("failed") or [])
    still_held: list[dict[str, Any]] = []
    still_unconfirmed: list[dict[str, Any]] = []
    newly_held: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    for entry in prior.get("unconfirmed") or []:
        entry = dict(entry)
        try:
            outcome = await orchestrator.confirm_unconfirmed_booking(entry)
        except Exception as exc:  # best effort: keep it unconfirmed, report why
            logger.exception("Confirming booking %s failed", entry.get("quote_id"))
            outcome = {"quote_id": entry.get("quote_id"), "status": "error", "error": str(exc)}
        status = outcome.get("status")
        outcomes.append({"confirm": True, **{k: v for k, v in outcome.items() if k != "deal"}})
        if status == "booked":
            booked.append(
                _booked_entry(
                    outcome["deal"], entry.get("seller_url"), entry.get("seller_id"), store
                )
            )
        elif status == "held":
            held_entry = {
                k: v
                for k, v in entry.items()
                if k not in ("idempotency_key", "error", "last_error")
            }
            held_entry.update(
                approval_id=outcome.get("approval_id", ""),
                message=outcome.get("message", ""),
                booking_request=outcome.get("booking_request") or entry.get("booking_request"),
            )
            newly_held.append(held_entry)
        elif status == "not_booked":
            failed.append(
                {
                    "quote_id": entry.get("quote_id"),
                    "seller_id": entry.get("seller_id"),
                    "error": "the seller has no deal for this booking (quote gone); "
                    "book again without this idempotency_key to re-quote",
                    "error_code": outcome.get("error_code"),
                }
            )
        else:
            entry["last_error"] = outcome.get("error") or outcome.get("error_code") or status
            still_unconfirmed.append(entry)
    for entry in prior.get("pending_seller_approval") or []:
        entry = dict(entry)
        try:
            outcome = await orchestrator.resubmit_pending_booking(entry)
        except Exception as exc:  # best effort: keep it held, report why
            logger.exception("Re-submitting held booking %s failed", entry.get("quote_id"))
            outcome = {"quote_id": entry.get("quote_id"), "status": "error", "error": str(exc)}
        status = outcome.get("status")
        outcomes.append({k: v for k, v in outcome.items() if k != "deal"})
        if status == "booked":
            booked.append(
                _booked_entry(
                    outcome["deal"], entry.get("seller_url"), entry.get("seller_id"), store
                )
            )
        elif status in ("rejected", "expired"):
            failed.append(
                {
                    "quote_id": entry.get("quote_id"),
                    "seller_id": entry.get("seller_id"),
                    "error": f"seller {status} the held booking",
                    "error_code": outcome.get("error_code"),
                }
            )
        else:
            if outcome.get("approval_id"):
                entry["approval_id"] = outcome["approval_id"]
            if status != "pending":
                entry["last_error"] = outcome.get("error") or outcome.get("error_code") or status
            still_held.append(entry)
    still_held.extend(newly_held)
    return {
        **prior,
        "booked": booked,
        "pending_seller_approval": still_held,
        "unconfirmed": still_unconfirmed,
        "committed_cost": _total_cost(booked),
        "held_cost": _total_cost(still_held),
        "unconfirmed_cost": _total_cost(still_unconfirmed),
        "failed": failed,
        "resubmitted": outcomes,
    }


def _deal_cost(deal: Any) -> float | None:
    """What a booked deal commits: final CPM x booked impressions / 1000."""
    cpm, impressions = deal.pricing.final_cpm, deal.terms.impressions
    if cpm is None or not impressions:
        return None
    return round(cpm * impressions / 1000, 2)


# Bookings already made under an idempotency key, so an MCP client that
# re-issues book_deals after a slow response gets the earlier result back
# instead of a second deal. Kept for a day, in this process only: the cache
# doesn't survive a restart and isn't shared between server workers.
IDEMPOTENCY_TTL_SECONDS = 24 * 3600
_BOOKED_BY_KEY: dict[str, tuple[str, float, dict[str, Any]]] = {}


@dataclasses.dataclass
class _KeyLock:
    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    users: int = 0


# One lock per key while a call with that key runs or waits; dropped when
# the last one finishes, so the map doesn't grow with every key ever used.
_KEY_LOCKS: dict[str, _KeyLock] = {}


def _remember(key: str, fingerprint: str, result: dict[str, Any]) -> None:
    _BOOKED_BY_KEY[key] = (fingerprint, time.monotonic() + IDEMPOTENCY_TTL_SECONDS, result)


def _has_commitments(result: dict[str, Any]) -> bool:
    return bool(
        result.get("booked") or result.get("pending_seller_approval") or result.get("unconfirmed")
    )


def _has_open_bookings(result: dict[str, Any]) -> bool:
    """Held or unconfirmed bookings a repeat should follow up, not re-quote."""
    return bool(result.get("pending_seller_approval") or result.get("unconfirmed"))


async def book_once(
    idempotency_key: str | None,
    fingerprint: str,
    book: Callable[[], Awaitable[dict[str, Any]]],
    resume: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run ``book`` at most once per ``idempotency_key``.

    A repeat with the same key and the same request returns the first
    result with ``replayed: true``; a concurrent repeat waits for the first
    to finish. The same key with a different request is a ValueError. A
    call that booked nothing and holds nothing isn't remembered, so
    retrying it tries again.

    When the remembered result has bookings a seller is holding for
    approval, or bookings whose outcome is unknown (no answer came back),
    a repeat runs ``resume`` on it (re-submitting or confirming those
    requests) instead of booking again, and remembers what that returns.
    Without a key, ``book`` always runs; if a booking is held or
    unconfirmed, a key is generated and returned (``idempotency_key``) so
    the caller can follow it up later.
    """
    if not idempotency_key:
        result = await book()
        if _has_open_bookings(result) and resume is not None:
            key = f"auto-{uuid.uuid4().hex}"
            result = {**result, "idempotency_key": key}
            _remember(key, fingerprint, result)
        return result
    entry = _KEY_LOCKS.setdefault(idempotency_key, _KeyLock())
    entry.users += 1
    try:
        async with entry.lock:
            now = time.monotonic()
            for key in [k for k, (_, exp, _) in _BOOKED_BY_KEY.items() if exp <= now]:
                _BOOKED_BY_KEY.pop(key, None)
            prior = _BOOKED_BY_KEY.get(idempotency_key)
            if prior is not None:
                if prior[0] != fingerprint:
                    raise ValueError(
                        f"idempotency_key {idempotency_key!r} was already used for a "
                        "different booking"
                    )
                result = prior[2]
                if _has_open_bookings(result) and resume is not None:
                    result = await resume(result)
                    _remember(idempotency_key, fingerprint, result)
                return {**result, "replayed": True}
            result = await book()
            if _has_commitments(result):
                _remember(idempotency_key, fingerprint, result)
            return result
    finally:
        entry.users -= 1
        if entry.users == 0 and _KEY_LOCKS.get(idempotency_key) is entry:
            del _KEY_LOCKS[idempotency_key]
