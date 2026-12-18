# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Meta Ads social booking path in DealBookingFlow (port of main PR #87).

The social channel books against the Meta Graph API, not the OpenDirect
seller orchestrator:

- ``research_social`` is a first-class research step (skipped without a
  social budget allocation) feeding ``consolidate_recommendations``.
- ``_execute_bookings`` routes approved social/meta recommendations to
  ``_book_via_meta_api`` (campaign + ad set created PAUSED) while every
  other channel still goes through MultiSellerOrchestrator.
- Meta bookings record the META-issued campaign id as the booking's
  ``deal_id`` (externally issued — the buyer still never mints ids),
  ``order_id`` = campaign id, ``line_id`` = ad set id,
  ``seller_id`` = "meta", ``booking_status`` = "paused".
- Duplicate product_ids across channel crews are deduplicated before
  booking (highest impressions wins) to avoid double-booking.
"""

from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest

from ad_buyer.clients.meta_ads_client import MetaAdsClient
from ad_buyer.flows.deal_booking_flow import DealBookingFlow, _pick_optimization_goal
from ad_buyer.models.deals import DealResponse, PricingInfo, ProductInfo, TermsInfo
from ad_buyer.models.flow_state import ExecutionStatus, ProductRecommendation
from ad_buyer.orchestration.multi_seller import (
    DealSelection,
    MultiSellerOrchestrator,
    OrchestrationResult,
)


def _listener_triggers(flow_cls, method_name):
    """Return ``{"type": ..., "conditions": [...]}`` for a listener method.

    CrewAI < 1.15 exposes a class-level ``_listeners`` registry populated by
    ``FlowMeta``; CrewAI >= 1.15 removed it and stores the trigger condition
    on the method's ``__flow_method_definition__`` (``listen`` is either a
    plain trigger name or ``{"and"|"or": [...]}``). Normalize both layouts to
    the pre-1.15 registry shape so the assertions stay version-independent.
    """
    registry = getattr(flow_cls, "_listeners", None)
    if registry is not None:
        return registry.get(method_name)

    definition = getattr(getattr(flow_cls, method_name), "__flow_method_definition__", None)
    listen = getattr(definition, "listen", None)
    if isinstance(listen, str):
        return {"type": "OR", "conditions": [listen]}
    if isinstance(listen, dict) and len(listen) == 1:
        condition_type, conditions = next(iter(listen.items()))
        return {"type": condition_type.upper(), "conditions": conditions}
    return None


def _make_recommendation(product_id, channel, impressions=100000, cpm=10.0):
    return ProductRecommendation(
        product_id=product_id,
        product_name=f"Product {product_id}",
        publisher="Meta" if channel == "social" else "Publisher A",
        channel=channel,
        impressions=impressions,
        cpm=cpm,
        cost=round(impressions * cpm / 1000, 2),
    )


def _make_orchestrator():
    """AsyncMock orchestrator booking one seller-issued deal per call."""

    async def _fake_orchestrate(inventory_requirements, deal_params, budget, max_deals=3):
        deal = DealResponse(
            deal_id=f"SELLER-DEAL-{deal_params.product_id}",
            deal_type=deal_params.deal_type,
            status="active",
            quote_id=f"quote-{deal_params.product_id}",
            product=ProductInfo(product_id=deal_params.product_id, name=deal_params.product_id),
            pricing=PricingInfo(final_cpm=deal_params.target_cpm),
            terms=TermsInfo(impressions=deal_params.impressions),
        )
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

    orch = AsyncMock(spec=MultiSellerOrchestrator)
    orch.orchestrate.side_effect = _fake_orchestrate
    return orch


def _flow_with_approved(recs, budget=100000):
    flow = DealBookingFlow(client=MagicMock(), orchestrator=_make_orchestrator())
    flow.state.campaign_brief = {
        "name": "Test Campaign",
        "objectives": ["reach"],
        "budget": budget,
        "start_date": "2026-04-01",
        "end_date": "2026-04-30",
        "target_audience": {"geo_locations": ["US"]},
    }
    for rec in recs:
        rec.status = "approved"
    flow.state.pending_approvals = recs
    flow.state.execution_status = ExecutionStatus.EXECUTING_BOOKINGS
    return flow


# ===========================================================================
# research_social flow step
# ===========================================================================


class TestResearchSocial:
    def test_research_social_step_exists(self):
        flow = DealBookingFlow(client=MagicMock())
        assert hasattr(flow, "research_social")

    def test_no_social_budget_returns_no_budget(self):
        flow = DealBookingFlow(client=MagicMock())
        flow.state.budget_allocations = {}
        result = flow.research_social({"status": "success"})
        assert result == {"channel": "social", "status": "no_budget"}

    def test_failed_allocation_skips(self):
        flow = DealBookingFlow(client=MagicMock())
        result = flow.research_social({"status": "failed"})
        assert result["channel"] == "social"
        assert result["status"] == "skipped"

    def test_social_research_populates_recommendations(self):
        from ad_buyer.models.flow_state import ChannelAllocation

        flow = DealBookingFlow(client=MagicMock())
        flow.state.campaign_brief = {
            "objectives": ["reach"],
            "budget": 10000,
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "target_audience": {},
        }
        flow.state.budget_allocations = {
            "social": ChannelAllocation(
                channel="social", budget=5000, percentage=50, rationale="test"
            )
        }
        crew = MagicMock()
        crew.kickoff.return_value = (
            '```json\n[{"product_id": "meta:feed", "product_name": "Facebook Feed",'
            ' "publisher": "Meta", "impressions": 100000, "cpm": 8.0, "cost": 800}]\n```'
        )
        with patch(
            "ad_buyer.flows.deal_booking_flow.create_social_crew", return_value=crew
        ) as factory:
            result = flow.research_social({"status": "success"})

        factory.assert_called_once()
        assert result["status"] == "success"
        assert result["channel"] == "social"
        recs = flow.state.channel_recommendations["social"]
        assert len(recs) == 1
        assert recs[0].product_id == "meta:feed"

    def test_consolidate_listens_to_research_social(self):
        """consolidate_recommendations must fire only after research_social too."""
        triggers = _listener_triggers(DealBookingFlow, "consolidate_recommendations")
        assert triggers is not None
        assert triggers["type"] == "AND"
        assert "research_social" in triggers["conditions"]


# ===========================================================================
# _execute_bookings routing
# ===========================================================================


class TestMetaBookingRouting:
    def test_social_rec_books_via_meta_not_orchestrator(self):
        rec = _make_recommendation("meta:feed", "social")
        flow = _flow_with_approved([rec])

        with patch.object(
            flow, "_book_via_meta_api", return_value=("camp_123", "adset_456", "meta")
        ) as meta_mock:
            result = flow._execute_bookings()

        meta_mock.assert_called_once_with(rec)
        flow._orchestrator.orchestrate.assert_not_called()
        assert result["status"] == "success"
        assert result["booked"] == 1

        booked = flow.state.booked_lines[0]
        assert booked.deal_id == "camp_123"  # Meta-issued campaign id
        assert booked.order_id == "camp_123"
        assert booked.line_id == "adset_456"
        assert booked.seller_id == "meta"
        assert booked.channel == "social"
        assert booked.booking_status == "paused"

    def test_mixed_channels_route_independently(self):
        social = _make_recommendation("meta:feed", "social")
        branding = _make_recommendation("prod_b", "branding")
        flow = _flow_with_approved([social, branding])

        with patch.object(
            flow, "_book_via_meta_api", return_value=("camp_1", "adset_1", "meta")
        ) as meta_mock:
            result = flow._execute_bookings()

        meta_mock.assert_called_once_with(social)
        flow._orchestrator.orchestrate.assert_called_once()
        assert result["booked"] == 2
        statuses = {b.product_id: b.booking_status for b in flow.state.booked_lines}
        assert statuses["meta:feed"] == "paused"
        assert statuses["prod_b"] == "active"

    def test_meta_failure_is_isolated(self):
        """A Meta booking failure must not sink the seller-side bookings."""
        social = _make_recommendation("meta:feed", "social")
        branding = _make_recommendation("prod_b", "branding")
        flow = _flow_with_approved([social, branding])

        with patch.object(flow, "_book_via_meta_api", side_effect=RuntimeError("Meta down")):
            result = flow._execute_bookings()

        assert result["status"] == "success"  # branding still booked
        assert result["booked"] == 1
        assert any("meta:feed" in f.get("product_id", "") for f in result["failed"])
        assert any("Meta down" in e for e in flow.state.errors)

    def test_all_meta_failures_fail_the_run(self):
        social = _make_recommendation("meta:feed", "social")
        flow = _flow_with_approved([social])

        with patch.object(flow, "_book_via_meta_api", side_effect=RuntimeError("Meta down")):
            result = flow._execute_bookings()

        assert result["status"] == "failed"
        assert result["booked"] == 0
        assert flow.state.execution_status == ExecutionStatus.FAILED

    def test_duplicate_product_ids_deduplicated(self):
        """Same product from two crews: highest impressions wins, booked once."""
        low = _make_recommendation("prod_dup", "branding", impressions=50000)
        high = _make_recommendation("prod_dup", "performance", impressions=200000)
        flow = _flow_with_approved([low, high])

        result = flow._execute_bookings()

        assert result["booked"] == 1
        flow._orchestrator.orchestrate.assert_called_once()
        assert flow.state.booked_lines[0].impressions == 200000

    def test_spend_ceiling_guards_meta_path_too(self):
        rec = _make_recommendation("meta:feed", "social", impressions=1000000, cpm=20.0)
        flow = _flow_with_approved([rec], budget=100)  # cost 20000 >> 100

        with patch.object(flow, "_book_via_meta_api") as meta_mock:
            result = flow._execute_bookings()

        assert result["status"] == "rejected"
        meta_mock.assert_not_called()


# ===========================================================================
# _book_via_meta_api configuration guard
# ===========================================================================


class TestBookViaMetaApi:
    def test_unconfigured_meta_raises(self):
        rec = _make_recommendation("meta:feed", "social")
        flow = _flow_with_approved([rec])

        with patch("ad_buyer.config.settings.settings") as mock_settings:
            mock_settings.meta_access_token = ""
            mock_settings.meta_ad_account_id = ""
            with pytest.raises(ValueError, match="Meta not configured"):
                flow._book_via_meta_api(rec)

    def test_booking_creates_paused_campaign_and_adset(self):
        rec = _make_recommendation("meta:feed", "social")
        flow = _flow_with_approved([rec])

        client = MagicMock()
        client.create_campaign.return_value = {"id": "camp_9"}
        client.create_adset.return_value = {"id": "adset_9"}

        with (
            patch("ad_buyer.config.settings.settings") as mock_settings,
            patch(
                "ad_buyer.clients.meta_ads_client.MetaAdsClient", return_value=client
            ) as client_cls,
        ):
            mock_settings.meta_access_token = "tok"
            mock_settings.meta_ad_account_id = "act_1"
            mock_settings.meta_page_id = "page_1"
            mock_settings.meta_api_version = "v21.0"
            mock_settings.meta_use_mcp = False

            campaign_id, ad_set_id, kind = flow._book_via_meta_api(rec)

        assert (campaign_id, ad_set_id, kind) == ("camp_9", "adset_9", "meta")
        client_cls.assert_called_once()
        client.create_campaign.assert_called_once()
        client.create_adset.assert_called_once()

    @staticmethod
    def _daily_budget_cents(rec, *, use_mcp=False, **brief):
        """The daily budget a booking sends to Meta, with the real client signatures."""
        flow = _flow_with_approved([rec])
        flow.state.campaign_brief.update(brief)
        client = create_autospec(MetaAdsClient, instance=True)
        client.create_campaign.return_value = {"id": "camp_9"}
        client.create_adset.return_value = {"id": "adset_9"}
        mcp = AsyncMock(return_value=("c", "a", "meta"))
        with (
            patch("ad_buyer.config.settings.settings") as mock_settings,
            patch("ad_buyer.clients.meta_ads_client.MetaAdsClient", return_value=client),
            patch.object(flow, "_book_via_meta_mcp", new=mcp),
        ):
            mock_settings.meta_use_mcp = use_mcp
            flow._book_via_meta_api(rec)
        if use_mcp:
            return mcp.call_args.args[2]
        return client.create_adset.call_args.kwargs["daily_budget_cents"]

    @pytest.mark.parametrize("use_mcp", [False, True])
    def test_daily_budget_spreads_the_cost_over_the_flight(self, use_mcp):
        """$12,000 over 30 days is $400 a day, whatever the CPM is (issue #185)."""
        rec = _make_recommendation("meta:feed", "social", impressions=1_000_000, cpm=12.0)

        assert self._daily_budget_cents(rec, use_mcp=use_mcp) == 40_000

    @pytest.mark.parametrize(
        ("dates", "days"),
        [
            ({"start_date": "2026-04-01", "end_date": "2026-04-10"}, 10),
            ({"start_date": "2026-04-01", "end_date": "2026-04-01"}, 1),
            ({"start_date": "2026-04-01", "end_date": "2026-06-29"}, 90),
            ({"start_date": "", "end_date": None}, 30),
            ({"start_date": "2026-04-10", "end_date": "2026-04-01"}, 30),
        ],
    )
    def test_daily_budget_uses_the_briefs_flight(self, dates, days):
        rec = _make_recommendation("meta:feed", "social", impressions=1_000_000, cpm=9.0)

        assert self._daily_budget_cents(rec, **dates) == 900_000 // days

    def test_daily_budget_is_at_least_one_dollar(self):
        rec = _make_recommendation("meta:feed", "social", impressions=100, cpm=10.0)

        assert self._daily_budget_cents(rec) == 100

    def test_client_sends_the_daily_budget_to_meta(self):
        api = MagicMock()
        client = MetaAdsClient("tok", "act_1", "page_1")
        with (
            patch.object(client, "_api", return_value=api),
            patch.object(client, "_wrap", side_effect=lambda fn, **kw: fn(**kw)),
        ):
            client.create_adset("camp_9", "Ad Set", "REACH", "IMPRESSIONS", 40_000, ["US"])

        assert api.create_ad_set.call_args.kwargs["daily_budget"] == 40_000
        assert api.create_ad_set.call_args.kwargs["status"] == "PAUSED"

    def test_meta_use_mcp_routes_to_mcp_booking(self):
        """settings.meta_use_mcp=True must bypass the legacy client entirely."""
        rec = _make_recommendation("meta:feed", "social")
        flow = _flow_with_approved([rec])

        with (
            patch("ad_buyer.config.settings.settings") as mock_settings,
            patch.object(
                flow,
                "_book_via_meta_mcp",
                new=AsyncMock(return_value=("mcp_camp_1", "mcp_adset_1", "meta")),
            ) as mcp_mock,
            patch("ad_buyer.clients.meta_ads_client.MetaAdsClient") as legacy_cls,
        ):
            mock_settings.meta_access_token = "tok"
            mock_settings.meta_ad_account_id = "act_1"
            mock_settings.meta_page_id = "page_1"
            mock_settings.meta_use_mcp = True

            result = flow._book_via_meta_api(rec)

        assert result == ("mcp_camp_1", "mcp_adset_1", "meta")
        mcp_mock.assert_called_once()
        legacy_cls.assert_not_called()


class TestBookViaMetaMcp:
    """The MCP counterpart of _book_via_meta_api's Graph API calls."""

    @staticmethod
    def _patch_mcp_client(create_campaign_result, create_adset_result):
        mock_client = AsyncMock()
        mock_client.create_campaign.return_value = create_campaign_result
        mock_client.create_adset.return_value = create_adset_result

        mock_client_cls = MagicMock()
        mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
        return mock_client, mock_client_cls

    @pytest.mark.asyncio
    async def test_creates_paused_campaign_and_adset_without_bid_amount(self):
        rec = _make_recommendation("meta:feed", "social")
        flow = _flow_with_approved([rec])

        mock_client, mock_client_cls = self._patch_mcp_client(
            create_campaign_result={"campaign_id": "mcp_camp_1", "status": "PAUSED"},
            create_adset_result={"ad_set_id": "mcp_adset_1", "status": "PAUSED"},
        )

        with (
            patch("ad_buyer.config.settings.settings") as mock_settings,
            patch("ad_buyer.clients.meta_ads_mcp_client.MetaAdsMCPClient", mock_client_cls),
        ):
            mock_settings.meta_access_token = "tok"
            mock_settings.meta_ad_account_id = "act_1"
            mock_settings.meta_page_id = "page_1"

            campaign_id, ad_set_id, kind = await flow._book_via_meta_mcp(
                campaign_name="Test Campaign",
                objective="OUTCOME_AWARENESS",
                daily_budget_cents=500,
                adset_name="Facebook Feed",
                optimization_goal="REACH",
                targeting_countries=["US"],
            )

        assert (campaign_id, ad_set_id, kind) == ("mcp_camp_1", "mcp_adset_1", "meta")
        mock_client.create_campaign.assert_called_once_with(
            name="Test Campaign",
            objective="OUTCOME_AWARENESS",
            daily_budget_cents=500,
        )
        # Regression guard: create_campaign() always creates CBO campaigns,
        # which reject bid_amount on the ad set (confirmed live against the
        # real Meta MCP server) — must never be forwarded here.
        _, adset_kwargs = mock_client.create_adset.call_args
        assert "bid_amount_cents" not in adset_kwargs

    @pytest.mark.asyncio
    async def test_missing_campaign_id_raises(self):
        rec = _make_recommendation("meta:feed", "social")
        flow = _flow_with_approved([rec])

        mock_client, mock_client_cls = self._patch_mcp_client(
            create_campaign_result={"error_message": "VALIDATION failure"},
            create_adset_result={"ad_set_id": "unused"},
        )

        with (
            patch("ad_buyer.config.settings.settings") as mock_settings,
            patch("ad_buyer.clients.meta_ads_mcp_client.MetaAdsMCPClient", mock_client_cls),
        ):
            mock_settings.meta_access_token = "tok"
            mock_settings.meta_ad_account_id = "act_1"
            mock_settings.meta_page_id = "page_1"

            with pytest.raises(ValueError, match="Campaign creation failed"):
                await flow._book_via_meta_mcp(
                    campaign_name="Test Campaign",
                    objective="OUTCOME_AWARENESS",
                    daily_budget_cents=500,
                    adset_name="Facebook Feed",
                    optimization_goal="REACH",
                    targeting_countries=["US"],
                )
        mock_client.create_adset.assert_not_called()

    async def _book(self, mock_client_cls, optimization_goal="LINK_CLICKS"):
        flow = _flow_with_approved([_make_recommendation("meta:feed", "social")])
        with (
            patch("ad_buyer.config.settings.settings") as mock_settings,
            patch("ad_buyer.clients.meta_ads_mcp_client.MetaAdsMCPClient", mock_client_cls),
        ):
            mock_settings.meta_access_token = "tok"
            mock_settings.meta_ad_account_id = "act_1"
            mock_settings.meta_page_id = "page_1"
            return await flow._book_via_meta_mcp(
                campaign_name="Test Campaign",
                objective="OUTCOME_AWARENESS",
                daily_budget_cents=500,
                adset_name="Facebook Feed",
                optimization_goal=optimization_goal,
                targeting_countries=["US"],
            )

    @pytest.mark.asyncio
    async def test_disallowed_goal_replaced_with_metas_recommended_goal(self):
        mock_client, mock_client_cls = self._patch_mcp_client(
            create_campaign_result={
                "campaign_id": "c1",
                "valid_optimization_goals": '["REACH","IMPRESSIONS"]',
                "recommended_optimization_goal": "REACH",
            },
            create_adset_result={"ad_set_id": "s1"},
        )

        await self._book(mock_client_cls, optimization_goal="LINK_CLICKS")

        assert mock_client.create_adset.call_args.kwargs["optimization_goal"] == "REACH"

    @pytest.mark.asyncio
    async def test_allowed_goal_kept(self):
        mock_client, mock_client_cls = self._patch_mcp_client(
            create_campaign_result={
                "campaign_id": "c1",
                "valid_optimization_goals": ["LINK_CLICKS", "REACH"],
                "recommended_optimization_goal": "REACH",
            },
            create_adset_result={"ad_set_id": "s1"},
        )

        await self._book(mock_client_cls, optimization_goal="LINK_CLICKS")

        assert mock_client.create_adset.call_args.kwargs["optimization_goal"] == "LINK_CLICKS"

    @pytest.mark.asyncio
    async def test_adset_failure_deletes_orphaned_campaign(self):
        mock_client, mock_client_cls = self._patch_mcp_client(
            create_campaign_result={"campaign_id": "c1"},
            create_adset_result=None,
        )
        mock_client.create_adset.side_effect = RuntimeError("ad set rejected")

        with pytest.raises(RuntimeError, match="ad set rejected"):
            await self._book(mock_client_cls)

        mock_client.delete.assert_awaited_once_with("c1")

    @pytest.mark.asyncio
    async def test_adset_without_id_deletes_orphaned_campaign(self):
        mock_client, mock_client_cls = self._patch_mcp_client(
            create_campaign_result={"campaign_id": "c1"},
            create_adset_result={"status": "PAUSED"},
        )

        with pytest.raises(ValueError, match="Ad set creation failed"):
            await self._book(mock_client_cls)

        mock_client.delete.assert_awaited_once_with("c1")

    @pytest.mark.asyncio
    async def test_failed_cleanup_still_raises_original_error(self):
        mock_client, mock_client_cls = self._patch_mcp_client(
            create_campaign_result={"campaign_id": "c1"},
            create_adset_result=None,
        )
        mock_client.create_adset.side_effect = RuntimeError("ad set rejected")
        mock_client.delete.side_effect = RuntimeError("delete failed")

        with pytest.raises(RuntimeError, match="ad set rejected"):
            await self._book(mock_client_cls)

    @pytest.mark.asyncio
    async def test_warns_when_meta_stores_a_different_goal(self, caplog):
        _, mock_client_cls = self._patch_mcp_client(
            create_campaign_result={"campaign_id": "c1"},
            create_adset_result={
                "ad_set_id": "s1",
                "created_ad_set": {"optimization_goal": "REACH"},
            },
        )

        with caplog.at_level("WARNING", logger="ad_buyer.flows.deal_booking_flow"):
            await self._book(mock_client_cls, optimization_goal="LINK_CLICKS")

        assert "stored optimization_goal REACH" in caplog.text


class TestPickOptimizationGoal:
    def test_no_valid_list_keeps_requested(self):
        assert _pick_optimization_goal("LINK_CLICKS", {}) == "LINK_CLICKS"

    def test_swap_is_logged(self, caplog):
        campaign = {
            "campaign_id": "c1",
            "valid_optimization_goals": '["REACH"]',
            "recommended_optimization_goal": "REACH",
        }
        with caplog.at_level("WARNING", logger="ad_buyer.flows.deal_booking_flow"):
            assert _pick_optimization_goal("LINK_CLICKS", campaign) == "REACH"

        assert "optimization_goal LINK_CLICKS is not valid for campaign c1" in caplog.text
        assert "using Meta's recommended REACH" in caplog.text

    def test_no_swap_logs_nothing(self, caplog):
        campaign = {"valid_optimization_goals": '["LINK_CLICKS"]'}
        with caplog.at_level("WARNING", logger="ad_buyer.flows.deal_booking_flow"):
            assert _pick_optimization_goal("LINK_CLICKS", campaign) == "LINK_CLICKS"

        assert "is not valid for campaign" not in caplog.text

    def test_valid_goals_as_json_string_like_live_meta(self):
        campaign = {
            "valid_optimization_goals": '["AD_RECALL_LIFT","IMPRESSIONS","REACH"]',
            "recommended_optimization_goal": "REACH",
        }
        assert _pick_optimization_goal("LINK_CLICKS", campaign) == "REACH"
        assert _pick_optimization_goal("IMPRESSIONS", campaign) == "IMPRESSIONS"

    def test_unparseable_valid_goals_keeps_requested(self):
        campaign = {
            "valid_optimization_goals": "REACH",
            "recommended_optimization_goal": "REACH",
        }
        assert _pick_optimization_goal("LINK_CLICKS", campaign) == "LINK_CLICKS"

    def test_disallowed_without_recommendation_keeps_requested(self):
        campaign = {"valid_optimization_goals": ["REACH"]}
        assert _pick_optimization_goal("LINK_CLICKS", campaign) == "LINK_CLICKS"


def _meta_mcp_transport(responder):
    """Real MetaAdsMCPClient over a mocked HTTP layer that speaks the live
    server's SSE framing; ``responder(tool_name[, arguments])`` returns
    (payload, is_error)."""
    import inspect
    import json

    import httpx

    import ad_buyer.clients.meta_ads_mcp_client as mcp_module

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            result = {"tools": []}
        else:
            params = body["params"]
            args = (params["name"], params.get("arguments", {}))
            payload, is_error = responder(*args[: len(inspect.signature(responder).parameters)])
            text = payload if isinstance(payload, str) else json.dumps(payload)
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
        sse = "data: " + json.dumps({"jsonrpc": "2.0", "id": 1, "result": result})
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    real_client = httpx.AsyncClient
    return patch.object(
        mcp_module.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )


class TestMetaMcpBookingOverTransport:
    """_execute_bookings through the real MCP client, not a mocked client."""

    @staticmethod
    def _settings():
        from ad_buyer.config.settings import settings

        return patch.multiple(
            settings,
            meta_use_mcp=True,
            meta_access_token="tok",
            meta_ad_account_id="act_1",
            meta_page_id="page_1",
        )

    def test_books_paused_campaign_and_adset(self):
        def responder(tool):
            if tool == "ads_create_campaign":
                return {"campaign_id": "C1"}, False
            return {"ad_set_id": "S1"}, False

        flow = _flow_with_approved([_make_recommendation("soc-1", "social")])
        with self._settings(), _meta_mcp_transport(responder):
            result = flow._execute_bookings()

        assert result["booked"] == 1
        line = flow.state.booked_lines[0]
        assert (line.deal_id, line.line_id, line.booking_status) == ("C1", "S1", "paused")

    def test_campaign_and_adset_are_paused_explicitly(self):
        calls = []

        def responder(tool, arguments):
            calls.append((tool, arguments.get("entity_type"), arguments.get("fields")))
            if tool == "ads_create_campaign":
                return {"campaign_id": "C1", "status": "ACTIVE"}, False
            if tool == "ads_create_ad_set":
                return {"ad_set_id": "S1"}, False
            return {"success": True}, False

        flow = _flow_with_approved([_make_recommendation("soc-1", "social")])
        with self._settings(), _meta_mcp_transport(responder):
            result = flow._execute_bookings()

        assert result["booked"] == 1
        paused = '{"status": "PAUSED"}'
        assert calls == [
            ("ads_create_campaign", None, None),
            ("ads_update_entity", "campaign", paused),
            ("ads_create_ad_set", None, None),
            ("ads_update_entity", "ad_set", paused),
        ]

    def test_adset_that_cannot_be_paused_fails_the_booking_and_is_removed(self):
        calls = []

        def responder(tool, arguments):
            calls.append((tool, arguments.get("entity_type"), arguments.get("fields")))
            if tool == "ads_create_campaign":
                return {"campaign_id": "C1", "status": "PAUSED"}, False
            if tool == "ads_create_ad_set":
                return {"ad_set_id": "S1", "status": "ACTIVE"}, False
            if arguments.get("fields") == '{"status": "PAUSED"}':
                return "Permission denied", True
            return {"success": True}, False

        flow = _flow_with_approved([_make_recommendation("soc-1", "social")])
        with self._settings(), _meta_mcp_transport(responder):
            flow._execute_bookings()

        assert flow.state.booked_lines == []
        assert any("created ad_set S1 but could not pause" in e for e in flow.state.errors)
        deleted = '{"status": "DELETED"}'
        assert ("ads_update_entity", "ad_set", deleted) in calls
        assert ("ads_update_entity", "campaign", deleted) in calls

    def test_refused_pause_and_delete_are_not_reported_as_deleted(self, caplog):
        def responder(tool, arguments):
            if tool == "ads_create_campaign":
                return {"campaign_id": "C1", "status": "ACTIVE"}, False
            if tool == "ads_update_entity":
                return {"success": False, "error": "denied"}, False
            return {"ad_set_id": "S1"}, False

        flow = _flow_with_approved([_make_recommendation("soc-1", "social")])
        with self._settings(), _meta_mcp_transport(responder):
            flow._execute_bookings()

        assert flow.state.booked_lines == []
        [error] = [e for e in flow.state.errors if "C1" in e]
        assert "could not pause it" in error
        assert error.endswith("; could not delete it")
        assert "Could not delete unpaused Meta campaign C1" in caplog.text

    def test_refused_cleanup_delete_is_logged(self, caplog):
        def responder(tool, arguments):
            if tool == "ads_create_campaign":
                return {"campaign_id": "C1", "status": "PAUSED"}, False
            if tool == "ads_create_ad_set":
                return "Invalid targeting", True
            return {"success": False, "error": "denied"}, False

        flow = _flow_with_approved([_make_recommendation("soc-1", "social")])
        with self._settings(), _meta_mcp_transport(responder):
            flow._execute_bookings()

        assert flow.state.booked_lines == []
        assert "Could not delete orphaned Meta campaign C1" in caplog.text

    def test_meta_tool_error_surfaces_meta_message_in_booking_failure(self):
        flow = _flow_with_approved([_make_recommendation("soc-1", "social")])
        with (
            self._settings(),
            _meta_mcp_transport(lambda tool: ("Objective is invalid for this account", True)),
        ):
            flow._execute_bookings()

        assert flow.state.booked_lines == []
        assert any(
            "ads_create_campaign: Objective is invalid for this account" in e
            for e in flow.state.errors
        )
