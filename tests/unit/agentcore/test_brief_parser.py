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
        ],
    )
    def test_non_usd_budget_never_creates_the_flow(self, prompt):
        with patch("ad_buyer.flows.deal_booking_flow.DealBookingFlow") as flow_cls:
            result = run_campaign_plan(prompt)

        flow_cls.assert_not_called()
        assert result["status"] == "validation_failed"
        assert "Only USD budgets are supported" in result["errors"][0]

    @pytest.mark.parametrize(
        "prompt", ["budget $50,000 USD for Q1 2027", "budget $50,000 for Q1 2027"]
    )
    def test_dollar_budget_in_usd_still_reaches_the_flow(self, prompt):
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

        assert seen["brief"]["budget"] == 50_000
        assert result["total_budget"] == 50_000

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
