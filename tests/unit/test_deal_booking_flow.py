# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Tests for DealBookingFlow - the main deal booking workflow.

Covers:
- Brief validation (happy path, missing fields, invalid budget)
- Audience planning (with/without targeting, coverage estimation, gap identification)
- Budget allocation (crew result parsing, default allocations, error handling)
- Channel research (branding, CTV, mobile, performance; skipped/no-budget/failure)
- Recommendation consolidation (partial, complete, empty)
- Approval and booking (approve specific, approve all, none approved)
- Status reporting
- Edge cases throughout
"""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ad_buyer.flows.deal_booking_flow import DealBookingFlow
from ad_buyer.models.deals import (
    DealResponse,
    PricingInfo,
    ProductInfo,
    TermsInfo,
)
from ad_buyer.models.flow_state import (
    BookedLine,
    ChannelAllocation,
    ExecutionStatus,
    ProductRecommendation,
)
from ad_buyer.models.ucp import SignalType
from ad_buyer.orchestration.multi_seller import (
    DealSelection,
    MultiSellerOrchestrator,
    OrchestrationResult,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_opendirect_client():
    """Create a mock OpenDirectClient."""
    return MagicMock()


def _make_seller_deal_response(deal_params) -> DealResponse:
    """Build a seller-confirmed DealResponse echoing the requested terms."""
    return DealResponse(
        deal_id=f"SELLER-DEAL-{deal_params.product_id}",
        deal_type=deal_params.deal_type,
        status="active",
        quote_id=f"quote-{deal_params.product_id}",
        product=ProductInfo(product_id=deal_params.product_id, name=deal_params.product_id),
        pricing=PricingInfo(base_cpm=deal_params.target_cpm, final_cpm=deal_params.target_cpm),
        terms=TermsInfo(
            impressions=deal_params.impressions,
            flight_start=deal_params.flight_start,
            flight_end=deal_params.flight_end,
            guaranteed=deal_params.deal_type == "PG",
        ),
    )


async def _fake_orchestrate(
    inventory_requirements,
    deal_params,
    budget,
    max_deals=3,
):
    """Fake MultiSellerOrchestrator.orchestrate: one seller-issued deal."""
    deal = _make_seller_deal_response(deal_params)
    return OrchestrationResult(
        discovered_sellers=[MagicMock(agent_id="seller-1")],
        quote_results=[],
        ranked_quotes=[],
        selection=DealSelection(
            booked_deals=[deal],
            failed_bookings=[],
            total_spend=budget,
            remaining_budget=0.0,
        ),
    )


@pytest.fixture
def mock_orchestrator():
    """AsyncMock orchestrator that books one deal per orchestrate() call."""
    orch = AsyncMock(spec=MultiSellerOrchestrator)
    orch.orchestrate.side_effect = _fake_orchestrate
    return orch


@pytest.fixture
def valid_campaign_brief():
    """A complete, valid campaign brief."""
    return {
        "name": "Spring 2026 Campaign",
        "objectives": ["brand awareness", "reach"],
        "budget": 100000,
        "start_date": "2026-04-01",
        "end_date": "2026-04-30",
        "target_audience": {
            "demographics": {"age": "25-54", "gender": "all"},
            "interests": ["technology", "fitness"],
            "behaviors": ["online shoppers"],
            "geo": ["US"],
        },
        "kpis": {"viewability": 70, "ctr": 0.15},
    }


@pytest.fixture
def minimal_campaign_brief():
    """A campaign brief with only required fields."""
    return {
        "objectives": ["conversions"],
        "budget": 5000,
        "start_date": "2026-05-01",
        "end_date": "2026-05-31",
        "target_audience": {"geo": ["US"]},
    }


@pytest.fixture
def flow(mock_opendirect_client, mock_orchestrator):
    """Create a DealBookingFlow with mocked client and orchestrator."""
    return DealBookingFlow(client=mock_opendirect_client, orchestrator=mock_orchestrator)


@pytest.fixture
def flow_with_brief(flow, valid_campaign_brief):
    """Flow with campaign brief already set in state."""
    flow.state.campaign_brief = valid_campaign_brief
    return flow


@pytest.fixture
def flow_with_allocations(flow_with_brief):
    """Flow with budget allocations already set."""
    flow_with_brief.state.budget_allocations = {
        "branding": ChannelAllocation(
            channel="branding", budget=40000, percentage=40.0, rationale="Upper funnel"
        ),
        "performance": ChannelAllocation(
            channel="performance", budget=30000, percentage=30.0, rationale="Conversions"
        ),
        "ctv": ChannelAllocation(
            channel="ctv", budget=20000, percentage=20.0, rationale="Video reach"
        ),
        "mobile_app": ChannelAllocation(
            channel="mobile_app", budget=10000, percentage=10.0, rationale="App installs"
        ),
    }
    flow_with_brief.state.execution_status = ExecutionStatus.BUDGET_ALLOCATED
    return flow_with_brief


def _make_recommendation(product_id, channel, impressions=500000, cpm=15.0):
    """Helper to create a ProductRecommendation."""
    return ProductRecommendation(
        product_id=product_id,
        product_name=f"Product {product_id}",
        publisher="Publisher A",
        channel=channel,
        impressions=impressions,
        cpm=cpm,
        cost=round(impressions * cpm / 1000, 2),
    )


# ===========================================================================
# 1. receive_campaign_brief (the @start step)
# ===========================================================================


class TestReceiveCampaignBrief:
    """Tests for the brief-validation entry point."""

    def test_valid_brief_succeeds(self, flow, valid_campaign_brief):
        """Happy path: valid brief sets state to BRIEF_RECEIVED."""
        flow.state.campaign_brief = valid_campaign_brief

        result = flow.receive_campaign_brief()

        assert result["status"] == "success"
        assert result["brief"] == valid_campaign_brief
        assert flow.state.execution_status == ExecutionStatus.BRIEF_RECEIVED
        assert len(flow.state.errors) == 0

    def test_minimal_brief_succeeds(self, flow, minimal_campaign_brief):
        """Brief with only required fields passes validation."""
        flow.state.campaign_brief = minimal_campaign_brief

        result = flow.receive_campaign_brief()

        assert result["status"] == "success"
        assert flow.state.execution_status == ExecutionStatus.BRIEF_RECEIVED

    def test_missing_single_required_field(self, flow):
        """Missing one required field fails validation."""
        flow.state.campaign_brief = {
            "objectives": ["reach"],
            "budget": 50000,
            "start_date": "2026-04-01",
            # missing end_date and target_audience
        }

        result = flow.receive_campaign_brief()

        assert result["status"] == "failed"
        assert flow.state.execution_status == ExecutionStatus.VALIDATION_FAILED
        assert any("end_date" in err for err in flow.state.errors)

    def test_missing_all_required_fields(self, flow):
        """Empty brief fails with all missing fields listed."""
        flow.state.campaign_brief = {}

        result = flow.receive_campaign_brief()

        assert result["status"] == "failed"
        assert flow.state.execution_status == ExecutionStatus.VALIDATION_FAILED
        assert len(flow.state.errors) >= 1
        # Should mention the missing fields
        error_text = flow.state.errors[0]
        for field in ["objectives", "budget", "start_date", "end_date", "target_audience"]:
            assert field in error_text

    def test_zero_budget_fails(self, flow):
        """Budget of 0 fails validation."""
        flow.state.campaign_brief = {
            "objectives": ["reach"],
            "budget": 0,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {"geo": ["US"]},
        }

        result = flow.receive_campaign_brief()

        assert result["status"] == "failed"
        assert flow.state.execution_status == ExecutionStatus.VALIDATION_FAILED
        assert any("Budget" in e for e in flow.state.errors)

    def test_negative_budget_fails(self, flow):
        """Negative budget fails validation."""
        flow.state.campaign_brief = {
            "objectives": ["awareness"],
            "budget": -1000,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {"geo": ["US"]},
        }

        result = flow.receive_campaign_brief()

        assert result["status"] == "failed"
        assert any("Budget" in e for e in flow.state.errors)

    def test_updated_at_is_set(self, flow, valid_campaign_brief):
        """updated_at timestamp is refreshed on success."""
        flow.state.campaign_brief = valid_campaign_brief
        _before = flow.state.updated_at

        flow.receive_campaign_brief()

        # updated_at should be set (may equal before if sub-millisecond, but should not be None)
        assert flow.state.updated_at is not None


# ===========================================================================
# 2. plan_audience
# ===========================================================================


class TestPlanAudience:
    """Tests for audience planning step."""

    def test_skips_on_failed_brief(self, flow_with_brief):
        """plan_audience passes through upstream failure."""
        failed_result = {"status": "failed", "errors": ["bad brief"]}

        result = flow_with_brief.plan_audience(failed_result)

        assert result["status"] == "failed"

    def test_no_target_audience_skips_planning(self, flow):
        """Empty target_audience results in skipped planning."""
        flow.state.campaign_brief = {
            "objectives": ["reach"],
            "budget": 10000,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {},
        }

        result = flow.plan_audience({"status": "success"})

        assert result["status"] == "success"
        assert result["audience_plan"] is None

    def test_audience_plan_created_with_demographics(self, flow_with_brief):
        """Audience plan includes IDENTITY signal for demographics."""
        result = flow_with_brief.plan_audience({"status": "success"})

        assert result["status"] == "success"
        plan = result["audience_plan"]
        assert plan is not None
        assert "plan_id" in plan
        assert plan["target_demographics"] == {"age": "25-54", "gender": "all"}
        assert SignalType.IDENTITY.value in plan["requested_signal_types"]

    def test_audience_plan_includes_interests(self, flow_with_brief):
        """Interests trigger CONTEXTUAL signal type."""
        result = flow_with_brief.plan_audience({"status": "success"})

        plan = result["audience_plan"]
        assert "technology" in plan["target_interests"]
        assert "fitness" in plan["target_interests"]
        assert SignalType.CONTEXTUAL.value in plan["requested_signal_types"]

    def test_audience_plan_includes_behaviors(self, flow_with_brief):
        """Behaviors trigger REINFORCEMENT signal type."""
        result = flow_with_brief.plan_audience({"status": "success"})

        plan = result["audience_plan"]
        assert "online shoppers" in plan["target_behaviors"]
        assert SignalType.REINFORCEMENT.value in plan["requested_signal_types"]

    def test_coverage_estimates_returned(self, flow_with_brief):
        """Coverage estimates are generated per channel."""
        result = flow_with_brief.plan_audience({"status": "success"})

        estimates = result["coverage_estimates"]
        assert "branding" in estimates
        assert "ctv" in estimates
        assert "mobile_app" in estimates
        assert "performance" in estimates
        # All values should be positive percentages
        for val in estimates.values():
            assert 0 < val <= 100

    def test_coverage_penalty_for_complex_targeting(self, flow_with_brief):
        """Complex targeting (demographics + behaviors + interests) reduces coverage."""
        result = flow_with_brief.plan_audience({"status": "success"})
        estimates = result["coverage_estimates"]

        # With full targeting, all channels should be below their base factors
        # branding base = 85% -> should be reduced
        assert estimates["branding"] < 85.0

    def test_audience_gaps_identified(self, flow_with_brief):
        """Gaps are identified for behavioral targeting."""
        result = flow_with_brief.plan_audience({"status": "success"})

        gaps = result["gaps"]
        assert any("behavioral" in g for g in gaps)

    def test_income_targeting_gap(self, flow):
        """Income targeting produces a specific gap warning."""
        flow.state.campaign_brief = {
            "objectives": ["reach"],
            "budget": 50000,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {
                "demographics": {"income": "100k+"},
            },
        }

        result = flow.plan_audience({"status": "success"})

        gaps = result["gaps"]
        assert any("income" in g for g in gaps)

    def test_audience_state_is_stored(self, flow_with_brief):
        """Audience plan and coverage are stored in flow state."""
        flow_with_brief.plan_audience({"status": "success"})

        assert flow_with_brief.state.audience_plan is not None
        assert len(flow_with_brief.state.audience_coverage_estimates) > 0

    def test_exception_does_not_fail_flow(self, flow):
        """Errors during audience planning are non-fatal."""
        flow.state.campaign_brief = {
            "objectives": ["reach"],
            "budget": 50000,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {"geo": ["US"]},
        }

        # Monkey-patch to raise
        flow._create_audience_plan = MagicMock(side_effect=RuntimeError("oops"))

        result = flow.plan_audience({"status": "success"})

        # Should not fail the flow
        assert result["status"] == "success"
        assert result["audience_plan"] is None
        assert any("warning" in e.lower() for e in flow.state.errors)

    def test_audience_expansion_defaults(self, flow_with_brief):
        """Audience expansion is enabled by default with factor 1.0."""
        result = flow_with_brief.plan_audience({"status": "success"})

        plan = result["audience_plan"]
        assert plan["audience_expansion_enabled"] is True
        assert plan["expansion_factor"] == 1.0


# ===========================================================================
# 3. JSON-block extraction + default allocation helpers
# ===========================================================================
# The old _parse_allocations was split into:
#   _extract_json_block(text) -> dict | None
#   _default_allocations() -> dict
# The combined behaviour (parse-or-default) now lives in the
# _extract_allocations() pipeline (see test_allocate_budget_extraction.py).


class TestExtractJsonBlock:
    """Tests for the JSON-block extraction helper."""

    def test_valid_json_parsed(self, flow_with_brief):
        """Valid JSON string is parsed correctly."""
        json_str = json.dumps(
            {
                "branding": {"budget": 40000, "percentage": 40, "rationale": "Awareness"},
                "ctv": {"budget": 20000, "percentage": 20, "rationale": "Video"},
            }
        )

        result = flow_with_brief._extract_json_block(json_str)

        assert result is not None
        assert result["branding"]["budget"] == 40000
        assert result["ctv"]["percentage"] == 20

    def test_json_embedded_in_text(self, flow_with_brief):
        """JSON embedded in surrounding text is extracted."""
        text = (
            "Here is my analysis:\n"
            '{"branding": {"budget": 50000, "percentage": 50, "rationale": "Test"}}\nDone.'
        )

        result = flow_with_brief._extract_json_block(text)

        assert result is not None
        assert result["branding"]["budget"] == 50000

    def test_invalid_json_returns_none(self, flow_with_brief):
        """Invalid JSON returns None (callers decide how to fall back)."""
        assert flow_with_brief._extract_json_block("This is not JSON at all") is None

    def test_empty_string_returns_none(self, flow_with_brief):
        """Empty string returns None."""
        assert flow_with_brief._extract_json_block("") is None


class TestDefaultAllocations:
    """Tests for the default allocation split used as a last-resort fallback."""

    def test_default_allocation_uses_budget(self, flow_with_brief):
        """Default allocation distributes the full campaign budget."""
        budget = flow_with_brief.state.campaign_brief["budget"]

        defaults = flow_with_brief._default_allocations()

        total_budget = sum(v["budget"] for v in defaults.values())
        assert total_budget == budget

    def test_default_allocation_percentages_sum_to_100(self, flow_with_brief):
        """Default percentages add up to 100%."""
        defaults = flow_with_brief._default_allocations()
        total_pct = sum(v["percentage"] for v in defaults.values())
        assert total_pct == 100

    def test_default_allocation_has_all_channels(self, flow_with_brief):
        """Default split includes every channel name expected by downstream listeners."""
        defaults = flow_with_brief._default_allocations()
        for ch in ("branding", "performance", "ctv", "mobile_app"):
            assert ch in defaults


# ===========================================================================
# 4. allocate_budget
# ===========================================================================


class TestAllocateBudget:
    """Tests for the budget allocation step."""

    def test_skips_on_failed_audience(self, flow_with_brief):
        """allocate_budget passes through upstream failure."""
        result = flow_with_brief.allocate_budget({"status": "failed", "error": "oops"})

        assert result["status"] == "failed"

    @patch("ad_buyer.flows.deal_booking_flow.create_portfolio_crew")
    def test_successful_allocation(self, mock_create_crew, flow_with_brief):
        """Valid crew result populates budget_allocations in state."""
        from types import SimpleNamespace

        from ad_buyer.crews.portfolio_crew import (
            BudgetAllocationOutput,
            _ChannelAllocationOut,
        )

        pyd = BudgetAllocationOutput(
            branding=_ChannelAllocationOut(budget=40000, percentage=40, rationale="Awareness"),
            performance=_ChannelAllocationOut(budget=30000, percentage=30, rationale="Conversions"),
            ctv=_ChannelAllocationOut(budget=20000, percentage=20, rationale="Video reach"),
            mobile_app=_ChannelAllocationOut(budget=10000, percentage=10, rationale="App installs"),
        )
        crew_output = SimpleNamespace(
            tasks_output=[SimpleNamespace(pydantic=pyd, json_dict=None, raw="")],
            raw="",
        )
        mock_crew = MagicMock()
        mock_crew.kickoff.return_value = crew_output
        mock_create_crew.return_value = mock_crew

        result = flow_with_brief.allocate_budget({"status": "success"})

        assert result["status"] == "success"
        assert len(flow_with_brief.state.budget_allocations) == 4
        assert flow_with_brief.state.execution_status == ExecutionStatus.BUDGET_ALLOCATED

    @patch("ad_buyer.flows.deal_booking_flow.create_portfolio_crew")
    def test_zero_budget_channels_excluded(self, mock_create_crew, flow_with_brief):
        """Channels with 0 budget are not stored in allocations."""
        from types import SimpleNamespace

        from ad_buyer.crews.portfolio_crew import (
            BudgetAllocationOutput,
            _ChannelAllocationOut,
        )

        pyd = BudgetAllocationOutput(
            branding=_ChannelAllocationOut(budget=50000, percentage=50, rationale="Main"),
            ctv=_ChannelAllocationOut(budget=50000, percentage=50, rationale="Video"),
            performance=_ChannelAllocationOut(budget=0, percentage=0, rationale="Not needed"),
            mobile_app=_ChannelAllocationOut(budget=0, percentage=0, rationale="Not needed"),
        )
        crew_output = SimpleNamespace(
            tasks_output=[SimpleNamespace(pydantic=pyd, json_dict=None, raw="")],
            raw="",
        )
        mock_crew = MagicMock()
        mock_crew.kickoff.return_value = crew_output
        mock_create_crew.return_value = mock_crew

        _result = flow_with_brief.allocate_budget({"status": "success"})

        assert "branding" in flow_with_brief.state.budget_allocations
        assert "ctv" in flow_with_brief.state.budget_allocations
        assert "performance" not in flow_with_brief.state.budget_allocations
        assert "mobile_app" not in flow_with_brief.state.budget_allocations

    @patch("ad_buyer.flows.deal_booking_flow.create_portfolio_crew")
    def test_crew_exception_fails_gracefully(self, mock_create_crew, flow_with_brief):
        """Exception in crew kickoff sets FAILED status."""
        mock_create_crew.side_effect = RuntimeError("LLM unavailable")

        result = flow_with_brief.allocate_budget({"status": "success"})

        assert result["status"] == "failed"
        assert flow_with_brief.state.execution_status == ExecutionStatus.FAILED
        assert len(flow_with_brief.state.errors) > 0


# ===========================================================================
# 5. Channel research steps
# ===========================================================================


class TestChannelResearch:
    """Tests for the four parallel channel research steps."""

    def _mock_crew_result(self, products):
        """Return a mock crew whose kickoff returns a JSON product list."""
        crew = MagicMock()
        crew.kickoff.return_value = json.dumps(products)
        return crew

    # --- research_branding ---

    def test_branding_skips_on_failed_allocation(self, flow_with_allocations):
        result = flow_with_allocations.research_branding({"status": "failed"})
        assert result["status"] == "skipped"

    def test_branding_skips_no_budget(self, flow_with_brief):
        """Branding research skips if no branding allocation."""
        flow_with_brief.state.budget_allocations = {}

        result = flow_with_brief.research_branding({"status": "success"})

        assert result["status"] == "no_budget"

    @patch("ad_buyer.flows.deal_booking_flow.create_branding_crew")
    def test_branding_success(self, mock_create_crew, flow_with_allocations):
        """Successful branding research stores recommendations."""
        products = [
            {
                "product_id": "brand_1",
                "product_name": "Homepage Banner",
                "publisher": "PubA",
                "format": "display",
                "impressions": 500000,
                "cpm": 18.0,
                "cost": 9000,
                "rationale": "High visibility",
            }
        ]
        mock_create_crew.return_value = self._mock_crew_result(products)

        result = flow_with_allocations.research_branding({"status": "success"})

        assert result["status"] == "success"
        assert result["count"] == 1
        assert "branding" in flow_with_allocations.state.channel_recommendations

    @patch("ad_buyer.flows.deal_booking_flow.create_branding_crew")
    def test_branding_crew_failure(self, mock_create_crew, flow_with_allocations):
        """Crew exception is caught and reported."""
        mock_create_crew.side_effect = RuntimeError("Crew error")

        result = flow_with_allocations.research_branding({"status": "success"})

        assert result["status"] == "failed"
        assert len(flow_with_allocations.state.errors) > 0

    # --- research_ctv ---

    def test_ctv_skips_on_failed_allocation(self, flow_with_allocations):
        result = flow_with_allocations.research_ctv({"status": "failed"})
        assert result["status"] == "skipped"

    def test_ctv_skips_no_budget(self, flow_with_brief):
        flow_with_brief.state.budget_allocations = {}
        result = flow_with_brief.research_ctv({"status": "success"})
        assert result["status"] == "no_budget"

    @patch("ad_buyer.flows.deal_booking_flow.create_ctv_crew")
    def test_ctv_success(self, mock_create_crew, flow_with_allocations):
        products = [
            {
                "product_id": "ctv_1",
                "product_name": "Streaming Pre-roll",
                "publisher": "StreamCo",
                "format": "video",
                "impressions": 300000,
                "cpm": 28.0,
                "cost": 8400,
                "rationale": "Premium CTV",
            }
        ]
        mock_create_crew.return_value = self._mock_crew_result(products)

        result = flow_with_allocations.research_ctv({"status": "success"})

        assert result["status"] == "success"
        assert result["count"] == 1
        assert "ctv" in flow_with_allocations.state.channel_recommendations

    @patch("ad_buyer.flows.deal_booking_flow.create_ctv_crew")
    def test_ctv_crew_failure(self, mock_create_crew, flow_with_allocations):
        mock_create_crew.side_effect = RuntimeError("CTV error")
        result = flow_with_allocations.research_ctv({"status": "success"})
        assert result["status"] == "failed"

    # --- research_mobile ---

    def test_mobile_skips_on_failed_allocation(self, flow_with_allocations):
        result = flow_with_allocations.research_mobile({"status": "failed"})
        assert result["status"] == "skipped"

    def test_mobile_skips_no_budget(self, flow_with_brief):
        flow_with_brief.state.budget_allocations = {}
        result = flow_with_brief.research_mobile({"status": "success"})
        assert result["status"] == "no_budget"

    @patch("ad_buyer.flows.deal_booking_flow.create_mobile_crew")
    def test_mobile_success(self, mock_create_crew, flow_with_allocations):
        products = [
            {
                "product_id": "mob_1",
                "product_name": "In-App Interstitial",
                "publisher": "AppNet",
                "format": "interstitial",
                "impressions": 200000,
                "cpm": 12.0,
                "cost": 2400,
                "rationale": "Low fraud",
            }
        ]
        mock_create_crew.return_value = self._mock_crew_result(products)

        result = flow_with_allocations.research_mobile({"status": "success"})

        assert result["status"] == "success"
        assert "mobile_app" in flow_with_allocations.state.channel_recommendations

    @patch("ad_buyer.flows.deal_booking_flow.create_mobile_crew")
    def test_mobile_crew_failure(self, mock_create_crew, flow_with_allocations):
        mock_create_crew.side_effect = RuntimeError("Mobile error")
        result = flow_with_allocations.research_mobile({"status": "success"})
        assert result["status"] == "failed"

    # --- research_performance ---

    def test_performance_skips_on_failed_allocation(self, flow_with_allocations):
        result = flow_with_allocations.research_performance({"status": "failed"})
        assert result["status"] == "skipped"

    def test_performance_skips_no_budget(self, flow_with_brief):
        flow_with_brief.state.budget_allocations = {}
        result = flow_with_brief.research_performance({"status": "success"})
        assert result["status"] == "no_budget"

    @patch("ad_buyer.flows.deal_booking_flow.create_performance_crew")
    def test_performance_success(self, mock_create_crew, flow_with_allocations):
        products = [
            {
                "product_id": "perf_1",
                "product_name": "Retargeting Bundle",
                "publisher": "AdNet",
                "format": "display",
                "impressions": 800000,
                "cpm": 10.0,
                "cost": 8000,
                "rationale": "High ROAS",
            }
        ]
        mock_create_crew.return_value = self._mock_crew_result(products)

        result = flow_with_allocations.research_performance({"status": "success"})

        assert result["status"] == "success"
        assert "performance" in flow_with_allocations.state.channel_recommendations

    @patch("ad_buyer.flows.deal_booking_flow.create_performance_crew")
    def test_performance_crew_failure(self, mock_create_crew, flow_with_allocations):
        mock_create_crew.side_effect = RuntimeError("Performance error")
        result = flow_with_allocations.research_performance({"status": "success"})
        assert result["status"] == "failed"


# ===========================================================================
# 6. _create_channel_brief
# ===========================================================================


class TestCreateChannelBrief:
    """Tests for the channel brief helper."""

    def test_channel_brief_structure(self, flow_with_allocations):
        """Channel brief contains all required fields."""
        alloc = flow_with_allocations.state.budget_allocations["branding"]
        brief = flow_with_allocations._create_channel_brief("branding", alloc)

        assert brief["channel"] == "branding"
        assert brief["budget"] == 40000
        # The channel brief is consumed by channel_crews._build_channel_crew,
        # which reads snake_case keys (start_date/end_date/target_audience).
        # It must therefore be dumped WITHOUT by_alias so producer and
        # consumer agree.
        assert brief["start_date"] == "2026-04-01"
        assert brief["end_date"] == "2026-04-30"
        assert (
            brief["target_audience"]
            == flow_with_allocations.state.campaign_brief["target_audience"]
        )

    def test_channel_brief_flight_dates_reach_crew_research_task(self, flow_with_allocations):
        """Flight dates must thread into the channel crew's research task text.

        Regression: the POST /bookings brief carries
        start_date/end_date, but _create_channel_brief dumped the ChannelBrief
        with by_alias=True (startDate/endDate) while _build_channel_crew reads
        snake_case (start_date/end_date). The mismatch rendered the research
        task's "Flight:" line as "Flight: None to None", so the real LLM crew
        agents reported "Flight Dates Missing" and refused to finalize. This
        asserts the dates reach the exact text the research agent reads.
        """
        from ad_buyer.crews.channel_crews import create_branding_crew

        alloc = flow_with_allocations.state.budget_allocations["branding"]
        channel_brief = flow_with_allocations._create_channel_brief("branding", alloc)

        crew = create_branding_crew(flow_with_allocations._client, channel_brief)
        research_description = crew.tasks[0].description

        assert "2026-04-01" in research_description
        assert "2026-04-30" in research_description
        assert "None to None" not in research_description


# ===========================================================================
# 7. _parse_recommendations
# ===========================================================================


class TestParseRecommendations:
    """Tests for recommendation parsing from crew results."""

    def test_valid_json_array(self, flow):
        """Valid JSON array of products is parsed into ProductRecommendation objects."""
        products = [
            {
                "product_id": "p1",
                "product_name": "Banner A",
                "publisher": "PubA",
                "format": "display",
                "impressions": 100000,
                "cpm": 12.0,
                "cost": 1200,
                "rationale": "Good fit",
            },
            {
                "product_id": "p2",
                "product_name": "Video B",
                "publisher": "PubB",
                "format": "video",
                "impressions": 200000,
                "cpm": 20.0,
                "cost": 4000,
                "rationale": "Premium",
            },
        ]
        result_str = json.dumps(products)

        recs = flow._parse_recommendations(result_str, "branding")

        assert len(recs) == 2
        assert recs[0].product_id == "p1"
        assert recs[0].channel == "branding"
        assert recs[1].impressions == 200000

    def test_json_in_surrounding_text(self, flow):
        """JSON array embedded in text is still parsed."""
        text = 'Recommendations:\n[{"product_id": "x", "product_name": "Test", "publisher": "P", "impressions": 50000, "cpm": 10, "cost": 500}]\nEnd.'  # noqa: E501

        recs = flow._parse_recommendations(text, "ctv")

        assert len(recs) == 1
        assert recs[0].channel == "ctv"

    def test_invalid_json_returns_empty(self, flow):
        """Non-JSON text returns empty list."""
        recs = flow._parse_recommendations("No products found.", "branding")
        assert recs == []

    def test_empty_string_returns_empty(self, flow):
        """Empty string returns empty list."""
        recs = flow._parse_recommendations("", "branding")
        assert recs == []

    def test_partial_product_data(self, flow):
        """Products with missing optional fields still parse."""
        products = [
            {
                "product_id": "p1",
                "product_name": "Minimal",
                "publisher": "PubA",
                # missing format, rationale
                "impressions": 10000,
                "cpm": 5.0,
                "cost": 50,
            }
        ]
        recs = flow._parse_recommendations(json.dumps(products), "performance")

        assert len(recs) == 1
        assert recs[0].format is None


class TestExtractRecommendationItems:
    """Tests for _extract_recommendation_items on real crew-output shapes.

    The hierarchical channel crews return prose + a ```json fence holding
    an OBJECT with a "recommendations" array (see rig run #13),
    sometimes with bracketed echoes (objectives lists) in the surrounding
    prose. Extraction must be deterministic and survive all of these.
    """

    ITEMS = [
        {
            "product_id": "prod-b41e2339",
            "product_name": "Premium Display - Homepage",
            "publisher": "seller-premium-pub-001",
            "impressions": 1666666,
            "cpm": 15.0,
            "cost": 24999.99,
        },
        {
            "product_id": "prod-6fa6d961",
            "product_name": "Standard Display - ROS",
            "publisher": "seller-premium-pub-001",
            "impressions": 3125000,
            "cpm": 8.0,
            "cost": 25000.00,
        },
    ]

    def _fenced_object(self, items):
        payload = json.dumps({"recommendations": items, "summary": "s"}, indent=2)
        return "```json\n" + payload + "\n```"

    def test_fenced_object_with_recommendations_array(self, flow):
        """Prose + fenced object + trailing prose: the real run #13 shape."""
        text = (
            "Based on my comprehensive review, here are my recommendations:\n\n"
            + self._fenced_object(self.ITEMS)
            + "\n\n**CRITICAL NOTES:**\n\n1. Inventory scarcity.\n"
        )
        items = DealBookingFlow._extract_recommendation_items(text)
        assert len(items) == 2
        assert items[0]["product_id"] == "prod-b41e2339"

    def test_objectives_echo_before_fence_does_not_poison_extraction(self, flow):
        """A Python-repr list echo before the fence must not break extraction.

        The manager agent can echo the brief's objectives as a Python list
        repr (single quotes) before its final answer. The legacy
        first-"[" / last-"]" slice starts at that echo, json.loads fails,
        and extraction silently yields ZERO recommendations.
        """
        text = (
            "Objectives: ['Book programmatic_guaranteed deals for August 2026']\n\n"
            "Final recommendations:\n\n"
            + self._fenced_object(self.ITEMS)
            + "\n\nProceed to approval.\n"
        )
        items = DealBookingFlow._extract_recommendation_items(text)
        assert len(items) == 2
        assert items[0]["product_id"] == "prod-b41e2339"

    def test_last_parsing_fenced_block_wins(self, flow):
        """With several fenced blocks, the LAST parseable one is the answer."""
        first = "```json\n" + json.dumps([{"product_id": "draft", "cpm": 1}]) + "\n```"
        text = (
            "Draft findings:\n"
            + first
            + "\n\nRevised final answer:\n"
            + self._fenced_object(self.ITEMS)
            + "\nDone.\n"
        )
        items = DealBookingFlow._extract_recommendation_items(text)
        assert len(items) == 2
        assert items[0]["product_id"] == "prod-b41e2339"

    def test_fenced_bare_array(self, flow):
        """A fenced bare array (the documented expected_output shape) works."""
        text = "Here you go:\n```json\n" + json.dumps(self.ITEMS) + "\n```\n"
        items = DealBookingFlow._extract_recommendation_items(text)
        assert len(items) == 2

    def test_unfenced_object_with_recommendations(self, flow):
        """A bare top-level object with a recommendations list is handled."""
        text = (
            "Result:\n"
            + json.dumps({"recommendations": self.ITEMS, "total_cost": 49999.99})
            + "\n(see item [1] above)\n"
        )
        items = DealBookingFlow._extract_recommendation_items(text)
        assert len(items) == 2

    def test_bare_array_slice_fallback_still_works(self, flow):
        """Legacy behavior: an unfenced array in prose still extracts."""
        text = "Recommendations:\n" + json.dumps(self.ITEMS) + "\nEnd."
        items = DealBookingFlow._extract_recommendation_items(text)
        assert len(items) == 2

    def test_no_json_returns_empty(self, flow):
        assert DealBookingFlow._extract_recommendation_items("No products found.") == []

    def test_malformed_fence_falls_back_to_slice(self, flow):
        """An unparseable fence must not mask a valid bare array elsewhere."""
        text = (
            "```json\n{not valid json}\n```\n"
            "But the final list is:\n" + json.dumps(self.ITEMS) + "\n"
        )
        items = DealBookingFlow._extract_recommendation_items(text)
        assert len(items) == 2


# ===========================================================================
# 8. consolidate_recommendations
# ===========================================================================


class TestConsolidateRecommendations:
    """Tests for consolidating channel recommendations."""

    def test_waiting_when_channels_pending(self, flow_with_allocations):
        """Returns waiting status if not all channels have reported."""
        flow_with_allocations.state.channel_recommendations = {
            "branding": [_make_recommendation("b1", "branding")],
        }

        result = flow_with_allocations.consolidate_recommendations(
            {"channel": "branding", "status": "success"}
        )

        assert result["status"] == "waiting"
        assert len(result["pending"]) > 0

    def test_all_channels_reported(self, flow_with_allocations):
        """All active channels reported triggers consolidation."""
        flow_with_allocations.state.channel_recommendations = {
            "branding": [_make_recommendation("b1", "branding")],
            "performance": [_make_recommendation("p1", "performance")],
            "ctv": [_make_recommendation("c1", "ctv")],
            "mobile_app": [_make_recommendation("m1", "mobile_app")],
        }

        result = flow_with_allocations.consolidate_recommendations(
            {"channel": "mobile_app", "status": "success"}
        )

        assert result["status"] == "ready_for_approval"
        assert result["total_recommendations"] == 4
        assert flow_with_allocations.state.execution_status == ExecutionStatus.AWAITING_APPROVAL
        # All recommendations should be pending_approval
        for rec in flow_with_allocations.state.pending_approvals:
            assert rec.status == "pending_approval"

    def test_only_active_channels_counted(self, flow_with_brief):
        """Only channels with budget > 0 are considered active."""
        flow_with_brief.state.budget_allocations = {
            "branding": ChannelAllocation(
                channel="branding", budget=100000, percentage=100, rationale="All in"
            ),
        }
        flow_with_brief.state.channel_recommendations = {
            "branding": [_make_recommendation("b1", "branding")],
        }

        result = flow_with_brief.consolidate_recommendations(
            {"channel": "branding", "status": "success"}
        )

        assert result["status"] == "ready_for_approval"
        assert result["total_recommendations"] == 1


# ===========================================================================
# 9. approve_recommendations / approve_all / _execute_bookings
# ===========================================================================


class TestApprovalAndBooking:
    """Tests for the approval and booking execution phase."""

    def _setup_pending_approvals(self, flow):
        """Helper to set up pending approvals."""
        recs = [
            _make_recommendation("prod_a", "branding", 500000, 15.0),
            _make_recommendation("prod_b", "ctv", 300000, 25.0),
            _make_recommendation("prod_c", "performance", 800000, 10.0),
        ]
        for rec in recs:
            rec.status = "pending_approval"
        flow.state.pending_approvals = recs
        flow.state.execution_status = ExecutionStatus.AWAITING_APPROVAL
        return recs

    def test_approve_specific_ids(self, flow):
        """Approving specific IDs books only those."""
        self._setup_pending_approvals(flow)

        result = flow.approve_recommendations(["prod_a", "prod_c"])

        assert result["status"] == "success"
        assert result["booked"] == 2
        assert flow.state.execution_status == ExecutionStatus.COMPLETED
        # Check statuses
        statuses = {r.product_id: r.status for r in flow.state.pending_approvals}
        assert statuses["prod_a"] == "approved"
        assert statuses["prod_b"] == "rejected"
        assert statuses["prod_c"] == "approved"

    def test_approve_all(self, flow):
        """approve_all approves every pending recommendation."""
        self._setup_pending_approvals(flow)

        result = flow.approve_all()

        assert result["status"] == "success"
        assert result["booked"] == 3
        assert all(r.status == "approved" for r in flow.state.pending_approvals)

    def test_approve_none(self, flow):
        """Approving empty list books nothing."""
        self._setup_pending_approvals(flow)

        result = flow.approve_recommendations([])

        assert result["status"] == "success"
        assert result["booked"] == 0
        assert result["message"] == "No recommendations approved"
        assert all(r.status == "rejected" for r in flow.state.pending_approvals)

    def test_booked_lines_created(self, flow):
        """Booked lines carry the SELLER-issued deal id and confirmed terms."""
        self._setup_pending_approvals(flow)

        flow.approve_recommendations(["prod_a"])

        assert len(flow.state.booked_lines) == 1
        booked = flow.state.booked_lines[0]
        assert booked.deal_id == "SELLER-DEAL-prod_a"  # seller-issued, never minted locally
        assert booked.quote_id == "quote-prod_a"
        assert booked.product_id == "prod_a"
        assert booked.channel == "branding"
        assert booked.impressions == 500000
        assert booked.cpm == 15.0
        assert booked.cost == 7500.0  # 500000 * 15.0 / 1000
        assert booked.booking_status == "active"
        assert booked.order_id is None  # no placeholder OpenDirect order ids
        assert isinstance(booked.booked_at, datetime)

    def test_handoff_passes_binding_approved_terms(self, flow, mock_orchestrator):
        """The orchestrator receives the approved terms as hard bounds."""
        self._setup_pending_approvals(flow)

        flow.approve_recommendations(["prod_a"])

        assert mock_orchestrator.orchestrate.call_count == 1
        kwargs = mock_orchestrator.orchestrate.call_args.kwargs
        assert kwargs["budget"] == 7500.0  # approved cost is the budget ceiling
        assert kwargs["max_deals"] == 1
        assert kwargs["inventory_requirements"].max_cpm == 15.0
        assert kwargs["deal_params"].product_id == "prod_a"
        assert kwargs["deal_params"].impressions == 500000
        assert kwargs["deal_params"].target_cpm == 15.0

    def test_orchestrator_failure_isolated_per_recommendation(self, flow, mock_orchestrator):
        """One failed booking does not abort the others."""
        self._setup_pending_approvals(flow)
        call_count = {"n": 0}

        async def _flaky(inventory_requirements, deal_params, budget, max_deals=3):
            call_count["n"] += 1
            if deal_params.product_id == "prod_b":
                raise RuntimeError("seller unreachable")
            return await _fake_orchestrate(inventory_requirements, deal_params, budget, max_deals)

        mock_orchestrator.orchestrate.side_effect = _flaky

        result = flow.approve_all()

        assert call_count["n"] == 3
        assert result["status"] == "success"
        assert result["booked"] == 2
        assert len(result["failed"]) == 1
        assert result["failed"][0]["product_id"] == "prod_b"
        assert any("prod_b" in err for err in flow.state.errors)

    def test_all_bookings_failed_marks_flow_failed(self, flow, mock_orchestrator):
        """When no seller issues a deal, the flow ends FAILED, not COMPLETED."""
        self._setup_pending_approvals(flow)
        mock_orchestrator.orchestrate.side_effect = RuntimeError("registry down")

        result = flow.approve_all()

        assert result["status"] == "failed"
        assert result["booked"] == 0
        assert flow.state.execution_status == ExecutionStatus.FAILED

    def test_seller_approval_hold_is_pending_not_failed(self, flow, mock_orchestrator):
        """A seller holding every booking (HTTP 202) is pending, not FAILED (buyer#155)."""
        self._setup_pending_approvals(flow)

        async def _held(inventory_requirements, deal_params, budget, max_deals=3):
            return OrchestrationResult(
                discovered_sellers=[MagicMock(agent_id="seller-1")],
                quote_results=[],
                ranked_quotes=[],
                selection=DealSelection(
                    booked_deals=[],
                    failed_bookings=[],
                    total_spend=0.0,
                    remaining_budget=budget,
                    pending_approvals=[
                        {
                            "quote_id": f"quote-{deal_params.product_id}",
                            "approval_id": f"apr-{deal_params.product_id}",
                            "seller_id": "seller-1",
                            "seller_url": "http://seller-1",
                            "reserved_spend": 0.0,
                            "message": "held",
                        }
                    ],
                ),
            )

        mock_orchestrator.orchestrate.side_effect = _held

        result = flow.approve_all()

        assert result["status"] == "pending_seller_approval"
        assert result["booked"] == 0
        assert result["failed"] == []
        assert len(result["pending_seller_approval"]) == 3
        assert {e["approval_id"] for e in flow.state.seller_pending_approvals} == {
            "apr-prod_a",
            "apr-prod_b",
            "apr-prod_c",
        }
        assert flow.state.execution_status == ExecutionStatus.COMPLETED
        assert flow.state.errors == []

    def _hold_everything(self, flow, mock_orchestrator):
        """Approve all three recommendations with every booking held (HTTP 202)."""
        self._setup_pending_approvals(flow)

        async def _held(inventory_requirements, deal_params, budget, max_deals=3):
            pid = deal_params.product_id
            return OrchestrationResult(
                discovered_sellers=[MagicMock(agent_id="seller-1")],
                quote_results=[],
                ranked_quotes=[],
                selection=DealSelection(
                    booked_deals=[],
                    failed_bookings=[],
                    total_spend=0.0,
                    remaining_budget=budget,
                    pending_approvals=[
                        {
                            "quote_id": f"quote-{pid}",
                            "approval_id": f"apr-{pid}",
                            "seller_id": "seller-1",
                            "seller_url": "http://seller-1",
                            "reserved_spend": 0.0,
                            "message": "held",
                            "booking_request": {"quote_id": f"quote-{pid}"},
                        }
                    ],
                ),
            )

        mock_orchestrator.orchestrate.side_effect = _held
        assert flow.approve_all()["status"] == "pending_seller_approval"

    def test_resubmit_books_approved_drops_rejected_keeps_undecided(self, flow, mock_orchestrator):
        """Resubmitting held bookings: approved -> booked line, rejected -> failed, else held."""
        self._hold_everything(flow, mock_orchestrator)

        async def _resubmit(entry):
            quote_id = entry["quote_id"]
            out = {"quote_id": quote_id, "approval_id": entry["approval_id"]}
            if quote_id == "quote-prod_a":
                params = MagicMock(
                    product_id="prod_a",
                    deal_type="PD",
                    target_cpm=12.0,
                    impressions=500000,
                    flight_start="2026-04-01",
                    flight_end="2026-04-30",
                )
                return {**out, "status": "booked", "deal": _make_seller_deal_response(params)}
            if quote_id == "quote-prod_b":
                return {**out, "status": "rejected", "error_code": "booking_rejected"}
            return {**out, "status": "pending", "approval_id": "apr-new"}

        mock_orchestrator.resubmit_pending_booking.side_effect = _resubmit

        result = flow.resubmit_seller_approvals()

        # Each held entry is passed back as held (same request).
        sent = [c.args[0] for c in mock_orchestrator.resubmit_pending_booking.call_args_list]
        assert [e["booking_request"]["quote_id"] for e in sent] == [
            "quote-prod_a",
            "quote-prod_b",
            "quote-prod_c",
        ]
        assert result["status"] == "success"
        assert result["booked"] == 1
        assert [b.deal_id for b in flow.state.booked_lines] == ["SELLER-DEAL-prod_a"]
        assert flow.state.booked_lines[0].seller_id == "seller-1"
        assert [f["product_id"] for f in result["failed"]] == ["prod_b"]
        # The undecided one stays held, with the seller's latest approval id.
        assert [
            (e["product_id"], e["approval_id"]) for e in flow.state.seller_pending_approvals
        ] == [("prod_c", "apr-new")]
        assert result["pending_seller_approval"] == flow.state.seller_pending_approvals
        assert {r["status"] for r in result["resubmitted"]} == {"booked", "rejected", "pending"}
        assert all("deal" not in r for r in result["resubmitted"])

    @pytest.mark.parametrize(
        ("outcome", "error_code"),
        [("error", "timeout"), ("already_booked", "quote_already_booked")],
    )
    def test_resubmit_unknown_or_already_booked_stays_held_never_failed(
        self, flow, mock_orchestrator, outcome, error_code
    ):
        """A transport error or ``quote_already_booked`` may mean the seller booked it."""
        self._hold_everything(flow, mock_orchestrator)
        for i, rec in enumerate(flow.state.pending_approvals):
            rec._store_deal_id = i + 1
        flow._persist_deal_status = MagicMock()

        async def _resubmit(entry):
            return {
                "quote_id": entry["quote_id"],
                "approval_id": entry["approval_id"],
                "status": outcome,
                "error_code": error_code,
            }

        mock_orchestrator.resubmit_pending_booking.side_effect = _resubmit
        result = flow.resubmit_seller_approvals()

        assert result["status"] == "pending_seller_approval"
        assert result["failed"] == []
        assert len(flow.state.seller_pending_approvals) == 3
        assert all(c.args[1] != "failed" for c in flow._persist_deal_status.call_args_list)
        assert not any("rejected" in e for e in flow.state.errors)
        if outcome == "already_booked":
            assert any("already booked" in e for e in flow.state.errors)

    def test_resubmit_all_undecided_stays_pending(self, flow, mock_orchestrator):
        self._hold_everything(flow, mock_orchestrator)

        async def _pending(entry):
            return {
                "quote_id": entry["quote_id"],
                "approval_id": entry["approval_id"],
                "status": "pending",
            }

        mock_orchestrator.resubmit_pending_booking.side_effect = _pending
        result = flow.resubmit_seller_approvals()
        assert result["status"] == "pending_seller_approval"
        assert len(flow.state.seller_pending_approvals) == 3
        assert flow.state.booked_lines == []

    def test_resubmit_all_rejected_is_failed(self, flow, mock_orchestrator):
        self._hold_everything(flow, mock_orchestrator)

        async def _rejected(entry):
            return {
                "quote_id": entry["quote_id"],
                "approval_id": entry["approval_id"],
                "status": "expired",
                "error_code": "quote_expired",
            }

        mock_orchestrator.resubmit_pending_booking.side_effect = _rejected
        result = flow.resubmit_seller_approvals()
        assert result["status"] == "failed"
        assert flow.state.seller_pending_approvals == []
        assert len(result["failed"]) == 3

    def test_resubmit_with_nothing_held_calls_no_seller(self, flow, mock_orchestrator):
        result = flow.resubmit_seller_approvals()
        assert result["resubmitted"] == []
        mock_orchestrator.resubmit_pending_booking.assert_not_called()

    def test_orchestrate_called_once_per_approved_recommendation(self, flow, mock_orchestrator):
        """Composition: one orchestrate call per approved recommendation.

        (Moved from the retired CampaignPipeline execute_booking tests —
        the per-channel orchestrator composition now lives on the flow.)
        """
        self._setup_pending_approvals(flow)

        flow.approve_all()

        assert mock_orchestrator.orchestrate.call_count == 3
        media_types = [
            call.kwargs["inventory_requirements"].media_type
            for call in mock_orchestrator.orchestrate.call_args_list
        ]
        # branding/performance -> display, ctv -> ctv (channel mapping)
        assert sorted(media_types) == ["ctv", "display", "display"]

    def test_deal_booked_event_emitted_with_seller_deal_id(self, flow):
        """DEAL_BOOKED events key on the seller-issued deal id."""
        from ad_buyer.events.models import EventType

        self._setup_pending_approvals(flow)

        with patch("ad_buyer.flows.deal_booking_flow.emit_event_sync") as emit:
            flow.approve_recommendations(["prod_a"])

        booked_calls = [
            c for c in emit.call_args_list if c.args and c.args[0] == EventType.DEAL_BOOKED
        ]
        assert len(booked_calls) == 1
        call = booked_calls[0]
        assert call.kwargs["deal_id"] == "SELLER-DEAL-prod_a"
        assert call.kwargs["payload"]["quote_id"] == "quote-prod_a"

    def test_total_cost_and_impressions(self, flow):
        """Result includes aggregated totals."""
        self._setup_pending_approvals(flow)

        result = flow.approve_all()

        expected_cost = 7500.0 + 7500.0 + 8000.0
        expected_impressions = 500000 + 300000 + 800000
        assert result["total_cost"] == expected_cost
        assert result["total_impressions"] == expected_impressions

    def test_approve_nonexistent_id(self, flow):
        """Approving a non-existent ID quietly ignores it."""
        self._setup_pending_approvals(flow)

        result = flow.approve_recommendations(["nonexistent_id"])

        assert result["status"] == "success"
        assert result["booked"] == 0

    def test_execution_status_transitions(self, flow):
        """Status transitions through EXECUTING_BOOKINGS to COMPLETED."""
        self._setup_pending_approvals(flow)
        assert flow.state.execution_status == ExecutionStatus.AWAITING_APPROVAL

        flow.approve_all()

        assert flow.state.execution_status == ExecutionStatus.COMPLETED


# ===========================================================================
# 10. get_status
# ===========================================================================


class TestGetStatus:
    """Tests for the status reporting method."""

    def test_initial_status(self, flow):
        """Fresh flow reports INITIALIZED status."""
        status = flow.get_status()

        assert status["execution_status"] == "initialized"
        assert status["pending_approvals"] == 0
        assert status["booked_lines"] == 0
        assert isinstance(status["errors"], list)
        assert isinstance(status["updated_at"], str)

    def test_status_after_allocation(self, flow_with_allocations):
        """Status reflects budget allocations."""
        flow_with_allocations.state.execution_status = ExecutionStatus.BUDGET_ALLOCATED
        status = flow_with_allocations.get_status()

        assert status["execution_status"] == "budget_allocated"
        assert len(status["budget_allocations"]) == 4

    def test_status_after_booking(self, flow):
        """Status reflects booked lines."""
        flow.state.booked_lines = [
            BookedLine(
                deal_id="SELLER-DEAL-p1",
                quote_id="quote-p1",
                product_id="p1",
                product_name="Test",
                channel="branding",
                impressions=100000,
                cost=1500,
                booking_status="booked",
                booked_at=datetime.now(UTC),
            )
        ]
        flow.state.execution_status = ExecutionStatus.COMPLETED
        status = flow.get_status()

        assert status["execution_status"] == "completed"
        assert status["booked_lines"] == 1

    def test_status_includes_errors(self, flow):
        """Status includes accumulated errors."""
        flow.state.errors = ["Error 1", "Error 2"]
        status = flow.get_status()

        assert len(status["errors"]) == 2


# ===========================================================================
# 11. Edge cases and integration-style tests
# ===========================================================================


class TestEdgeCases:
    """Edge cases and corner scenarios."""

    def test_flow_initialization(self, mock_opendirect_client):
        """Flow can be instantiated with a client."""
        flow = DealBookingFlow(client=mock_opendirect_client)

        assert flow._client is mock_opendirect_client
        assert flow.state.execution_status == ExecutionStatus.INITIALIZED

    def test_large_budget_allocation(self, flow):
        """Very large budgets are handled without overflow."""
        flow.state.campaign_brief = {
            "objectives": ["reach"],
            "budget": 10_000_000,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {"geo": ["US"]},
        }

        result = flow.receive_campaign_brief()
        assert result["status"] == "success"

    def test_multiple_errors_accumulated(self, flow):
        """Multiple validation failures accumulate errors."""
        # First call with missing fields
        flow.state.campaign_brief = {}
        flow.receive_campaign_brief()

        # Check errors accumulated
        assert len(flow.state.errors) >= 1

    def test_no_audience_targeting_coverage(self, flow):
        """No audience targeting still produces valid coverage estimates."""
        # Only demographics, no interests or behaviors
        flow.state.campaign_brief = {
            "objectives": ["awareness"],
            "budget": 50000,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {"demographics": {"age": "18-35"}},
        }

        result = flow.plan_audience({"status": "success"})

        estimates = result["coverage_estimates"]
        # Should have coverage for all channels
        assert len(estimates) == 4

    def test_coverage_never_below_minimum(self, flow):
        """Coverage estimates never go below 10% floor."""
        flow.state.campaign_brief = {
            "objectives": ["reach"],
            "budget": 50000,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {
                "demographics": {"age": "18-24"},
                "behaviors": ["niche_buyers"],
                "interests": ["rare_interest"],
            },
        }

        result = flow.plan_audience({"status": "success"})

        estimates = result["coverage_estimates"]
        for val in estimates.values():
            assert val >= 10.0


# ===========================================================================
# Regression: CrewAI 1.10.1 read-only flow.state setter
# ===========================================================================


class TestCrewAI110FlowStateRegression:
    """Regression tests for CrewAI 1.10.1 Flow.state read-only change.

    CrewAI 1.10.1 removed the ``flow.state = ...`` setter.  Initial state
    must be passed via the constructor.  These tests verify the fix so that
    the broken pattern never silently regresses.
    """

    def test_deal_booking_flow_construction_no_state(self, mock_opendirect_client):
        """DealBookingFlow can be constructed without initial state kwargs."""
        flow = DealBookingFlow(client=mock_opendirect_client)
        # State should be initialised with defaults
        assert flow.state is not None
        assert flow.state.campaign_brief == {}

    def test_deal_booking_flow_construction_with_campaign_brief(
        self, mock_opendirect_client, valid_campaign_brief
    ):
        """DealBookingFlow accepts initial campaign_brief via constructor.

        This is the pattern that replaced the broken ``flow.state = BookingState(...)``
        assignment used in the API and CLI entry points.
        """
        # Must NOT raise ValueError: property 'state' of 'DealBookingFlow' object has no setter
        flow = DealBookingFlow(
            client=mock_opendirect_client,
            campaign_brief=valid_campaign_brief,
        )
        assert flow.state.campaign_brief == valid_campaign_brief

    def test_deal_booking_flow_state_setter_raises(self, mock_opendirect_client):
        """Assigning to flow.state raises AttributeError (CrewAI 1.10.1 guard).

        Pinning this behaviour so we notice if CrewAI ever re-adds the setter,
        which would silently allow the old broken pattern to return.
        """
        flow = DealBookingFlow(client=mock_opendirect_client)
        with pytest.raises((AttributeError, ValueError)):
            from ad_buyer.models.flow_state import BookingState

            flow.state = BookingState(campaign_brief={"name": "should_fail"})


class TestBriefDealTypePreference:
    """A brief can ask for a deal type (e.g. PG for display).

    Without one, branding/performance lines were always quoted as PD: a buyer
    had no way to buy display as programmatic guaranteed.
    """

    def _approve(self, flow, channel="branding"):
        rec = _make_recommendation("prod_a", channel, 500000, 15.0)
        rec.status = "pending_approval"
        flow.state.pending_approvals = [rec]
        flow.state.execution_status = ExecutionStatus.AWAITING_APPROVAL
        return flow.approve_recommendations(["prod_a"])

    def _deal_type(self, mock_orchestrator):
        kwargs = mock_orchestrator.orchestrate.call_args.kwargs
        return kwargs["deal_params"].deal_type, kwargs["inventory_requirements"].deal_types

    @pytest.mark.parametrize("channel", ["branding", "performance", "mobile_app", "ctv"])
    def test_no_preference_keeps_channel_defaults(self, flow, mock_orchestrator, channel):
        self._approve(flow, channel)
        expected = "PG" if channel == "ctv" else "PD"
        assert self._deal_type(mock_orchestrator)[0] == expected

    @pytest.mark.parametrize(
        "brief_update",
        [
            {"deal_types": ["PG"]},
            {"deal_types": ["pg", "PD"]},
            {"deal_types": "PG"},
            {"kpis": {"deal_types": ["PG"]}},
            {"kpis": {"deal_type": "PG"}},
        ],
    )
    def test_pg_preference_books_display_as_pg(self, flow, mock_orchestrator, brief_update):
        flow.state.campaign_brief = {**flow.state.campaign_brief, **brief_update}

        self._approve(flow, "branding")

        deal_type, deal_types = self._deal_type(mock_orchestrator)
        assert deal_type == "PG"
        assert deal_types[0] == "PG"

    def test_explicit_none_keeps_defaults(self, flow, mock_orchestrator):
        # REST model_dump() sends deal_types=None when the field is omitted.
        flow.state.campaign_brief = {**flow.state.campaign_brief, "deal_types": None}
        self._approve(flow, "branding")
        assert self._deal_type(mock_orchestrator)[0] == "PD"

    def test_preference_reaches_the_orchestrator_in_order(self, flow, mock_orchestrator):
        # The orchestrator picks per seller from this list (most preferred
        # first), against what each seller's product is sold as.
        flow.state.campaign_brief = {**flow.state.campaign_brief, "deal_types": ["pg", "PD"]}
        self._approve(flow, "branding")
        params = mock_orchestrator.orchestrate.call_args.kwargs["deal_params"]
        assert params.preferred_deal_types == ["PG", "PD"]

    def test_no_preference_sends_none(self, flow, mock_orchestrator):
        self._approve(flow, "branding")
        params = mock_orchestrator.orchestrate.call_args.kwargs["deal_params"]
        assert params.preferred_deal_types is None

    def test_null_kpis_deal_types_does_not_hide_deal_type(self, flow, mock_orchestrator):
        flow.state.campaign_brief = {
            **flow.state.campaign_brief,
            "kpis": {"deal_types": None, "deal_type": "PG"},
        }
        self._approve(flow, "branding")
        assert self._deal_type(mock_orchestrator)[0] == "PG"

    def test_unsupported_deal_type_fails_the_line_with_the_reason(self, flow, mock_orchestrator):
        from ad_buyer.orchestration.multi_seller import SellerQuoteResult

        async def _skipped(inventory_requirements, deal_params, budget, max_deals=3):
            return OrchestrationResult(
                discovered_sellers=[MagicMock(agent_id="seller-1")],
                quote_results=[
                    SellerQuoteResult(
                        seller_id="seller-1",
                        seller_url="http://seller-1",
                        quote=None,
                        deal_type="PG",
                        error="deal_type_not_supported: product 'p' is sold as PD, PA; "
                        "the brief asks for PG",
                    )
                ],
                ranked_quotes=[],
                selection=DealSelection(
                    booked_deals=[], failed_bookings=[], total_spend=0.0, remaining_budget=budget
                ),
            )

        mock_orchestrator.orchestrate.side_effect = _skipped
        flow.state.campaign_brief = {**flow.state.campaign_brief, "deal_types": ["PG"]}

        result = self._approve(flow, "branding")

        assert result["booked"] == 0
        assert "deal_type_not_supported" in str(result["failed"])
        assert "deal_type_not_supported" in flow.state.errors[-1]

    @pytest.mark.parametrize("bad", [["XX"], ["PG", "guaranteed"], [3]])
    def test_invalid_preference_fails_validation(self, flow, valid_campaign_brief, bad):
        flow.state.campaign_brief = {**valid_campaign_brief, "deal_types": bad}

        result = flow.receive_campaign_brief()

        assert result["status"] == "failed"
        assert flow.state.execution_status == ExecutionStatus.VALIDATION_FAILED
        assert "Invalid deal_types" in flow.state.errors[0]


class TestRestBriefDealTypes:
    def test_field_is_optional_and_validated(self):
        from pydantic import ValidationError

        from ad_buyer.interfaces.api.main import CampaignBrief

        base = {
            "name": "c",
            "objectives": ["awareness"],
            "budget": 1000,
            "start_date": "2027-01-10",
            "end_date": "2027-01-31",
            "target_audience": {},
        }
        assert CampaignBrief(**base).deal_types is None
        assert CampaignBrief(**base, deal_types=["PG"]).model_dump()["deal_types"] == ["PG"]
        with pytest.raises(ValidationError):
            CampaignBrief(**base, deal_types=["guaranteed"])
        # Same input the flow accepts: any case, a single string, duplicates.
        assert CampaignBrief(**base, deal_types=["pg", " pd "]).deal_types == ["PG", "PD"]
        assert CampaignBrief(**base, deal_types="pg").deal_types == ["PG"]
        assert CampaignBrief(**base, deal_types=["PG", "pg"]).deal_types == ["PG"]
        assert CampaignBrief(**base, deal_types=[]).deal_types == []
