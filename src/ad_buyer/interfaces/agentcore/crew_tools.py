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


# A number as written: comma, space or dot thousands groups ("250,000",
# "250 000", "1.250.000"), or a plain number with an optional decimal part.
_NUMBER = r"\d{1,3}(?:[ .,]\d{3})+(?:[.,]\d+)?(?!\d)|\d+(?:[.,]\d+)?"
_MULTIPLIERS = {
    "k": 1_000,
    "thousand": 1_000,
    "m": 1_000_000,
    "mm": 1_000_000,
    "million": 1_000_000,
    "bn": 1_000_000_000,
    "billion": 1_000_000_000,
}
_AMOUNT_RE = re.compile(
    r"(?<![\w.,])(" + _NUMBER + r")(?:\s*(k|mm|m|bn|million|thousand|billion)\b)?",
    re.IGNORECASE,
)
# Every active ISO 4217 currency code. USD is never assumed when one of the
# others is next to the amount or written elsewhere in the brief.
_ISO_4217 = frozenset(
    """
    AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB
    BRL BSD BTN BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP
    DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF
    IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK
    LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN
    NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF
    SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND
    TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VED VES VND VUV WST XAF XCD XCG XOF
    XPF YER ZAR ZMW ZWG
    """.split()
)
# Codes that are also everyday words, names or ad-tech terms ("all", "top",
# "SSP", "TTD", "NPR", "CNY" for Chinese New Year, "IRR" for rate of return).
# They count as a currency only in capitals right next to an amount ("50k
# TOP"), never elsewhere in the brief, so "$50k across ALL CTV inventory" or
# "a CNY push via the SSP" still plan in USD.
_CODE_WORDS = frozenset(
    """
    ALL AMD BAM BOB BTN CNY COP CUP CVE GEL IRR MAD MOP NPR PEN PHP RON SDG SOS
    SSP SVC TMT TOP TRY TTD
    """.split()
)
_CURRENCY_CODES = (
    "(?:"
    + "|".join(sorted(c.lower() for c in _ISO_4217 - _CODE_WORDS))
    + "|(?-i:"
    + "|".join(sorted(_CODE_WORDS))
    + "))"
)
_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR"}
# Currencies a symbol can stand for. "$" alone means USD, but an ISO code
# next to it ("$50,000 CAD", "CAD $50,000") or a prefix ("C$50,000") says
# which dollar; a code a symbol can't stand for ("€50,000 USD") is a conflict.
_SYMBOL_COMPATIBLE = {
    "$": {"USD", "CAD", "AUD", "NZD", "HKD", "SGD", "MXN", "BRL"},
    "¥": {"JPY", "CNY"},
}
# Letters written onto a "$", in any case: US$, C$, A$, NZ$, HK$, S$, MX$, R$,
# NT$. Letters that aren't a known prefix ("X$") still mean the dollar isn't
# plainly USD, so the buyer is asked.
_DOLLAR_PREFIXES = {
    "US": "USD",
    "C": "CAD",
    "CA": "CAD",
    "CAN": "CAD",
    "CDN": "CAD",
    "NT": "TWD",
    "A": "AUD",
    "AU": "AUD",
    "NZ": "NZD",
    "HK": "HKD",
    "S": "SGD",
    "SG": "SGD",
    "MX": "MXN",
    "R": "BRL",
}
# Short words that can sit right before a "$" with no space ("total of$50k").
_NOT_A_PREFIX = frozenset({"an", "at", "by", "for", "in", "is", "of", "on", "or", "to"})
_DOLLAR_PREFIX = r"(?<![A-Za-z])[A-Za-z]{1,3}(?=\$)"
_CURRENCY_WORDS = {"dollar": "USD", "dollars": "USD", "euro": "EUR", "euros": "EUR"}
# A currency just before the amount: a symbol ("$"), a code ("CAD"), both
# ("CAD $"), or a prefixed dollar ("C$").
_CURRENCY_BEFORE = re.compile(
    r"(?:\b(?P<code>" + _CURRENCY_CODES + r")\b\s*(?P<code_sym>[$€£¥₹])?"
    r"|(?P<prefix>" + _DOLLAR_PREFIX + r")?(?P<sym>[$€£¥₹]))\s*$",
    re.IGNORECASE,
)
# A currency just after the amount: "50k CAD", "$50k (CAD)", "$50k in CAD",
# "50k dollars".
_CURRENCY_AFTER = re.compile(
    r"^\s*(?:(?:\(\s*|in\s+)?\b(" + _CURRENCY_CODES + r")\b\s*\)?|(dollars?|euros?)\b)",
    re.IGNORECASE,
)
# Elsewhere in the brief: a currency code in capitals ("billed in PLN"), or a
# qualified dollar ("Canadian dollars", "NT$"). Either means a bare "$" or
# "dollars" can't be taken as USD.
_CODE_IN_BRIEF = re.compile(r"\b[A-Z]{3}\b")
_WORD_BEFORE_DOLLARS = re.compile(
    r"(?:\b([A-Za-z]+)\s+)?\b([A-Za-z][A-Za-z.]*)\s+dollars?\b", re.IGNORECASE
)
_PREFIXED_DOLLAR = re.compile(_DOLLAR_PREFIX + r"\$")
# Words before "dollars" that don't name another currency.
_USD_WORDS = frozenset({"us", "u.s.", "usd", "american"})
_PLAIN_WORDS = frozenset(
    """
    ad ads additional advertising all budget campaign ctv digital display extra
    gross in incremental marketing media more net of our paid search social
    spend the their total tv video working your
    """.split()
)
# "budget of", "spend:", "total", optionally with a currency in between.
_LABEL_BEFORE = re.compile(
    r"\b(?:budget|spend|total)\s*(?:of|is|=|:)?\s*(?:\b"
    + _CURRENCY_CODES
    + r"\b\s*)?(?:"
    + _DOLLAR_PREFIX
    + r")?(?:[$€£¥₹])?\s*$",
    re.IGNORECASE,
)
# How far before an amount its currency ("CAD c$") or label ("total spend of
# USD $") can start.
_BEFORE_WINDOW = 40
_LABEL_AFTER = re.compile(r"^\s*(?:budget|total)\b", re.IGNORECASE)
# A unit price is not a budget: "$12 CPM", "$15 CPMs", "$15/CPM",
# "$15 per thousand" (after the amount), or "CPM up to $15" (shortly
# before it, with no budget/spend word in between).
_PRICE_UNIT = r"\b(?:e?cpm|cpcv|cpc|cpa|cpv)s?\b"
_PRICE_AFTER = re.compile(
    r"^\s*(?:(?:/|per|a)\s*)?(?:" + _PRICE_UNIT + r"|(?:thousand|mille|1,?000)\b)",
    re.IGNORECASE,
)
_PRICE_BEFORE = re.compile(_PRICE_UNIT + r"(?:(?!budget|spend)[^$\d]){0,15}\$?\s*$", re.IGNORECASE)
# A rate per period is not the total: "$50 per day", "$5k/week", "$1,000 a month".
_RATE_AFTER = re.compile(
    r"^\s*(?:(?:/|per|a|an|each)\s*(?:day|week|month|year|quarter|hour)\b"
    r"|(?:daily|weekly|monthly|yearly|annually)\b)",
    re.IGNORECASE,
)
# An amount of something else: volume, time, people, percentages.
_OTHER_UNIT_AFTER = re.compile(
    r"^\s*(?:%|(?:impressions?|imps?|views?|plays?|spots?|grps?|weeks?|days?|months?|"
    r"years?|hours?|users?|people|households?|sellers?|deals?|percent)\b)",
    re.IGNORECASE,
)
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


def _number_value(text: str) -> float | None:
    """The value of a number as written, or None when it's ambiguous.

    Unambiguous: comma thousands ("250,000", "1,250,000.50"), space
    thousands ("250 000"), two or more dot groups ("1.250.000"), and plain
    decimals ("2.5", "12.75"). Ambiguous, so the buyer is asked: a single
    dot group ("250.000" is 250 or 250,000) and a decimal comma ("1,5").
    """
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", text):
        return float(text.replace(",", ""))
    if re.fullmatch(r"\d{1,3}(?: \d{3})+", text):
        return float(text.replace(" ", ""))
    if re.fullmatch(r"\d{1,3}(?:\.\d{3}){2,}(?:,\d+)?", text):
        return float(text.replace(".", "").replace(",", "."))
    if re.fullmatch(r"\d+", text):
        return float(text)
    if re.fullmatch(r"\d+\.\d+", text) and not re.fullmatch(r"\d{1,3}\.\d{3}", text):
        return float(text)
    return None


def _price_named_before(prompt: str, pos: int) -> bool:
    """True for "CPM up to $15": a price word just before, not owned by another amount.

    In "$15 CPMs on a $200k campaign" the CPM belongs to $15, so $200k is
    not a price.
    """
    m = _PRICE_BEFORE.search(prompt, 0, pos)
    if m is None:
        return False
    return not re.search(r"\d\s*[kKmM]?\s*(?:/\s*|per\s+)?$", prompt[: m.start()])


def _amount_currency(sym: re.Match | None, code_after: re.Match | None) -> tuple[str | None, bool]:
    """The currency written around an amount, and whether it was written as a code.

    ``(currency, explicit)``: currency is None when there isn't one; explicit
    is True when an ISO code or a dollar prefix names it, rather than a bare
    symbol or "dollars". An ISO code (before or after the amount) or a dollar
    prefix says which currency a symbol means, so "$50,000 CAD" is CAD, not
    USD. Codes that disagree with each other or with the symbol ("CAD $50,000
    USD", "€50,000 USD"), and letters on a "$" that aren't a known prefix
    ("X$50k"), give a currency that isn't USD, so the buyer is asked.
    """
    symbol = None
    codes: set[str] = set()
    if sym:
        symbol = sym.group("code_sym") or sym.group("sym")
        if sym.group("code"):
            codes.add(sym.group("code").upper())
        prefix = sym.group("prefix")
        if prefix and prefix.lower() not in _NOT_A_PREFIX:
            codes.add(_DOLLAR_PREFIXES.get(prefix.upper(), f"{prefix}$"))
    if code_after and code_after.group(1):
        codes.add(code_after.group(1).upper())
    explicit = bool(codes)  # so far only codes and prefixes, not words
    if code_after and code_after.group(2):
        word_currency = _CURRENCY_WORDS.get(code_after.group(2).lower())
        if word_currency and not (symbol == "$" and codes):
            codes.add(word_currency)
    if not codes:
        return (_CURRENCY_SYMBOLS.get(symbol) if symbol else None), False
    if len(codes) > 1:
        return "/".join(sorted(codes)), explicit
    (code,) = codes
    if symbol and code not in _SYMBOL_COMPATIBLE.get(symbol, {_CURRENCY_SYMBOLS[symbol]}):
        return f"{_CURRENCY_SYMBOLS[symbol]}/{code}", explicit
    return code, explicit


def _other_currencies(prompt: str) -> list[str]:
    """Signs anywhere in the brief of a currency other than USD.

    A currency code in capitals ("billed in PLN"), a dollar qualified by a
    word that isn't US ("Canadian dollars"), or letters on a "$" that don't
    make it US$ ("NT$", "c$"). With any of these, a bare "$" or "dollars"
    can't be read as USD.
    """
    found = [c for c in _CODE_IN_BRIEF.findall(prompt) if c in _ISO_4217 - _CODE_WORDS - {"USD"}]
    for m in _WORD_BEFORE_DOLLARS.finditer(prompt):
        first, word = m.group(1), m.group(2)
        if word.lower() in _USD_WORDS | _PLAIN_WORDS or word.lower() in _MULTIPLIERS:
            continue
        # Keep a two-word name whole: "Hong Kong dollars", "New Zealand dollars".
        named = first and first[0].isupper() and word[0].isupper()
        found.append(m.group(0) if named else m.group(0)[m.start(2) - m.start() :])
    for m in _PREFIXED_DOLLAR.finditer(prompt):
        letters = m.group(0)[:-1]
        if letters.upper() != "US" and letters.lower() not in _NOT_A_PREFIX:
            found.append(m.group(0))
    return list(dict.fromkeys(found))


def _money_amounts(prompt: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Every money amount in the prompt that could be the budget, plus rates.

    Money means a currency (symbol, ISO code, "dollars") or the word budget,
    spend or total next to the number. Unit prices ("$12 CPM", "$15/CPM",
    "$15 per thousand", "CPM up to $15"), amounts of something else ("500k
    impressions", "4 weeks") and rates per period ("$50 per day") are left
    out; rates are returned separately so a refusal can name them.
    """
    amounts: list[dict[str, Any]] = []
    rates: list[str] = []
    for m in _AMOUNT_RE.finditer(prompt):
        after = prompt[m.end() :]
        # Only the text just before the amount can hold its currency or label;
        # searching a window keeps a prompt with many amounts fast.
        sym = _CURRENCY_BEFORE.search(prompt, max(0, m.start() - _BEFORE_WINDOW), m.start())
        code_after = _CURRENCY_AFTER.match(after)
        currency, explicit = _amount_currency(sym, code_after)
        rest = after[code_after.end() :] if code_after else after
        label = _LABEL_BEFORE.search(prompt, max(0, m.start() - _BEFORE_WINDOW), m.start())
        labelled = bool(label or _LABEL_AFTER.match(rest))
        if not (currency or labelled):
            continue
        # The amount as written in the prompt, with its currency.
        text = prompt[
            sym.start() if sym else m.start() : m.end() + (code_after.end() if code_after else 0)
        ].strip()
        if _PRICE_AFTER.match(rest) or _OTHER_UNIT_AFTER.match(rest):
            continue
        if not labelled and _price_named_before(prompt, m.start()):
            continue
        rate = _RATE_AFTER.match(rest)
        if rate:
            rest_start = m.end() + (code_after.end() if code_after else 0)
            start = sym.start() if sym else m.start()
            rates.append(prompt[start : rest_start + rate.end()].strip())
            continue
        value = _number_value(m.group(1))
        if value is not None:
            value *= _MULTIPLIERS.get((m.group(2) or "").lower(), 1)
        amounts.append(
            {
                "text": text,
                "value": value,
                "currency": currency or "USD",
                # USD by a code or prefix (USD, US$), not by a bare "$" or none.
                "explicit": explicit,
                "labelled": labelled,
            }
        )
    return amounts, rates


def _parse_budget_detail(prompt: str) -> tuple[float | None, str | None]:
    """The budget stated in the prompt, or why it can't be read: ``(budget, error)``.

    The amount labelled budget/spend/total wins over other money amounts.
    When it's still unclear which amount is the budget, the amount is
    written ambiguously, or it isn't in USD, the buyer is asked instead of
    a budget being guessed. ``(None, None)`` means no budget was stated.
    """
    amounts, rates = _money_amounts(prompt)
    pool = [a for a in amounts if a["labelled"]] or amounts
    if not pool:
        if rates:
            return None, (
                f"The request gives a rate ({', '.join(rates)}) but no total budget. "
                'Say the total to spend, for example "$250K total".'
            )
        return None, None
    unclear = [a["text"] for a in pool if a["value"] is None]
    if unclear:
        return None, (
            f"Can't tell what amount {', '.join(unclear)} is. Write the budget with "
            'comma thousands, for example "250,000" or "$250K".'
        )
    foreign = [a["text"] for a in pool if a["currency"] != "USD"]
    if foreign:
        return None, (
            f"Only USD budgets are supported here; the request gives {', '.join(foreign)}. "
            "Restate the budget in USD."
        )
    assumed = [a["text"] for a in pool if not a["explicit"]]
    others = _other_currencies(prompt) if assumed else []
    if others:
        return None, (
            f"Only USD budgets are supported here; the request gives {', '.join(assumed)} "
            f"but also mentions {', '.join(others)}. Restate the budget in USD, for "
            'example "$250,000 USD".'
        )
    values = sorted({a["value"] for a in pool if a["value"] and a["value"] > 0})
    if not values:
        return None, None
    if len(values) > 1:
        return None, (
            f"The request gives more than one amount ({', '.join(a['text'] for a in pool)}). "
            'Say which is the budget, for example "budget $250K".'
        )
    return values[0], None


def _parse_budget(prompt: str) -> float | None:
    """The budget stated in the prompt, or None (see ``_parse_budget_detail``)."""
    return _parse_budget_detail(prompt)[0]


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
    """The flight stated in the prompt, or None (see ``_parse_flight_detail``)."""
    return _parse_flight_detail(prompt, today)[0]


def _parse_flight_detail(prompt: str, today: date) -> tuple[tuple[date, date] | None, str | None]:
    """The flight stated in the prompt, or why it can't be used: ``(flight, error)``.

    Understands an ISO date range ("2027-02-01 to 2027-03-31"), a quarter
    with or without a year ("Q1 2027", "Q1'27", "Q3"), and a month with or
    without a year ("March 2027", "in June"). Without a year, the next
    quarter or month that hasn't ended is used. An ISO range with an
    invalid date, or that ends before it starts, is refused with a reason
    rather than replaced with a default. ``(None, None)``: no flight stated.
    """
    m = _DATE_RANGE.search(prompt)
    if m:
        try:
            start, end = date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
        except ValueError:
            return None, (
                f"The flight {m.group(0)} has a date that doesn't exist. "
                "Give real dates as YYYY-MM-DD."
            )
        if start > end:
            return None, (
                f"The flight {m.group(0)} ends before it starts. Give the start date first."
            )
        return (start, end), None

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
        return _upcoming(start, _month_end(year, 3 * q), today, bool(year_text)), None

    m = _MONTH_WITH_YEAR.search(prompt) or _MONTH_AFTER_PREP.search(prompt)
    if m:
        month = 1 + [name[:3] for name in _MONTHS].index(m.group(1).lower()[:3])
        year_text = m.group(2) if m.re is _MONTH_WITH_YEAR else None
        year = int(year_text) if year_text else today.year
        flight = _upcoming(date(year, month, 1), _month_end(year, month), today, bool(year_text))
        return flight, None

    return None, None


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
    error: str | list[str],
    assumptions: list[str],
    total_budget: float | None = None,
) -> dict[str, Any]:
    """A plan refused before the crews run, with the reason(s)."""
    return {
        "campaign_name": brief.get("name") or prompt[:120],
        "total_budget": total_budget,
        "flight": flight,
        "status": "validation_failed",
        "approval_required": True,
        "errors": [error] if isinstance(error, str) else list(error),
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
    parse_errors: list[str] = []

    budget, budget_error = _parse_budget_detail(prompt)
    if budget_error:
        parse_errors.append(budget_error)

    flight, flight_error = _parse_flight_detail(prompt, today)
    if flight_error:
        parse_errors.append(flight_error)
    if flight is None and not flight_error:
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

    brief: dict[str, Any] = {
        "name": prompt[:120],
        "objectives": ["awareness", "consideration"],
        "budget": budget,
        "start_date": flight[0].isoformat() if flight else None,
        "end_date": flight[1].isoformat() if flight else None,
        "target_audience": audience,
        "assumptions": assumptions,
    }
    if parse_errors:
        # Why the request can't be planned as written; not a brief field.
        brief["parse_errors"] = parse_errors
    return brief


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
    parse_errors = list(brief.pop("parse_errors", None) or [])
    try:
        budget_ok = float(brief.get("budget") or 0) > 0
    except (TypeError, ValueError):
        budget_ok = False
    flight = f"{brief.get('start_date')} to {brief.get('end_date')}"
    if parse_errors:
        # The request states a budget or flight that can't be read safely:
        # ask, rather than plan a guess.
        return _validation_failed(brief, prompt, flight, parse_errors, assumptions)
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
