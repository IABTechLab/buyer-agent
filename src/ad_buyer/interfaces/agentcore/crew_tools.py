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
import math
import os
import re
from datetime import date, timedelta
from typing import Any

logger = logging.getLogger(__name__)


# A number as written: comma, space or dot thousands groups ("250,000",
# "250 000", "1.250.000"), or a plain number with an optional decimal part.
_NUMBER = r"\d{1,3}(?:[ .,]\d{3})+(?:[.,]\d+)?(?!\d)|\d+(?:[.,]\d+)?"
_MULTIPLIERS = {
    "k": 1_000,
    "thousand": 1_000,
    "thousands": 1_000,
    "thou": 1_000,
    "grand": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "m": 1_000_000,
    "mm": 1_000_000,
    "mn": 1_000_000,
    "mil": 1_000_000,
    "mio": 1_000_000,
    "million": 1_000_000,
    "millions": 1_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
    "b": 1_000_000_000,
    "bn": 1_000_000_000,
    "billion": 1_000_000_000,
    "billions": 1_000_000_000,
}
_AMOUNT_RE = re.compile(
    r"(?<![\w.,])("
    + _NUMBER
    + r")(?:\s*("
    + "|".join(sorted(_MULTIPLIERS, key=len, reverse=True))
    + r")\b)?",
    re.IGNORECASE,
)
# Below this a stated budget is almost certainly a misread amount ("$2.5
# mil" in a form the parser doesn't know), so the buyer is asked.
_MIN_BUDGET = 1_000
# The REST CampaignBrief allows a name of up to 100 characters.
_NAME_MAX = 100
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
# Code-words that aren't English or ad-tech terms may also be lowercase when
# they follow an amount directly ("50,000 php", "50k cny").
_LOWERCASE_AFTER_CODES = "php|cny|btn|cve|sdg|tmt"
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
_NOT_A_PREFIX = frozenset(
    {"an", "and", "at", "avg", "by", "for", "in", "is", "max", "min", "net", "of", "on", "or"}
    | {"per", "the", "to", "up", "via"}
)
_DOLLAR_PREFIX = r"(?<![A-Za-z0-9])[A-Za-z]{1,3}(?=\$)"
# Currency names. Any of these next to an amount ("50,000 pounds") makes it
# that currency; the unambiguous ones anywhere in the brief ("paid in
# rupees") mean a bare "$" can't be taken as USD.
_CURRENCY_NAMES = {
    "dollar": "USD",
    "dollars": "USD",
    "euro": "EUR",
    "euros": "EUR",
    "pound": "GBP",
    "pounds": "GBP",
    "sterling": "GBP",
    "quid": "GBP",
    "yen": "JPY",
    "yuan": "CNY",
    "renminbi": "CNY",
    "rmb": "CNY",
    "rupee": "INR",
    "rupees": "INR",
    "peso": "MXN",
    "pesos": "MXN",
    "franc": "CHF",
    "francs": "CHF",
    "krona": "SEK",
    "kronor": "SEK",
    "krone": "NOK",
    "kroner": "NOK",
    "reais": "BRL",
    "rand": "ZAR",
    "won": "KRW",
    "lira": "TRY",
    "lire": "TRY",
    "rouble": "RUB",
    "roubles": "RUB",
    "ruble": "RUB",
    "rubles": "RUB",
    "zloty": "PLN",
    "zlotys": "PLN",
    "zlotych": "PLN",
    "dirham": "AED",
    "dirhams": "AED",
    "riyal": "SAR",
    "riyals": "SAR",
    "rial": "IRR",
    "rials": "IRR",
    "baht": "THB",
    "ringgit": "MYR",
    "rupiah": "IDR",
    "shekel": "ILS",
    "shekels": "ILS",
    "dinar": "KWD",
    "dinars": "KWD",
    "forint": "HUF",
    "forints": "HUF",
    "koruna": "CZK",
    "naira": "NGN",
    "cedi": "GHS",
    "cedis": "GHS",
    "hryvnia": "UAH",
    "taka": "BDT",
    "shilling": "KES",
    "shillings": "KES",
    "tenge": "KZT",
    "kwacha": "ZMW",
    "bolivar": "VES",
    "bolivares": "VES",
    "bolívar": "VES",
    "bolívares": "VES",
    "colones": "CRC",
    "soles": "PEN",
    "loonie": "CAD",
    "loonies": "CAD",
    "toonies": "CAD",
    "leu": "RON",
    "lei": "RON",
    "leva": "BGN",
    "dong": "VND",
}
# Names that are also everyday words ("pound for pound", "we won", "Rand"
# as a name, "Euro" for the football tournament, "a yen for", a "lei" of
# flowers, shoe "soles"). They count next to an amount, or after "in" ("billed in
# pounds"), but not anywhere else.
_AMBIGUOUS_NAMES = frozenset(
    {"dollar", "dollars", "euro", "pound", "pounds", "quid", "rand", "won", "yen"}
    | {"dong", "lei", "leva", "soles", "loonies"}
)
_NAME_WORDS = "|".join(sorted(_CURRENCY_NAMES, key=len, reverse=True))
# A country or nationality that qualifies a dollar or "$": "Canadian
# dollars", "Canadian $50k", "50k dollars Canadian", "$50k (Canadian)".
_DOLLAR_NATIONS = {
    "canadian": "CAD",
    "canada": "CAD",
    "australian": "AUD",
    "australia": "AUD",
    "aussie": "AUD",
    "new zealand": "NZD",
    "kiwi": "NZD",
    "hong kong": "HKD",
    "singapore": "SGD",
    "singaporean": "SGD",
    "taiwan": "TWD",
    "taiwanese": "TWD",
    "new taiwan": "TWD",
    "mexican": "MXN",
    "mexico": "MXN",
    "brazilian": "BRL",
    "argentine": "ARS",
    "argentinian": "ARS",
    "chilean": "CLP",
    "colombian": "COP",
    "jamaican": "JMD",
    "bahamian": "BSD",
    "barbadian": "BBD",
    "belize": "BZD",
    "bermudian": "BMD",
    "brunei": "BND",
    "fijian": "FJD",
    "liberian": "LRD",
    "namibian": "NAD",
    "guyanese": "GYD",
    "trinidad": "TTD",
    "east caribbean": "XCD",
    "cayman": "KYD",
    "zimbabwe": "ZWG",
    "zimbabwean": "ZWG",
}
# Abbreviations, case-sensitive so ordinary words don't match ("Can $50k
# cover it?" is a question, so "Can" is only read glued to "$").
_NATION_ABBREVIATIONS = {"CDN": "CAD", "Cdn": "CAD", "AUS": "AUD", "Aus": "AUD", "Mex": "MXN"}
_NATION_WORDS = "|".join(sorted(_DOLLAR_NATIONS, key=len, reverse=True)).replace(" ", r"\s+")
_NATION_ABBREVS = "|".join(sorted(_NATION_ABBREVIATIONS, key=len, reverse=True))
# Short forms that qualify a dollar only when "dollars" or "funds" follows
# ("HK dollars", "NZ dollars", "CDN funds"); on their own after an amount
# they could be a place ("$50k CA and NY").
_DOLLAR_ABBREVIATIONS = {
    **_NATION_ABBREVIATIONS,
    "CA": "CAD",
    "CAN": "CAD",
    "AU": "AUD",
    "NZ": "NZD",
    "HK": "HKD",
    "SG": "SGD",
    "NT": "TWD",
    "MX": "MXN",
}
_DOLLAR_ABBREVS = "|".join(sorted(_DOLLAR_ABBREVIATIONS, key=len, reverse=True))
# Short forms that also count in lowercase, since none is an English word
# ("hk dollars", "cdn funds"); "ca" and "can" are words, so they don't.
_LOWERCASE_DOLLAR_ABBREVS = "hk|nz|sg|cdn|au|mx"
# What a nationality qualifies: "Canadian dollars", "Canadian funds".
_DOLLAR_WORD = r"(?:dollars?|funds)\b"
# Short prefixes that can stand apart from the "$" ("C $50k", "NZ $50k").
# "A", "S" and "R" are left out: "A $50k budget" is a sentence.
_SPACED_PREFIXES = "C|CA|CDN|AU|NZ|HK|SG|MX|NT"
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
    r"^\s*(?:"
    # A nationality only when it plainly qualifies the amount: "50k dollars
    # Canadian", "$50k (Canadian)", "$50k Canadian dollars", "$50k
    # Canadian." or "$50k Cdn.", but not "$250k Canadian sports campaign".
    r"(?:dollars?\s+\(?\s*(?P<n1>" + _NATION_WORDS + r")\b\s*\)?"
    r"|\(\s*(?P<n2>" + _NATION_WORDS + r"|(?-i:" + _NATION_ABBREVS + r"))"
    r"(?:\s+" + _DOLLAR_WORD + r")?\s*\)"
    # A short form in brackets only with the dollar word: "$50k (HK dollars)",
    # but "$250k (CA)" can be California.
    r"|\(\s*(?P<n6>(?-i:" + _DOLLAR_ABBREVS + r")|" + _LOWERCASE_DOLLAR_ABBREVS + r")"
    r"\s+" + _DOLLAR_WORD + r"\s*\)"
    r"|(?P<n3>"
    + _NATION_WORDS
    + r"|(?-i:"
    + _DOLLAR_ABBREVS
    + r")|"
    + _LOWERCASE_DOLLAR_ABBREVS
    + r")[\s-]+"
    + _DOLLAR_WORD
    + r"|(?P<n4>"
    + _NATION_WORDS
    + r")(?=\s*(?:[,.;:!?)]|$))"
    r"|(?-i:(?P<n5>" + _NATION_ABBREVS + r"))\b\.?)"
    # "50k CAD", "$50k (CAD)", "$50k in CAD"
    r"|(?:\(\s*|in\s+)?\b(?P<code>" + _CURRENCY_CODES + "|" + _LOWERCASE_AFTER_CODES + r")\b\s*\)?"
    # "50k dollars", "50,000 pounds", "50k Swiss francs"
    r"|\(?\s*(?-i:(?:[A-Z][a-z]+\s+){0,2})\b(?P<word>" + _NAME_WORDS + r")\b(?!['’]\w)\s*\)?"
    # A symbol written after the amount: "60k€", "50,000 £".
    # Not the "$" of the next amount ("line 5 $5 CPM").
    r"|(?P<after_sym>[$€£¥₹])(?!\s*\d)"
    r")",
    re.IGNORECASE,
)
# Elsewhere in the brief: a currency code in capitals ("billed in PLN"), or a
# qualified dollar ("Canadian dollars", "NT$"). Either means a bare "$" or
# "dollars" can't be taken as USD.
_CODE_IN_BRIEF = re.compile(r"\b[A-Z]{3}\b")
_PREFIXED_DOLLAR = re.compile(_DOLLAR_PREFIX + r"\$")
# "Canadian dollars", "Canadian $", "C $50k": a dollar that isn't US.
# Any other word before "dollars" ("programmatic dollars", "top dollar")
# leaves it USD.
_NATION_DOLLAR = re.compile(
    r"\b(?:"
    + _NATION_WORDS
    + r")[\s-]*(?:"
    + _DOLLAR_WORD
    + r"|\$)|(?:(?-i:\b(?:"
    + _DOLLAR_ABBREVS
    + r"))|\b(?:"
    + _LOWERCASE_DOLLAR_ABBREVS
    + r"))[\s-]+"
    + _DOLLAR_WORD
    + r"|(?-i:\b(?:"
    + _NATION_ABBREVS
    + "|"
    + _SPACED_PREFIXES
    + r")\s+\$)",
    re.IGNORECASE,
)
# A currency name that can't be an everyday word, anywhere in the brief.
_NAME_IN_BRIEF = re.compile(
    r"\b(?:"
    + "|".join(sorted(set(_CURRENCY_NAMES) - _AMBIGUOUS_NAMES, key=len, reverse=True))
    + r"|local\s+currenc(?:y|ies))\b",
    re.IGNORECASE,
)
# A nationality before a name that is also an everyday word: "Vietnamese
# Dong", "Romanian lei", "South African Rand", "Japanese yen".
_NATION_NAME = re.compile(
    r"\b(?:vietnamese|romanian|moldovan|bulgarian|peruvian|south\s+african|(?:south\s+)?korean"
    r"|japanese|british|egyptian|lebanese|syrian|sudanese|falkland|irish|maltese|cypriot)"
    r"\s+(?:dong|lei|leu|leva|lev|soles|sol|rand|won|yen|pounds?|euros?|quid)\b",
    re.IGNORECASE,
)
# A capitalised singular name is a brand or a person, not the currency, only
# when it's part of a name ("Peso Pluma", "Sterling Bank") or "the/a <Name>
# <noun>" ("the Rupee card", "a Lira guitar"). Nouns that go with a currency
# ("the Peso equivalent", "Rupee budget") keep it the currency.
_NAME_NEXT_WORD = re.compile(r"^[ \t]+([A-Za-z]+|&)")
_ARTICLE_BEFORE = re.compile(r"\b(?:the|a|an)\s+$", re.IGNORECASE)
_WORD_BEFORE = re.compile(r"([A-Za-z]+)[ \t]+$")
# Words before a name that say it's the currency: "all Baht", "paid as Peso".
_CURRENCY_CUES = frozenset(
    "all as billed currency in into invoiced is local only paid settled to".split()
)
_CURRENCY_NOUNS = frozenset(
    "amount amounts budget budgets conversion cost costs equivalent equivalents figure figures "
    "invoice invoices only payment payments price prices pricing rate rates spend sum terms "
    "total totals value values".split()
)
# "billed in pounds", "invoiced in try", "paid in local currency": a
# currency named after "in", in any case.
_IN_CURRENCY = re.compile(
    r"\b(?:billed|invoiced|paid|priced|denominated|settled|quoted|charged|budgeted)\s+in\s+"
    r"(?P<what>[A-Za-z]{3}\b|" + _NAME_WORDS + r"\b|local\s+currency\b)",
    re.IGNORECASE,
)
_IN_NAME = re.compile(r"\bin\s+(?P<what>" + _NAME_WORDS + r")\b", re.IGNORECASE)
# "currency is the Rand", "Currency: Won": any name, even an everyday word.
_CURRENCY_IS = re.compile(
    r"\bcurrency\b(?:\s+(?:is|will\s+be))?(?:\s+the)?\s*[:=]?\s*(?P<what>" + _NAME_WORDS + r")\b",
    re.IGNORECASE,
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
# Day-and-month ranges: "Jan 5 to Feb 12", "January 5, 2027 to March 31,
# 2027", "March 1-15", "5 Jan to 12 Feb", "1-15 March".
_MONTH_ALT = "|".join([*_MONTHS, "sept", *(m[:3] for m in _MONTHS)])
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?\b"
_YEAR = r"(?:,?\s*(\d{4})\b)?"
_RANGE_TO = r"\s*(?:to|through|thru|until|till|-|–|—)\s*"
_MONTH_DAY_RANGE = re.compile(
    r"\b("
    + _MONTH_ALT
    + r")\.?\s+"
    + _DAY
    + _YEAR
    + _RANGE_TO
    + r"(?:("
    + _MONTH_ALT
    + r")\.?\s+)?"
    + _DAY
    + _YEAR,
    re.IGNORECASE,
)
_DAY_MONTH_RANGE = re.compile(
    r"\b"
    + _DAY
    + r"(?:\s+(?:of\s+)?("
    + _MONTH_ALT
    + r")\b\.?)?"
    + _YEAR
    + _RANGE_TO
    + _DAY
    + r"\s+(?:of\s+)?("
    + _MONTH_ALT
    + r")\b\.?"
    + _YEAR,
    re.IGNORECASE,
)
# "next 30 days", "the coming 6 weeks", "following 3 months".
_RELATIVE_FLIGHT = re.compile(
    r"\b(?:next|coming|following)\s+(\d{1,3})\s+(day|week|month)s?\b", re.IGNORECASE
)
# A date written in a form not read above ("launch Jan 5", "from 1/5/2027",
# "starting 2027-02-01", "the next few weeks"): ask instead of planning the
# default quarter, since the buyer did give a date.
_MONTH_CAPITALISED = "|".join(
    [*(m.capitalize() for m in _MONTHS), "Sept", *(m[:3].capitalize() for m in _MONTHS)]
)
_DATE_LIKE = re.compile(
    r"(?-i:\b(?:" + _MONTH_CAPITALISED + r")\b\.?\s+\d{1,2}(?:st|nd|rd|th)?\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:" + _MONTH_CAPITALISED + r")\b)"
    r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b"
    r"|\b(?:next|coming|following)\s+(?:few|couple(?:\s+of)?|several)\s+(?:days|weeks|months)\b",
    re.IGNORECASE,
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
    # Only the text just before the amount matters; a window keeps a prompt
    # with many amounts linear.
    m = _PRICE_BEFORE.search(prompt, max(0, pos - _BEFORE_WINDOW), pos)
    if m is None:
        return False
    return not re.search(
        r"\d\s*[kKmM]?\s*(?:/\s*|per\s+)?$", prompt[max(0, m.start() - _BEFORE_WINDOW) : m.start()]
    )


def _amount_currency(sym: re.Match | None, code_after: re.Match | None) -> tuple[str | None, bool]:
    """The currency written around an amount, and whether it was written as a code.

    ``(currency, explicit)``: currency is None when there isn't one; explicit
    is True when an ISO code or a dollar prefix names it, rather than a bare
    symbol or a word. An ISO code (before or after the amount), a dollar
    prefix or a nationality ("$50k Canadian") says which currency a symbol
    means, so "$50,000 CAD" is CAD, not USD. Codes, prefixes and words that
    disagree with each other or with the symbol ("CAD $50,000 USD", "€50,000
    USD", "us$50k euros"), and letters on a "$" that aren't a known prefix
    ("X$50k"), give a currency that isn't USD, so the buyer is asked.
    """
    symbol = None
    codes: set[str] = set()
    if code_after and code_after.group("after_sym"):
        symbol = code_after.group("after_sym")
    if sym:
        before = sym.group("code_sym") or sym.group("sym")
        if symbol and before and before != symbol:
            codes.add(_CURRENCY_SYMBOLS[symbol])  # "$50k€": two symbols disagree
        symbol = before or symbol
        if sym.group("code"):
            codes.add(sym.group("code").upper())
        prefix = sym.group("prefix")
        if prefix and prefix.lower() not in _NOT_A_PREFIX:
            codes.add(_DOLLAR_PREFIXES.get(prefix.upper(), f"{prefix}$"))
    if code_after and code_after.group("code"):
        codes.add(code_after.group("code").upper())
    nation = code_after and next(
        (g for g in code_after.group("n1", "n2", "n3", "n4", "n5", "n6") if g), None
    )
    if nation:
        nation = re.sub(r"\s+", " ", nation)
        codes.add(
            _DOLLAR_ABBREVIATIONS.get(nation)
            or _DOLLAR_ABBREVIATIONS.get(nation.upper())
            or _DOLLAR_NATIONS.get(nation.lower(), nation)
        )
    explicit = bool(codes)  # so far only codes, prefixes and nations, not words
    if code_after and code_after.group("word"):
        word_currency = _CURRENCY_NAMES[code_after.group("word").lower()]
        # "dollars" after a dollar code or prefix ("C$50k dollars", "USD 50k
        # dollars") says nothing new; any other word that disagrees is a conflict.
        dollar_codes = _SYMBOL_COMPATIBLE["$"]
        if not (word_currency == "USD" and codes and codes <= dollar_codes):
            codes.add(word_currency)
    if not codes:
        return (_CURRENCY_SYMBOLS.get(symbol) if symbol else None), False
    if len(codes) > 1:
        return "/".join(sorted(codes)), explicit
    (code,) = codes
    if symbol and code not in _SYMBOL_COMPATIBLE.get(symbol, {_CURRENCY_SYMBOLS[symbol]}):
        return f"{_CURRENCY_SYMBOLS[symbol]}/{code}", explicit
    return code, explicit


def _is_brand(prompt: str, m: re.Match) -> bool:
    """Whether a currency name found in the brief is a brand, a person or a thing.

    Only a capitalised singular name can be ("Rupees", "rupee" and "RUPEE"
    are the currency), and only when it's part of a name ("Peso Pluma",
    "Sterling Bank") or follows "the/a" with a noun after it that doesn't go
    with a currency ("the Rupee card", but "the Peso equivalent"). Anything
    else counts, so "Currency is Rupee", "in Mexican Peso", "paid as Peso",
    "Rupee budget" and "all Baht" are the currency: when unsure, ask.
    """
    name = m.group(0)
    if re.match(r"sterling[ \t]+silver\b", prompt[m.start() :], re.IGNORECASE):
        return True  # the metal, not the pound
    if not (name[0].isupper() and name[1:].islower()) or name.lower().endswith("s"):
        return False
    after = _NAME_NEXT_WORD.match(prompt[m.end() : m.end() + _BEFORE_WINDOW])
    if not after:
        return False  # "Currency is Rupee.", "in Mexican Peso"
    before = prompt[max(0, m.start() - _BEFORE_WINDOW) : m.start()]
    word_before = _WORD_BEFORE.search(before)
    if word_before and (
        word_before.group(1).lower() in _CURRENCY_CUES
        or (
            word_before.group(1)[0].isupper()
            and word_before.group(1).lower() not in {"the", "a", "an"}
        )
    ):
        return False  # "all Baht", "Indian Rupee Card": a cue, a nationality, or can't tell
    next_word = after.group(1)
    if next_word == "&" or (next_word[0].isupper() and next_word[1:].islower()):
        return True  # "Peso Pluma", "Sterling Bank", "Shilling & Co"; not "Baht CTV"
    return bool(_ARTICLE_BEFORE.search(before)) and next_word.lower() not in _CURRENCY_NOUNS


def _other_currencies(prompt: str) -> list[str]:
    """Signs anywhere in the brief of a currency other than USD.

    A currency code in capitals ("billed in PLN"), a currency name ("paid in
    rupees", "local currency"), any code or name after "billed/invoiced/paid
    in" ("invoiced in try"), a dollar qualified by a country ("Canadian
    dollars", "Canadian $", "C $50k"), or letters on a "$" that don't make
    it US$ ("NT$", "c$"). With any of these, a bare "$" or "dollars" can't
    be read as USD. Other words before "dollars" ("programmatic dollars")
    don't name a currency.
    """
    found = [c for c in _CODE_IN_BRIEF.findall(prompt) if c in _ISO_4217 - _CODE_WORDS - {"USD"}]
    for m in _NAME_IN_BRIEF.finditer(prompt):
        if not _is_brand(prompt, m):
            found.append(m.group(0))
    found += [" ".join(m.group(0).split()) for m in _NATION_NAME.finditer(prompt)]
    for m in _IN_CURRENCY.finditer(prompt):
        what = m.group("what")
        if what.upper() in _ISO_4217 - {"USD"} or what.lower() in _CURRENCY_NAMES:
            if _CURRENCY_NAMES.get(what.lower()) != "USD":
                found.append(what)
        elif what.lower().startswith("local"):
            found.append(what)
    for m in (*_IN_NAME.finditer(prompt), *_CURRENCY_IS.finditer(prompt)):
        if _CURRENCY_NAMES[m.group("what").lower()] != "USD":
            found.append(m.group("what"))
    found += [" ".join(m.group(0).split()) for m in _NATION_DOLLAR.finditer(prompt)]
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
    currency_error = _currency_error(prompt, pool)
    if currency_error:
        return None, currency_error
    values = sorted({a["value"] for a in pool if a["value"] and a["value"] > 0})
    if not values:
        return None, None
    if len(values) > 1:
        return None, (
            f"The request gives more than one amount ({', '.join(a['text'] for a in pool)}). "
            'Say which is the budget, for example "budget $250K".'
        )
    if not math.isfinite(values[0]) or values[0] < _MIN_BUDGET:
        text = next(a["text"] for a in pool if a["value"] == values[0])
        # Quote what was written up to the next space ("$50kCAD", not "$50").
        token = re.search(re.escape(text) + r"\S*", prompt)
        text = token.group(0).rstrip(".,;:") if token else text
        return None, (
            f"Can't tell what budget {text} is: it reads as ${values[0]:,.2f}. Write the "
            'budget in full or with K or M, for example "$2,500,000" or "$2.5M".'
        )
    return values[0], None


def _currency_error(prompt: str, pool: list[dict[str, Any]] | None = None) -> str | None:
    """Why the budget in the prompt can't be taken as USD, or None.

    ``pool`` is the candidate budget amounts; without it they're read from
    the prompt. An amount in another currency is refused; so is a bare "$",
    "dollars" or no symbol when the brief names another currency anywhere.
    """
    if pool is None:
        amounts, _ = _money_amounts(prompt)
        pool = [a for a in amounts if a["labelled"]] or amounts
    foreign = [a["text"] for a in pool if a["currency"] != "USD"]
    if foreign:
        return (
            f"Only USD budgets are supported here; the request gives {', '.join(foreign)}. "
            "Restate the budget in USD."
        )
    assumed = [a["text"] for a in pool if not a["explicit"]]
    others = _other_currencies(prompt) if assumed or not pool else []
    if others:
        gives = f"gives {', '.join(assumed)} but also " if assumed else ""
        return (
            f"Only USD budgets are supported here; the request {gives}mentions "
            f"{', '.join(others)}. Restate the budget in USD, for example "
            '"$250,000 USD".'
        )
    return None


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


def _month_number(name: str) -> int:
    return 1 + [m[:3] for m in _MONTHS].index(name.lower()[:3])


def _day_range(
    text: str, months: tuple[str, str | None], days: tuple[str, str], years: tuple, today: date
) -> tuple[tuple[date, date] | None, str | None]:
    """A day-and-month range as dates, filling in a missing month or year.

    A range without a year is its next occurrence that hasn't ended, and one
    that wraps the year end ("Dec 1 to Jan 15") ends the year after.
    """
    m1 = _month_number(months[0] or months[1])
    m2 = _month_number(months[1] or months[0])
    d1, d2 = int(days[0]), int(days[1])
    y1, y2 = (int(y) if y else None for y in years)
    wraps = (m2, d2) < (m1, d1)
    if y1 is None and y2 is None:
        y1 = today.year
        y2 = y1 + wraps
    elif y1 is None:
        y1 = y2 - wraps
    elif y2 is None:
        y2 = y1 + wraps
    try:
        start, end = date(y1, m1, d1), date(y2, m2, d2)
    except ValueError:
        return None, f"The flight {text} has a date that doesn't exist. Give real dates."
    if start > end:
        return None, f"The flight {text} ends before it starts. Give the start date first."
    try:
        return _upcoming(start, end, today, any(years)), None
    except ValueError:  # Feb 29 moved to a year without one
        return None, f"The flight {text} has a date that doesn't exist. Give real dates."


def _relative_flight(count: int, unit: str, today: date) -> tuple[date, date]:
    """The next ``count`` days, weeks or months, starting today."""
    if unit.lower() == "month":
        month = today.month - 1 + count
        year, month = today.year + month // 12, month % 12 + 1
        day = min(today.day, calendar.monthrange(year, month)[1])
        return today, date(year, month, day) - timedelta(days=1)
    days = count * (7 if unit.lower() == "week" else 1)
    return today, today + timedelta(days=days - 1)


def _parse_flight(prompt: str, today: date) -> tuple[date, date] | None:
    """The flight stated in the prompt, or None (see ``_parse_flight_detail``)."""
    return _parse_flight_detail(prompt, today)[0]


def _parse_flight_detail(prompt: str, today: date) -> tuple[tuple[date, date] | None, str | None]:
    """The flight stated in the prompt, or why it can't be used: ``(flight, error)``.

    Understands an ISO date range ("2027-02-01 to 2027-03-31"), a range of
    days and months ("Jan 5 to Feb 12", "January 5, 2027 to March 31, 2027",
    "5 Jan to 12 Feb", "March 1-15"), the next days, weeks or months ("next
    30 days"), a quarter with or without a year ("Q1 2027", "Q1'27", "Q3"),
    and a month with or without a year ("March 2027", "in June"). Without a
    year, the next period that hasn't ended is used. A range with an invalid
    date, or that ends before it starts, is refused with a reason rather
    than replaced with a default, and so is a date written in a form not
    read here ("launch Jan 5"). ``(None, None)``: no flight stated.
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

    for m in _MONTH_DAY_RANGE.finditer(prompt):
        month1, day1, year1, month2, day2, year2 = m.groups()
        if "may" in (month1, month2):
            continue  # "this may 5 to 10 percent": the verb, not May
        return _day_range(m.group(0), (month1, month2), (day1, day2), (year1, year2), today)
    for m in _DAY_MONTH_RANGE.finditer(prompt):
        day1, month1, year1, day2, month2, year2 = m.groups()
        if "may" in (month1, month2):
            continue
        return _day_range(m.group(0), (month1, month2), (day1, day2), (year1, year2), today)

    m = _RELATIVE_FLIGHT.search(prompt)
    if m:
        if int(m.group(1)) == 0:
            return None, f'The flight "{m.group(0)}" has no days in it. Give a start and an end.'
        return _relative_flight(int(m.group(1)), m.group(2), today), None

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
        month = _month_number(m.group(1))
        year_text = m.group(2) if m.re is _MONTH_WITH_YEAR else None
        year = int(year_text) if year_text else today.year
        flight = _upcoming(date(year, month, 1), _month_end(year, month), today, bool(year_text))
        return flight, None

    m = _DATE_LIKE.search(prompt)
    if m:
        return None, (
            f'Can\'t read the flight dates from "{m.group(0)}". Give a start and an end, '
            'for example "2027-01-05 to 2027-02-12" or "Jan 5 to Feb 12".'
        )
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
        "campaign_name": brief.get("name") or prompt[:_NAME_MAX],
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
        "name": prompt[:_NAME_MAX],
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
    elif isinstance(prompt, str) and _currency_error(prompt):
        # A pre-extracted budget is a number with no currency: the prompt
        # still decides whether it can be read as USD.
        brief = dict(brief)
        brief["parse_errors"] = [_currency_error(prompt), *(brief.get("parse_errors") or [])]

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
