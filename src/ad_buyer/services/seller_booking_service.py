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

import logging
import sqlite3
from datetime import date
from typing import Any

from ..flows.deal_booking_flow import _PRICING_MEDIA_TYPE_MAP
from ..orchestration.multi_seller import (
    DealParams,
    InventoryRequirements,
    MultiSellerOrchestrator,
)
from ..registry.models import AgentCard, TrustLevel

logger = logging.getLogger(__name__)

VALID_DEAL_TYPES = ("PG", "PD", "PA")


def _flight_date(name: str, value: str) -> date:
    """Parse a required flight date, as the quote request will send it."""
    if not value or not value.strip():
        raise ValueError(f"{name} is required (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"{name} must be a date in YYYY-MM-DD form, got {value!r}") from None


class FixedSellers:
    """Discovery over seller URLs the caller named explicitly."""

    def __init__(self, seller_urls: list[str]):
        self._urls = [u.strip().rstrip("/") for u in seller_urls if u and u.strip()]

    async def discover_sellers(
        self, capabilities_filter: list[str] | None = None
    ) -> list[AgentCard]:
        return [
            AgentCard(agent_id=url, name=url, url=url, trust_level=TrustLevel.VERIFIED)
            for url in self._urls
        ]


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

    ``media_type`` takes the buyer vocabulary (display, video, mobile, ctv,
    linear_tv); the wire value is the shared pricing MediaType, mapped the
    way DealBookingFlow maps it. ``max_cpm`` is a ceiling only: it is NOT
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
    channel = (media_type or "display").strip().lower()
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
        media_type=_PRICING_MEDIA_TYPE_MAP.get(channel, "digital"),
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
    """Book the best quotes within ``budget`` and record them locally."""
    if budget <= 0:
        raise ValueError("budget must be greater than 0")
    if max_deals < 1:
        raise ValueError("max_deals must be at least 1")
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
        booked.append(
            {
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
                "local_record_id": _record_deal(store, deal, seller_url, seller_id),
            }
        )
    return {
        "booked": booked,
        "failed": result.selection.failed_bookings,
        "total_spend": result.selection.total_spend,
        "remaining_budget": result.selection.remaining_budget,
        "sellers": len(result.discovered_sellers),
        "quote_errors": [f"{r.seller_id}: {r.error}" for r in result.quote_results if r.error],
    }
