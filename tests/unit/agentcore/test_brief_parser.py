"""AgentCore crew mode: the brief parser reads the budget and flight asked for.

Before this, ``_parse_brief_from_prompt`` only understood "$NK" and "$NM",
so "$250,000", "$75000", "$2.5K" or "500k budget" became a $100,000 budget,
and a prompt with no budget was planned at $100,000 too. Quarters were
hardcoded to 2026 ("Q1 2027" planned Q1 2026), explicit dates and months
were ignored, and the default flight was always Q4 2026.
"""

import sys
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

# Mock bedrock_agentcore — only available in AgentCore container.
sys.modules.setdefault("bedrock_agentcore", MagicMock())
sys.modules.setdefault("bedrock_agentcore.runtime", MagicMock())

from ad_buyer.interfaces.agentcore import crew_tools  # noqa: E402
from ad_buyer.interfaces.agentcore.crew_tools import (  # noqa: E402
    _parse_brief_from_prompt,
    run_campaign_plan,
)

TODAY = date(2026, 12, 8)


def _parse(prompt):
    return _parse_brief_from_prompt(prompt, today=TODAY)


class TestBudget:
    @pytest.mark.parametrize(
        "prompt,expected",
        [
            ("Plan a $250,000 CTV campaign", 250_000),
            ("Plan a $75000 display campaign", 75_000),
            ("Plan a $2.5K test campaign", 2_500),
            ("Plan a $500K Q4 automotive campaign", 500_000),
            ("Plan a $1.5M video campaign", 1_500_000),
            ("Plan a $1.5 million push", 1_500_000),
            ("Plan a 500k budget video campaign", 500_000),
            ("Video campaign, budget of 40,000", 40_000),
            ("Display campaign with a spend of $12k", 12_000),
        ],
    )
    def test_budget_is_read(self, prompt, expected):
        assert _parse(prompt)["budget"] == expected

    @pytest.mark.parametrize(
        "prompt",
        ["Plan a campaign for sports fans", "Buy 500k impressions of CTV in Q1 2027"],
    )
    def test_no_budget_is_none_not_100k(self, prompt):
        assert _parse(prompt)["budget"] is None

    @pytest.mark.parametrize(
        "prompt,expected",
        [
            ("Plan a display campaign at $12 CPM with a budget of $250K for Q1 2027", 250_000),
            ("Target CPM $8, 500k impressions, budget 40,000, in March", 40_000),
            ("$15 CPM cap; total spend $40,000 in March", 40_000),
            ("Budget $250K, CPM up to $15", 250_000),
            ("max CPM $30, $250K campaign", 250_000),
            ("CPM cap, budget $250K", 250_000),
            ("$12 eCPM target, 300k budget", 300_000),
            ("$250K campaign; we spend 4 weeks on it", 250_000),
        ],
    )
    def test_cpm_price_is_not_the_budget(self, prompt, expected):
        assert _parse(prompt)["budget"] == expected

    def test_only_a_price_is_no_budget(self):
        assert _parse("Display at $12 CPM in Q1 2027")["budget"] is None

    @pytest.mark.parametrize(
        "prompt,expected",
        [
            # Unit prices in other forms are not the budget.
            ("$15 CPMs, $200k total, Q1 2027", 200_000),
            ("$15/CPM, total $200k, Q1 2027", 200_000),
            ("$15CPM with $200k", 200_000),
            ("pay $15 per thousand, $200k total", 200_000),
            ("pay $15 per mille, $200k total", 200_000),
            # Same, with no "total"/"budget" label to lean on.
            ("$15 CPMs on a $200k campaign", 200_000),
            ("$15/CPM on a $200k campaign", 200_000),
            ("$15 per thousand for a $200k campaign", 200_000),
            # The labelled amount wins over other money in the prompt.
            ("Last quarter we spent $80k; budget $100k for Q1 2027", 100_000),
            # Thousands groups other than commas.
            ("Budget: 250 000 for sports fans in Q1 2027", 250_000),
            ("budget 1.250.000 for Q2", 1_250_000),
            # A rate next to a stated total doesn't hide it.
            ("budget $100k, about $50 per day", 100_000),
            # Currency code or word after the amount.
            ("$250,000 USD budget", 250_000),
            ("budget $50,000 USD", 50_000),
            ("budget USD $50,000", 50_000),
            ("budget US$50,000", 50_000),
            ("budget $50k dollars", 50_000),
            ("250000 dollars budget", 250_000),
            ("Spend 300k on CTV in Q1 2027", 300_000),
            # Volumes and other amounts next to the budget.
            ("Q1 2027 campaign, $200k total, 2,000,000 impressions", 200_000),
            ("budget $100k with 12 500 impressions", 100_000),
        ],
    )
    def test_review_prompts_read_the_real_budget(self, prompt, expected):
        brief = _parse(prompt)
        assert brief["budget"] == expected
        assert "parse_errors" not in brief

    @pytest.mark.parametrize(
        "prompt,reason",
        [
            # 250 or 250,000? Ask rather than plan a thousandth of it.
            ("budget 250.000 for Q1 2027", "Can't tell what amount 250.000 is"),
            ("budget $1,5 million", "Can't tell what amount"),
            ("Plan a €250,000 CTV campaign", "Only USD budgets are supported"),
            ("budget of EUR 250k", "the request gives EUR 250k"),
            ("Plan a £80k push", "Only USD"),
            # A currency code or prefix says which dollar "$" means.
            ("budget $50,000 CAD", "the request gives $50,000 CAD"),
            ("budget CAD $50,000", "the request gives CAD $50,000"),
            ("budget C$50,000", "the request gives C$50,000"),
            ("budget A$50k for Q1 2027", "the request gives A$50k"),
            ("$50,000 EUR budget", "the request gives $50,000 EUR"),
            # A code the symbol can't stand for, or two codes, is a conflict.
            ("€50,000 USD budget", "Only USD"),
            ("CAD $50,000 USD budget", "Only USD"),
            ("spend $50 per day for Q1", "rate ($50 per day) but no total budget"),
            ("$5k/week in Q1 2027", "rate ($5k/week)"),
            (
                "Plan a $100k campaign, $50k for CTV and $50k for display",
                "more than one amount",
            ),
            ("$80k or $120k depending on results", "Say which is the budget"),
        ],
    )
    def test_unclear_budget_is_asked_not_guessed(self, prompt, reason):
        brief = _parse(prompt)
        assert brief["budget"] is None
        assert reason in brief["parse_errors"][0]


class TestUsdIsFoundNotAssumed:
    """A bare "$", "dollars" or no symbol means USD only when nothing in the
    brief names another currency (review of 8fddcf5)."""

    @pytest.mark.parametrize(
        "prompt,mentions",
        [
            # Any ISO 4217 code, not just the common ones.
            ("budget 50,000,000 KRW for Q1 2027", "50,000,000 KRW"),
            ("budget 50k PLN for Q1 2027", "50k PLN"),
            ("budget $50k (krw)", "$50k (krw)"),
            # A word in front of "dollars" that isn't US.
            ("budget 50,000 Canadian dollars for Q1 2027", "Canadian dollars"),
            ("budget $50k Australian dollars for Q1 2027", "Australian dollars"),
            ("budget $50k Hong Kong dollars", "Hong Kong dollars"),
            # Letters on a "$" other than US, in any case, known or not.
            ("budget NT$50k for Q1 2027", "NT$50k"),
            ("budget CAD c$50k for Q1 2027", "c$50k"),
            ("budget Can$50k", "Can$50k"),
            ("budget X$50k", "X$50k"),
            # A code in brackets, after "in", or elsewhere in the brief.
            ("budget $50k (CAD) for Q1 2027", "$50k (CAD)"),
            ("budget $50k in CAD for Q1 2027", "$50k in CAD"),
            ("budget $50k, billed in PLN", "PLN"),
        ],
    )
    def test_another_currency_anywhere_is_asked_not_planned_as_usd(self, prompt, mentions):
        brief = _parse(prompt)
        assert brief["budget"] is None
        assert "Only USD budgets are supported" in brief["parse_errors"][0]
        assert mentions in brief["parse_errors"][0]

    @pytest.mark.parametrize("prompt", ["budget X$50k", "budget NT$50k", "budget c$50k"])
    def test_letters_on_the_dollar_make_the_amount_itself_not_usd(self, prompt):
        # Read from the amount, not only from the scan of the whole brief.
        error = _parse(prompt)["parse_errors"][0]
        assert f"the request gives {prompt.split()[-1]}." in error
        assert "also mentions" not in error

    @pytest.mark.parametrize(
        "prompt",
        [
            "budget $50,000",
            "budget $50,000 USD",
            "budget US$50,000",
            "budget $50k US dollars",
            "budget $50k U.S. dollars",
            "budget $50k in dollars",
            "$250k in media dollars for Q1 2027",
            # A code that is also a word or ad-tech term, away from the amount.
            "budget $50k across ALL CTV inventory",
            "budget $50k via the SSP and TTD",
            "budget $50k for a CNY push on NPR",
            # Stated in USD, so another currency mentioned elsewhere is fine.
            "budget $50,000 USD, also running in CAD markets",
        ],
    )
    def test_usd_still_plans(self, prompt):
        brief = _parse(prompt)
        assert "parse_errors" not in brief, brief.get("parse_errors")
        assert brief["budget"] in (50_000, 250_000)


class TestCurrencyNamesAndMultipliers:
    """Currency names, qualified dollars and multiplier words (review of 941bbda)."""

    @pytest.mark.parametrize(
        "prompt,mentions",
        [
            # A currency name next to the amount.
            ("budget 50,000 pounds for Q1 2027", "50,000 pounds"),
            ("budget 3,000,000 yen for Q1 2027", "3,000,000 yen"),
            ("budget 500,000 rupees", "500,000 rupees"),
            ("budget 300,000 yuan", "300,000 yuan"),
            ("budget 50,000 pesos", "50,000 pesos"),
            ("budget 50k Swiss francs", "50k Swiss francs"),
            ("budget 1.2m South African rand", "1.2m South African rand"),
            ("budget 500k kroner", "500k kroner"),
            ("budget 50,000 quid for the UK push", "50,000 quid"),
            # Anywhere in the brief, or after "billed/paid/invoiced in".
            ("budget $50k in local currency for Q1 2027", "local currency"),
            ("budget $50k (local currency)", "local currency"),
            ("budget $50k, paid in rupees", "rupees"),
            ("budget $50k, billed in pounds", "pounds"),
            ("budget $50k in yen", "yen"),
            ("budget $50k invoiced in TRY", "TRY"),
            ("budget $50k billed in pln", "pln"),
            # Lowercase code-words right after the amount.
            ("budget 50,000 php", "50,000 php"),
            ("budget 50k cny", "50k cny"),
            # A dollar qualified by a country, before or after.
            ("budget Canadian $50k", "Canadian $"),
            ("budget C $50k", "C $"),
            ("budget CA $50k", "CA $"),
            ("budget $50k Cdn.", "$50k Cdn."),
            ("budget 50k dollars Canadian", "50k dollars Canadian"),
            ("budget 50k (Canadian)", "50k (Canadian)"),
            ("budget of 50k dollars (Australian)", "50k dollars (Australian)"),
            # Short country forms and "funds" (review of da2e6bd).
            ("budget 50k HK dollars for Q1 2027", "50k HK dollars"),
            ("budget 50k NZ dollars for Q1 2027", "50k NZ dollars"),
            ("budget 50k hk dollars", "50k hk dollars"),
            ("budget 75k CDN dollars", "75k CDN dollars"),
            ("budget $50k Canadian funds", "$50k Canadian funds"),
            ("budget $50k (Canadian funds)", "$50k (Canadian funds)"),
            ("budget $40k (HK dollars)", "$40k (HK dollars)"),
            ("budget 50k Canadian-dollar", "50k Canadian-dollar"),
            ("budget $50k, Canadian-dollar invoices", "Canadian-dollar"),
            ("budget $250k, invoiced in HK dollars", "HK dollars"),
            # More currency names.
            ("budget 500,000 Kenyan shillings", "500,000 Kenyan shillings"),
            ("budget 2bn dong for Vietnam", "2bn dong"),
            ("budget 50k Peruvian soles", "50k Peruvian soles"),
            ("budget 200k Romanian lei", "200k Romanian lei"),
            ("budget 5m Kazakh tenge", "5m Kazakh tenge"),
            ("budget 1m Zambian kwacha", "1m Zambian kwacha"),
            ("budget 5m bolívares", "5m bolívares"),
            ("budget 20 million colones", "20 million colones"),
            ("budget $50k in loonies", "loonies"),
            # A capitalised name that is the currency, not a brand.
            ("budget 50k (Rupees)", "50k (Rupees)"),
            ("budget 50k in Indian Rupees", "Rupees"),
            ("budget 50k - Rupees", "Rupees"),
            ("budget $50k, costs in local terms (Peso)", "Peso"),
            ("Pesos only. Budget 50,000", "Pesos"),
            # A capitalised singular name that states the currency.
            ("Budget $50k. Currency is Rupee.", "Rupee"),
            ("budget $50k, currency Rupee", "Rupee"),
            ("budget $50k; client wants it in Mexican Peso", "Peso"),
            ("budget $50k, paid as Peso", "Peso"),
            ("budget $50k, the Peso equivalent", "Peso"),
            ("budget $50k in the local Peso", "Peso"),
            ("budget $50k, Rupee budget for India", "Rupee"),
            ("budget $50k for India, billed Rupee", "Rupee"),
            ("budget $50k, converted to Rupee at spot", "Rupee"),
            ("budget $50k, all Baht", "Baht"),
            ("Plan a $50k, all Baht CTV campaign", "Baht"),
            ("budget $50k, Indian Rupee Card spend", "Rupee"),
            ("budget $50k, RUPEES", "RUPEES"),
            ("budget $50k for the RUPEE card", "RUPEE"),  # capitals are the currency
            ("budget $50k, paid as Peso Monthly", "Peso"),  # a cue first
            ("budget $50k, Baht CTV buys", "Baht"),  # an acronym isn't a name
            ("budget $50k, Peso deals in Mexico", "Peso"),  # no "the/a" before it
            ("budget $50k for the Rupees campaign", "Rupees"),  # plural
            ("budget $50k, the Mexican Peso Pluma tour", "Peso"),  # a nationality first
            # A capitalised word that goes with a currency, or a second currency.
            ("budget $50k. Rupee Rate applies.", "Rupee"),
            ("budget $50k, Rupee Value", "Rupee"),
            ("budget $50k, Peso Budget", "Peso"),
            ("budget $50k, the Rupee Amount", "Rupee"),
            ("budget $50k, Peso & Dollar mix", "Peso"),
            # The official names, with the nationality after.
            ("budget $50k, Peso Mexicano", "Peso Mexicano"),
            ("budget $50k, Peso Argentino", "Peso Argentino"),
            ("budget $50k, Real Brasileiro", "Real Brasileiro"),
            ("budget $50k, Baht Thai", "Baht Thai"),
            ("budget $50k, Rupee Indian", "Rupee Indian"),
            # A nationality or "currency" before a name that is also a word.
            ("budget $50k, Vietnamese Dong", "Vietnamese Dong"),
            ("budget $50k, South African Rand", "South African Rand"),
            ("budget $50k, our currency is the Rand", "Rand"),
            # Short forms with the dollar word, in brackets or lowercase.
            ("budget $50k (SG dollars)", "$50k (SG dollars)"),
            ("budget 50k au dollars", "50k au dollars"),
            ("budget 50k mx dollars", "50k mx dollars"),
            # A symbol after the amount.
            ("budget 60k€", "60k€"),
            ("budget 50,000 £", "50,000 £"),
            # A prefixed "$" elsewhere in the brief.
            ("budget $50k; the team prices in NT$", "NT$"),
            # A currency word that disagrees with the code or prefix.
            ("budget us$50k euros", "us$50k euros"),
            ("budget USD $50k euros", "USD $50k euros"),
            ("budget £50k dollars", "£50k dollars"),
        ],
    )
    def test_other_currency_is_asked_not_planned_as_usd(self, prompt, mentions):
        brief = _parse(prompt)
        assert brief["budget"] is None
        assert "Only USD budgets are supported" in brief["parse_errors"][0]
        assert mentions in brief["parse_errors"][0]

    def test_usd_amount_is_explicit_so_a_currency_elsewhere_is_fine(self):
        # "USD" or "US$" on the amount wins; a bare "$" or "dollars" doesn't.
        assert _parse("budget $50k USD, billed in PLN")["budget"] == 50_000
        assert _parse("budget US$50k, billed in PLN")["budget"] == 50_000
        assert _parse("budget $50k dollars, billed in PLN")["budget"] is None

    @pytest.mark.parametrize(
        "prompt",
        [
            # Any other word before "dollar(s)" leaves it USD.
            "budget $250k, moving programmatic dollars into CTV",
            "budget $250k, shift linear dollars to streaming",
            "budget $250k of upfront dollars",
            "budget $250k client dollars",
            "budget $250k for top dollar placements",
            "budget $250k, every dollar on CTV",
            "budget $250k for Dollar General shoppers",
            # Currency names that are also English.
            "budget $250k; we won the pitch, so make it count",
            "budget $250k, the brand won't run on news",
            "budget $250k won't cover CTV, so plan display",
            "budget $250k, pound the pavement messaging",
            "budget $250k for a Euro 2028 football push",
            "budget $250k, the yen for adventure campaign",
            "budget $250k for real results",
            # A country that isn't qualifying the dollar.
            "budget $250k for Canadian sports fans",
            "Plan a $250k Canadian whisky campaign for Q1 2027",
            "budget $250k targeting Mexico and Canada audiences",
            # A capitalised singular name mid-sentence is a brand or a person.
            "budget $250k for the Rupee card launch",
            "budget $250k for Peso Pluma concert ads",
            "budget $250k for the Lira guitar brand",
            "budget $250k for Sterling Bank",
            "budget $250k for Kwacha Capital",
            "budget $250k for Shilling & Co",
            "The Rupee card launch: budget $250k",
            "budget $250k, Sterling silver jewelry",
            # Short forms and "funds" that don't qualify a dollar.
            "budget $250k targeting CA and NY",
            "budget $250k CA, NY and TX",
            "budget $250k (CA)",
            "budget $250k (HK)",
            "budget $250k, the HK team reviews creative",
            "budget $250k to raise funds for the charity",
            "budget $250k in US funds",
            # Names that are also everyday words, away from the amount.
            "budget $250k for a running shoe soles campaign",
            "budget $250k for Hawaiian lei festival ads",
            "budget $250k, Dong Nai province",
            "budget $250k for a ding dong doorbell brand",
            # "A $" is a sentence, "60k$" is not a prefix, "of$" is a word.
            "A $250k budget for Q1 2027",
            "budget 250k$ for Q1 2027",
            "budget total of$250k",
            # The "$" of the next amount isn't this amount's currency.
            "budget $250k, line 5 $5 CPM",
            "Plan a $250k campaign across 4 $12 CPM deals",
        ],
    )
    def test_usd_still_plans(self, prompt):
        brief = _parse(prompt)
        assert "parse_errors" not in brief, brief.get("parse_errors")
        assert brief["budget"] == 250_000

    @pytest.mark.parametrize(
        "prompt,expected",
        [
            ("budget $2.5 mil for Q1 2027", 2_500_000),
            ("budget $50 grand for Q1 2027", 50_000),
            ("budget $2.5mn", 2_500_000),
            ("budget $3 mio", 3_000_000),
            ("budget $1.5 millions", 1_500_000),
            ("budget $2.5 B", 2_500_000_000),
            ("budget 250 thou", 250_000),
            ("budget $250 thousands", 250_000),
            ("budget $5 lakh", 500_000),
            ("budget $2 crore", 20_000_000),
            ("budget 2.5 mil dollars", 2_500_000),
        ],
    )
    def test_multiplier_words_are_read(self, prompt, expected):
        brief = _parse(prompt)
        assert "parse_errors" not in brief, brief.get("parse_errors")
        assert brief["budget"] == expected

    @pytest.mark.parametrize(
        "prompt,reads_as",
        [
            # A misread or unknown multiplier must not become a tiny budget.
            ("budget $500 for Q1 2027", "$500.00"),
            ("budget $999", "$999.00"),
            ("budget $50kCAD", "$50.00"),
            ("budget $" + "9" * 400, "$inf"),
        ],
    )
    def test_implausible_budget_is_asked(self, prompt, reads_as):
        brief = _parse(prompt)
        assert brief["budget"] is None
        assert "Can't tell what budget" in brief["parse_errors"][0]
        assert f"reads as {reads_as}" in brief["parse_errors"][0]

    def test_implausible_budget_quotes_what_was_written(self):
        error = _parse("budget $50kCAD for Q1 2027")["parse_errors"][0]
        assert "Can't tell what budget $50kCAD is" in error

    def test_smallest_plausible_budget_plans(self):
        assert _parse("budget $1,000 test")["budget"] == 1_000


class TestFlight:
    @pytest.mark.parametrize(
        "prompt,start,end",
        [
            ("$250K for Q1 2027", "2027-01-01", "2027-03-31"),
            ("$250K for Q3'27", "2027-07-01", "2027-09-30"),
            ("$75K in Q2", "2027-04-01", "2027-06-30"),  # Q2 2026 is over
            ("$50K in Q4", "2026-12-08", "2026-12-31"),  # current quarter, from today
            ("$1.5M from 2027-02-01 to 2027-03-31", "2027-02-01", "2027-03-31"),
            ("$300K campaign for March 2027", "2027-03-01", "2027-03-31"),
            ("$1.5M push in June", "2027-06-01", "2027-06-30"),
            ("$20K market test in Sept.", "2027-09-01", "2027-09-30"),
            ("$10k during December", "2026-12-08", "2026-12-31"),
            # Days and months.
            ("$50K Jan 5 to Feb 12", "2027-01-05", "2027-02-12"),
            ("$50K January 5, 2027 to March 31, 2027", "2027-01-05", "2027-03-31"),
            ("$50K January 5 to March 31, 2027", "2027-01-05", "2027-03-31"),
            ("$50K 5 Jan to 12 Feb", "2027-01-05", "2027-02-12"),
            ("$50K 5th January to 12th February 2027", "2027-01-05", "2027-02-12"),
            ("$50K March 1-15", "2027-03-01", "2027-03-15"),
            ("$50K 1-15 March", "2027-03-01", "2027-03-15"),
            ("$50K Dec 15 to Jan 15", "2026-12-15", "2027-01-15"),  # wraps the year
            ("$50K Feb 1 to Feb 12", "2027-02-01", "2027-02-12"),  # Feb 2026 is over: soon
            # The next days, weeks or months, from today.
            ("$50K next 30 days", "2026-12-08", "2027-01-06"),
            ("$50K over the next 6 weeks", "2026-12-08", "2027-01-18"),
            ("$50K for the next 3 months", "2026-12-08", "2027-03-07"),
            # A span of months or quarters is one flight.
            ("$50K flight March 2027 to May 2027", "2027-03-01", "2027-05-31"),
            ("$50K from March through May 2027", "2027-03-01", "2027-05-31"),
            ("$50K March to May", "2027-03-01", "2027-05-31"),
            ("$50K Jun-Aug 2027", "2027-06-01", "2027-08-31"),
            ("$50K Nov to Feb 2028", "2027-11-01", "2028-02-29"),  # wraps the year
            ("$50K Q1 2027 to Q2 2027", "2027-01-01", "2027-06-30"),
            ("$50K Q1 to Q2 2027", "2027-01-01", "2027-06-30"),
            # The same period twice is one flight.
            ("$50K Q2 2027 flight; all of Q2 2027", "2027-04-01", "2027-06-30"),
        ],
    )
    def test_flight_is_read(self, prompt, start, end):
        brief = _parse(prompt)
        assert (brief["start_date"], brief["end_date"]) == (start, end)
        assert brief["assumptions"] == []

    def test_missing_flight_is_next_quarter_and_says_so(self):
        brief = _parse("Plan a $100K campaign")
        assert (brief["start_date"], brief["end_date"]) == ("2027-01-01", "2027-03-31")
        assert "next full quarter" in brief["assumptions"][0]

    def test_next_quarter_rolls_within_the_year(self):
        brief = _parse_brief_from_prompt("Plan a $100K campaign", today=date(2027, 2, 10))
        assert (brief["start_date"], brief["end_date"]) == ("2027-04-01", "2027-06-30")

    def test_words_like_may_are_not_months(self):
        brief = _parse("This $20K plan may target sports fans")
        assert brief["start_date"] == "2027-01-01"  # the default, not May
        assert brief["assumptions"]

    def test_reversed_date_range_is_refused_not_replaced(self):
        brief = _parse("$5K from 2027-03-31 to 2027-02-01")
        assert brief["start_date"] is None
        assert brief["assumptions"] == []  # no default flight assumed
        assert "ends before it starts" in brief["parse_errors"][0]

    @pytest.mark.parametrize(
        "prompt,error",
        [
            ("$50K launch Jan 5", 'Can\'t read the flight dates from "Jan 5"'),
            ("$50K kicking off 5 January", 'from "5 January"'),
            ("$50K from 1/5/2027", 'from "1/5/2027"'),
            ("$50K starting 2027-02-01", 'from "2027-02-01"'),
            ("$50K over the next few weeks", 'from "next few weeks"'),
            ("$50K next 0 days", "has no days in it"),
            ("$50K Feb 30 to Mar 5", "doesn't exist"),
            ("$50K Mar 31, 2027 to Feb 1, 2027", "ends before it starts"),
            # Rolled into next year from just after it ended, or backwards.
            ("$50K Nov 1 to Nov 30", "has passed this year. Give the year if it is 2027"),
            ("$50K flight Dec 1 to Dec 7", "has passed this year"),
            ("$50K Mar 10 to Feb 1, 2027", "Check the order of the dates"),
        ],
    )
    def test_date_that_cant_be_read_is_asked_not_defaulted(self, prompt, error):
        # A date was given, so "No flight dates in the request" would be false.
        brief = _parse(prompt)
        assert brief["start_date"] is None
        assert brief["assumptions"] == []
        assert error in brief["parse_errors"][0]

    @pytest.mark.parametrize(
        "prompt",
        [
            "$50K, this may 5 to 10 percent lift",
            "$50K, 5 to 10 creatives",
            "$50K, 3-5 placements per site",
            "$50K, top 10 brands",
            "$50K for 6 weeks",
            "$50K, March Madness campaign",
            "$50K, 24/7/365 always-on",
        ],
    )
    def test_numbers_that_arent_dates_keep_the_default(self, prompt):
        brief = _parse(prompt)
        assert brief["start_date"] == "2027-01-01"
        assert "next full quarter" in brief["assumptions"][0]

    @pytest.mark.parametrize(
        "prompt,periods",
        [
            ("Q2 2027 flight; creatives due 1-15 March", '"Q2 2027" and "1-15 March"'),
            ("Q1 2027 campaign, blackout Dec 24 to Dec 26", '"Q1 2027" and "Dec 24 to Dec 26"'),
            ("CTV in Q3 2027, upfront negotiations May 1-15", '"Q3 2027" and "May 1-15"'),
            ("flight Q2 2027; reporting for the next 30 days after launch", '"next 30 days"'),
            ("run in March 2027, with a pre-launch teaser Feb 20 to Feb 28", '"March 2027"'),
            ("Q1 2027; avoid Jan 1-3", '"Q1 2027" and "Jan 1-3"'),
            ("Q1 2027 with 10 to 12 Jan placements", '"10 to 12 Jan"'),
            ("Q1'27, 2 to 4 Feb activations", '"Q1\'27" and "2 to 4 Feb"'),
            ("2 to 3 March events in Q2 2027", '"2 to 3 March" and "Q2 2027"'),
        ],
    )
    def test_a_second_period_is_asked_not_planned(self, prompt, periods):
        # The first period found used to win, so a deadline or blackout
        # could become the flight and take the whole budget.
        brief = _parse("budget $250k. " + prompt)
        assert brief["start_date"] is None
        assert brief["assumptions"] == []
        assert "more than one period" in brief["parse_errors"][0]
        assert periods in brief["parse_errors"][0]

    @pytest.mark.parametrize(
        "today,end",
        [(date(2027, 1, 31), "2027-02-28"), (date(2027, 1, 28), "2027-02-27")],
    )
    def test_next_month_ends_a_month_on(self, today, end):
        brief = _parse_brief_from_prompt("$50K for the next 1 month", today=today)
        assert brief["end_date"] == end

    def test_invalid_iso_date_is_refused_not_a_crash(self):
        brief = _parse("$5K from 2027-02-30 to 2027-03-31")
        assert brief["start_date"] is None
        assert "doesn't exist" in brief["parse_errors"][0]


class TestEndedFlight:
    @pytest.mark.parametrize(
        "prompt,start,end",
        [
            ("Plan $100K for Q1 2025", "2025-01-01", "2025-03-31"),
            ("Run 2026-01-01 to 2026-02-01 with $50K", "2026-01-01", "2026-02-01"),
            ("$40K in March 2026", "2026-03-01", "2026-03-31"),
        ],
    )
    def test_ended_flight_keeps_its_dates(self, prompt, start, end):
        brief = _parse(prompt)
        assert (brief["start_date"], brief["end_date"]) == (start, end)

    def test_running_flight_starts_today(self):
        brief = _parse("Plan $100K for Q4 2026")
        assert (brief["start_date"], brief["end_date"]) == ("2026-12-08", "2026-12-31")

    @pytest.mark.parametrize(
        "prompt", ["Plan $100K for Q1 2025", "Run 2025-01-01 to 2025-02-01 with $50K"]
    )
    def test_ended_flight_is_refused_without_planning(self, prompt):
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan(prompt)

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert "already ended" in result["errors"][0]
        assert result["total_budget"] > 0

    def test_ended_pre_extracted_flight_is_refused(self):
        brief = {
            "name": "Test",
            "objectives": ["awareness"],
            "budget": 50_000,
            "start_date": "2025-01-01",
            "end_date": "2025-03-31",
            "target_audience": {"description": "general"},
        }
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan("test", brief=brief)

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"


class TestRunCampaignPlanBudget:
    def test_no_budget_returns_validation_failed_without_planning(self):
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan("Plan a campaign for sports fans")

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert result["total_budget"] is None
        assert "budget" in result["errors"][0].lower()
        assert result["approval_required"] is True

    @pytest.mark.parametrize(
        "prompt,reason",
        [
            ("budget 250.000 for Q1 2027", "Can't tell what amount"),
            ("Plan a €250,000 CTV campaign", "Only USD"),
            ("budget $50,000 CAD for Q1 2027", "the request gives $50,000 CAD"),
            ("spend $50 per day for Q1", "no total budget"),
            ("$250K from 2027-02-30 to 2027-03-31", "doesn't exist"),
            ("$250K from 2027-03-01 to 2027-02-01", "ends before it starts"),
        ],
    )
    def test_unreadable_request_is_refused_with_the_reason(self, prompt, reason):
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan(prompt)

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert reason in result["errors"][0]
        assert result["approval_required"] is True

    @pytest.mark.parametrize(
        "prompt",
        [
            "budget 50,000,000 KRW for Q1 2027",
            "budget 50,000 Canadian dollars for Q1 2027",
            "budget CAD c$50k for Q1 2027",
            "budget $50k (CAD) for Q1 2027",
            "budget 50,000 pounds for Q1 2027",
            "budget $50k in local currency for Q1 2027",
            "budget 50k HK dollars for Q1 2027",
            "budget $50k Canadian funds for Q1 2027",
        ],
    )
    def test_non_usd_budget_never_creates_the_flow(self, prompt):
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan(prompt)

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert "Only USD budgets are supported" in result["errors"][0]

    def test_multiplier_too_small_never_creates_the_flow(self):
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan("budget $500 for Q1 2027")

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert "Can't tell what budget $500 is" in result["errors"][0]

    def test_pre_extracted_budget_still_needs_a_usd_prompt(self):
        brief = {
            "name": "Test",
            "objectives": ["awareness"],
            "budget": 50_000,
            "start_date": "2027-01-01",
            "end_date": "2027-03-31",
            "target_audience": {"description": "general"},
        }
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan("budget 50,000 CAD for Q1 2027", brief)

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert "the request gives 50,000 CAD" in result["errors"][0]

    @pytest.mark.parametrize(
        "prompt,expected",
        [
            ("budget $50,000 USD for Q1 2027", 50_000),
            ("budget $50,000 for Q1 2027", 50_000),
            ("budget $2.5 mil for Q1 2027", 2_500_000),
            ("budget $50 grand for Q1 2027", 50_000),
        ],
    )
    def test_dollar_budget_in_usd_still_reaches_the_flow(self, prompt, expected):
        seen = {}

        class FakeFlow:
            def __init__(self, client):
                self.state = None

            def kickoff(self):
                seen["brief"] = dict(self.state.campaign_brief)

        with (
            patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow", FakeFlow),
            patch.object(crew_tools, "date", wraps=date) as fake_date,
        ):
            fake_date.today.return_value = TODAY
            result = run_campaign_plan(prompt)

        assert seen["brief"]["budget"] == expected
        assert result["total_budget"] == expected

    @pytest.mark.parametrize("budget", [0, -5, None, "abc"])
    def test_bad_pre_extracted_budget_is_not_replaced_with_100k(self, budget):
        brief = {
            "name": "Test",
            "objectives": ["awareness"],
            "budget": budget,
            "start_date": "2027-01-01",
            "end_date": "2027-03-31",
            "target_audience": {"description": "general"},
        }
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan("test", brief=brief)

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert result["total_budget"] is None

    def test_parsed_budget_and_flight_reach_the_flow(self):
        seen = {}

        class FakeFlow:
            def __init__(self, client):
                self.state = None

            def kickoff(self):
                seen["brief"] = dict(self.state.campaign_brief)

        with (
            patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow", FakeFlow),
            patch.object(crew_tools, "date", wraps=date) as fake_date,
        ):
            fake_date.today.return_value = TODAY
            result = run_campaign_plan("Plan a $250,000 CTV campaign")

        assert seen["brief"]["budget"] == 250_000
        assert (seen["brief"]["start_date"], seen["brief"]["end_date"]) == (
            "2027-01-01",
            "2027-03-31",
        )
        assert "assumptions" not in seen["brief"]  # not a brief field
        assert result["total_budget"] == 250_000
        assert result["flight"] == "2027-01-01 to 2027-03-31"
        assert "next full quarter" in result["assumptions"][0]


class TestCampaignName:
    def test_name_fits_the_rest_brief(self):
        # The REST CampaignBrief allows a name of up to 100 characters.
        prompt = "Plan a CTV campaign for " + "sports fans " * 20 + "with $50K in Q1 2027"
        assert len(_parse(prompt)["name"]) == 100

    @pytest.mark.parametrize(
        "tail",
        [
            "\U0001f44d\U0001f3fd and more",
            "\U0001f468\u200d\U0001f469 and more",
            "e\u0301 and more",
        ],
    )
    def test_name_is_not_cut_inside_a_character(self, tail):
        # The 100th character starts a sequence (emoji + skin tone, a ZWJ
        # family, a letter + combining accent): drop it whole.
        name = _parse("a" * 99 + tail)["name"]
        assert name == "a" * 99

    def test_name_is_not_cut_after_a_joiner(self):
        # The 100th character is the zero-width joiner inside a ZWJ family.
        name = _parse("a" * 98 + "\U0001f468\u200d\U0001f469 and more")["name"]
        assert name == "a" * 98

    def test_refused_plan_name_fits_too(self):
        prompt = "Plan a CTV campaign for " + "sports fans " * 20
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan(prompt)
        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert len(result["campaign_name"]) == 100
