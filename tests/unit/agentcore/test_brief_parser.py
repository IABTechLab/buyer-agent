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

    def test_reversed_date_range_is_ignored(self):
        brief = _parse("$5K from 2027-03-31 to 2027-02-01")
        assert brief["start_date"] == "2027-01-01"
        assert brief["assumptions"]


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
