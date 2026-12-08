"""Campaign planning for the Buyer AgentCore HTTP runtime.

Calls DealBookingFlow directly (in-process, same as CLI mode).
The inner PortfolioCrew uses its own LLM call to extract campaign
parameters from the natural language prompt and allocate budget.

Architecture:
    http_main.py → run_campaign_plan(prompt) → DealBookingFlow (in-process)
                                                     ↓
                                                PortfolioCrew (Bedrock LLM)
                                                     ↓
                                                Channel specialists (parallel)
                                                     ↓
                                                Recommendations (awaiting approval)

This file lives in the agentcore interface directory so it doesn't modify
the community-maintained agent/crew code.
"""

import calendar
import json
import logging
import os
import re
from datetime import date
from typing import Any

logger = logging.getLogger(__name__)


_AMOUNT = r"(\d[\d,]*(?:\.\d+)?)\s*(k|mm|m|million|thousand)?\b"
_MULTIPLIERS = {
    "k": 1_000,
    "thousand": 1_000,
    "m": 1_000_000,
    "mm": 1_000_000,
    "million": 1_000_000,
}
_BUDGET_PATTERNS = (
    # "$250,000", "$2.5K", "$1.5 million"
    re.compile(r"\$\s*" + _AMOUNT, re.IGNORECASE),
    # "budget of 250k", "spend: $40,000", "budget is 1.2M"
    re.compile(r"\b(?:budget|spend)\s*(?:of|is|:)?\s*(?:usd\s*)?\$?\s*" + _AMOUNT, re.IGNORECASE),
    # "500k budget", "75,000 USD budget"
    re.compile(_AMOUNT + r"\s*(?:usd\s+|dollars?\s+)?budget\b", re.IGNORECASE),
)
# A unit price is not a budget: "$12 CPM" (price word after the amount) or
# "CPM up to $15" (price word shortly before it, with no budget/spend word
# in between).
_PRICE_UNIT = r"\b(?:e?cpm|cpcv|cpc|cpa|cpv)\b"
_PRICE_AFTER = re.compile(r"\s*" + _PRICE_UNIT, re.IGNORECASE)
_PRICE_BEFORE = re.compile(_PRICE_UNIT + r"(?:(?!budget|spend)[^$\d]){0,15}\$?\s*$", re.IGNORECASE)
_ISO_DATE = r"(\d{4}-\d{2}-\d{2})"
_DATE_RANGE = re.compile(_ISO_DATE + r"\s*(?:to|through|until|-|–|—)\s*" + _ISO_DATE, re.IGNORECASE)
_QUARTER = re.compile(r"\bQ([1-4])(?:\s*(?:FY\s*)?'?(\d{4}|\d{2})\b)?", re.IGNORECASE)
_MONTHS = (
    "january february march april may june july august september october november december"
).split()
# Full names, "sept", and three-letter abbreviations (longest first).
_MONTH_NAME = "(" + "|".join([*_MONTHS, "sept", *(m[:3] for m in _MONTHS)]) + r")\.?"
# A month counts only with a year after it ("March 2027") or a preposition
# before it ("in June"), so a word like "may" in "this may work" doesn't.
_MONTH_WITH_YEAR = re.compile(r"\b" + _MONTH_NAME + r"\s+(\d{4})\b", re.IGNORECASE)
_MONTH_AFTER_PREP = re.compile(
    r"\b(?:in|during|for|throughout|across)\s+" + _MONTH_NAME + r"(?!\w)", re.IGNORECASE
)


def _parse_budget(prompt: str) -> float | None:
    """The budget stated in the prompt, or None when it doesn't state one.

    Only amounts marked as money count: a ``$`` sign, or the word budget or
    spend next to the number. "500k impressions" is not a budget, and
    neither is a unit price such as "$12 CPM" or "CPM up to $15".
    """
    for pattern in _BUDGET_PATTERNS:
        # Only a bare "$" amount can be a price named just before it; an
        # amount next to the word budget or spend is the budget.
        bare_dollar = pattern is _BUDGET_PATTERNS[0]
        for m in pattern.finditer(prompt):
            if _PRICE_AFTER.match(prompt, m.end()):
                continue
            if bare_dollar and _PRICE_BEFORE.search(prompt, 0, m.start(1)):
                continue
            amount = float(m.group(1).replace(",", ""))
            amount *= _MULTIPLIERS.get((m.group(2) or "").lower(), 1)
            if amount > 0:
                return amount
    return None


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _upcoming(start: date, end: date, today: date, year_given: bool) -> tuple[date, date]:
    """Move a yearless period to its next occurrence that hasn't ended.

    A period that has already begun starts today rather than in the past.
    A period with a year that has already ended is returned unchanged, so
    the caller can refuse it instead of planning a backwards flight.
    """
    if not year_given and end < today:
        start = start.replace(year=start.year + 1)
        end = end.replace(year=end.year + 1)
    if end < today:
        return start, end
    return max(start, today), end


def _parse_flight(prompt: str, today: date) -> tuple[date, date] | None:
    """The flight stated in the prompt, or None when it doesn't state one.

    Understands an ISO date range ("2027-02-01 to 2027-03-31"), a quarter
    with or without a year ("Q1 2027", "Q1'27", "Q3"), and a month with or
    without a year ("March 2027", "in June"). Without a year, the next
    quarter or month that hasn't ended is used.
    """
    m = _DATE_RANGE.search(prompt)
    if m:
        start, end = date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
        if start <= end:
            return start, end

    m = _QUARTER.search(prompt)
    if m:
        q = int(m.group(1))
        year_text = m.group(2)
        if not year_text:
            year = today.year
        elif len(year_text) == 2:
            year = 2000 + int(year_text)
        else:
            year = int(year_text)
        start = date(year, 3 * q - 2, 1)
        return _upcoming(start, _month_end(year, 3 * q), today, bool(year_text))

    m = _MONTH_WITH_YEAR.search(prompt) or _MONTH_AFTER_PREP.search(prompt)
    if m:
        month = 1 + [name[:3] for name in _MONTHS].index(m.group(1).lower()[:3])
        year_text = m.group(2) if m.re is _MONTH_WITH_YEAR else None
        year = int(year_text) if year_text else today.year
        return _upcoming(date(year, month, 1), _month_end(year, month), today, bool(year_text))

    return None


def _flight_has_ended(end_date: Any, today: date | None = None) -> bool:
    """True when ``end_date`` is a date before today. Unparseable is not ended."""
    try:
        end = date.fromisoformat(str(end_date))
    except (TypeError, ValueError):
        return False
    return end < (today or date.today())


def _validation_failed(
    brief: dict,
    prompt: str,
    flight: str,
    error: str,
    assumptions: list[str],
    total_budget: float | None = None,
) -> dict[str, Any]:
    """A plan refused before the crews run, with the reason."""
    return {
        "campaign_name": brief.get("name") or prompt[:120],
        "total_budget": total_budget,
        "flight": flight,
        "status": "validation_failed",
        "approval_required": True,
        "errors": [error],
        **({"assumptions": assumptions} if assumptions else {}),
    }


def _next_quarter(today: date) -> tuple[date, date]:
    """The next full calendar quarter after today."""
    q = (today.month - 1) // 3 + 2
    year = today.year + (q > 4)
    q = q - 4 if q > 4 else q
    return date(year, 3 * q - 2, 1), _month_end(year, 3 * q)


def _parse_brief_from_prompt(prompt: str, today: date | None = None) -> dict:
    """Extract structured brief fields from a natural language prompt.

    The DealBookingFlow's PortfolioCrew needs a structured brief as input —
    it allocates budget *within* the brief, it doesn't re-extract from text.
    This function pulls the concrete numbers (budget, dates) so the
    PortfolioCrew gets the right inputs to reason over.

    This is input parsing, not decision-making — same as parsing a JSON
    payload. The LLM inside PortfolioCrew does the actual planning.

    ``budget`` is None when the prompt states none: the caller must not
    invent one. A missing flight defaults to the next full calendar quarter,
    and that is recorded in ``assumptions``.
    """
    today = today or date.today()
    assumptions: list[str] = []

    flight = _parse_flight(prompt, today)
    if flight is None:
        flight = _next_quarter(today)
        assumptions.append(
            f"No flight dates in the request; using the next full quarter "
            f"({flight[0].isoformat()} to {flight[1].isoformat()})."
        )

    # Audience
    audience = "general"
    am = re.search(r"targeting\s+(.+?)(?:\.|,|$)", prompt, re.IGNORECASE)
    if am:
        audience = am.group(1).strip()

    return {
        "name": prompt[:120],
        "objectives": ["awareness", "consideration"],
        "budget": _parse_budget(prompt),
        "start_date": flight[0].isoformat(),
        "end_date": flight[1].isoformat(),
        "target_audience": audience,
        "assumptions": assumptions,
    }


def run_campaign_plan(prompt: str, brief: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the DealBookingFlow planning stages with the given prompt.

    The brief can be pre-extracted by a lightweight LLM call in http_main.py,
    or this function will use the prompt directly as the campaign name
    and let the inner PortfolioCrew handle extraction.

    Args:
        prompt: Natural language campaign planning request.
        brief: Pre-extracted campaign brief dict (from Haiku/Nova Lite).
               If None, a minimal brief is constructed from the prompt.

    Returns:
        Dict with campaign plan, budget allocations, recommendations,
        and approval_required=True.
    """
    from ad_buyer.clients.opendirect_client import OpenDirectClient
    from ad_buyer.flows.deal_booking_flow import DealBookingFlow
    from ad_buyer.models.flow_state import BookingState

    # Override buyer settings to use Bedrock instead of Anthropic.
    bedrock_model = os.environ.get(
        "DEFAULT_LLM_MODEL",
        "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    )
    from ad_buyer.config.settings import settings as buyer_settings

    buyer_settings.manager_llm_model = bedrock_model
    buyer_settings.default_llm_model = bedrock_model

    # Use pre-extracted brief or parse one from the prompt
    if brief is None:
        brief = _parse_brief_from_prompt(prompt)

    # Ensure target_audience is a dict (LLM may return a string)
    if isinstance(brief.get("target_audience"), str):
        brief["target_audience"] = {"description": brief["target_audience"]}

    # Ensure objectives is a list
    if isinstance(brief.get("objectives"), str):
        brief["objectives"] = [brief["objectives"]]

    # Never invent a budget: a plan must spend what the buyer asked for.
    assumptions = list(brief.pop("assumptions", None) or [])
    try:
        budget_ok = float(brief.get("budget") or 0) > 0
    except (TypeError, ValueError):
        budget_ok = False
    flight = f"{brief.get('start_date')} to {brief.get('end_date')}"
    if not budget_ok:
        return _validation_failed(
            brief,
            prompt,
            flight,
            'No budget found in the request. Say how much to spend, for example "$250K".',
            assumptions,
        )

    # Never plan a flight that is already over.
    if _flight_has_ended(brief.get("end_date")):
        return _validation_failed(
            brief,
            prompt,
            flight,
            f"The requested flight ({flight}) has already ended. Give dates that "
            "haven't passed yet.",
            assumptions,
            total_budget=float(brief["budget"]),
        )

    logger.info("Campaign brief: %s", json.dumps(brief, default=str))

    # Create client — dummy URL since seller is a separate AgentCore runtime
    seller_url = os.environ.get("SELLER_AGENT_URL", "http://localhost:8001")
    client_url = "http://localhost:9999" if seller_url.startswith("arn:") else seller_url
    client = OpenDirectClient(base_url=client_url)

    flow = DealBookingFlow(client)
    try:
        flow.state = BookingState(campaign_brief=brief)
    except AttributeError:
        flow._state = BookingState(campaign_brief=brief)

    # Run the flow — PortfolioCrew does the LLM-based budget allocation
    flow.kickoff()

    # Build response from flow state — planning only, no booking
    response: dict[str, Any] = {
        "campaign_name": brief["name"],
        "total_budget": brief["budget"],
        "flight": f"{brief['start_date']} to {brief['end_date']}",
        "status": flow.state.execution_status.value,
        "approval_required": True,
    }

    if flow.state.budget_allocations:
        response["budget_allocations"] = {
            ch: {
                "budget": alloc.budget,
                "percentage": alloc.percentage,
                "rationale": alloc.rationale,
            }
            for ch, alloc in flow.state.budget_allocations.items()
        }

    if flow.state.pending_approvals:
        response["recommendations"] = [
            {
                "product_id": rec.product_id,
                "product_name": rec.product_name,
                "channel": rec.channel,
                "publisher": rec.publisher,
                "impressions": rec.impressions,
                "cpm": rec.cpm,
                "cost": rec.cost,
            }
            for rec in flow.state.pending_approvals
        ]

    if flow.state.audience_coverage_estimates:
        response["audience_coverage"] = flow.state.audience_coverage_estimates

    if flow.state.audience_gaps:
        response["audience_gaps"] = flow.state.audience_gaps

    if flow.state.errors:
        response["errors"] = flow.state.errors

    if assumptions:
        response["assumptions"] = assumptions

    return response
