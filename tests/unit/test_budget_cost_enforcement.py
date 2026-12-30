"""The booking budget is enforced on CPM x impressions, not just minimum spend.

select_and_book used to check only ``minimum_spend`` (almost always 0) and
recorded that as the spend, so any booking fitted any budget: chat booked
500,000 impressions at $6.80 CPM ($3,400) against a $50 budget and
reported "Total spend: $0.00".
"""

from unittest.mock import AsyncMock

import pytest

from ad_buyer.booking.quote_normalizer import NormalizedQuote, QuoteNormalizer
from ad_buyer.clients.deals_client import DealBookingOutcomeUnknown, DealBookingPendingApproval
from ad_buyer.models.deals import (
    DealBookingRequest,
    DealResponse,
    PricingInfo,
    ProductInfo,
    QuoteResponse,
    TermsInfo,
)
from ad_buyer.orchestration.multi_seller import MultiSellerOrchestrator, _deal_cost


def _quote(quote_id: str, cpm: float | None, impressions: int | None, minimum_spend=0.0):
    return NormalizedQuote(
        seller_id=f"seller-{quote_id}",
        quote_id=quote_id,
        raw_cpm=cpm,
        effective_cpm=cpm,
        deal_type="PD",
        fee_estimate=0.0,
        minimum_spend=minimum_spend,
        score=90.0,
        impressions=impressions,
    )


def _deal(quote_id: str, cpm: float, impressions: int | None) -> DealResponse:
    return DealResponse(
        deal_id=f"DEAL-{quote_id}",
        deal_type="PD",
        status="booked",
        quote_id=quote_id,
        product=ProductInfo(product_id="prod-1", name="Display"),
        pricing=PricingInfo(base_cpm=cpm, final_cpm=cpm),
        terms=TermsInfo(impressions=impressions),
    )


@pytest.fixture
def clients():
    return {}


@pytest.fixture
def orchestrator(clients):
    def factory(seller_url: str, **kwargs):
        if seller_url not in clients:
            mock = AsyncMock()
            mock.book_deal = AsyncMock()
            clients[seller_url] = mock
        return clients[seller_url]

    bus = AsyncMock()
    return MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=factory,
        event_bus=bus,
        quote_normalizer=QuoteNormalizer(),
    )


def _url(quote_id: str) -> str:
    return f"http://{quote_id}.example.com"


async def _book(orchestrator, clients, quotes, budget, count=5, booked=None):
    for q in quotes:
        deal = (booked or {}).get(q.quote_id) or _deal(q.quote_id, q.raw_cpm or 0.0, q.impressions)
        orchestrator._deals_client_factory(_url(q.quote_id)).book_deal.return_value = deal
    return await orchestrator.select_and_book(
        ranked_quotes=quotes,
        budget=budget,
        count=count,
        quote_seller_map={q.quote_id: _url(q.quote_id) for q in quotes},
    )


class TestDealCost:
    def test_cost(self):
        assert _deal_cost(6.8, 500_000) == 3400.0

    @pytest.mark.parametrize(("cpm", "impressions"), [(None, 1000), (6.8, None), (6.8, 0)])
    def test_unknown(self, cpm, impressions):
        assert _deal_cost(cpm, impressions) is None


class TestNormalizerCarriesImpressions:
    def test_impressions_from_quote_terms(self):
        quote = QuoteResponse(
            quote_id="q1",
            status="available",
            product=ProductInfo(product_id="prod-1", name="Display"),
            pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8),
            terms=TermsInfo(impressions=500_000),
        )
        assert QuoteNormalizer().normalize_quote(quote, "PD").impressions == 500_000


class TestSelectAndBookBudget:
    @pytest.mark.asyncio
    async def test_over_budget_quote_is_not_booked(self, orchestrator, clients):
        selection = await _book(orchestrator, clients, [_quote("q1", 6.8, 500_000)], budget=50.0)

        assert selection.booked_deals == []
        clients[_url("q1")].book_deal.assert_not_called()
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"
        assert "3,400.00" in selection.failed_bookings[0]["error"]
        assert "at 6.80 CPM" in selection.failed_bookings[0]["error"]
        assert selection.total_spend == 0.0
        assert selection.remaining_budget == 50.0

    @pytest.mark.asyncio
    async def test_within_budget_books_and_tracks_real_spend(self, orchestrator, clients):
        selection = await _book(orchestrator, clients, [_quote("q1", 6.8, 500_000)], budget=5_000.0)

        assert [d.deal_id for d in selection.booked_deals] == ["DEAL-q1"]
        assert selection.total_spend == 3400.0
        assert selection.remaining_budget == 1600.0

    @pytest.mark.asyncio
    async def test_exact_budget_is_allowed(self, orchestrator, clients):
        selection = await _book(orchestrator, clients, [_quote("q1", 6.8, 500_000)], budget=3400.0)
        assert len(selection.booked_deals) == 1

    @pytest.mark.asyncio
    async def test_budget_is_shared_across_deals(self, orchestrator, clients):
        quotes = [_quote("q1", 10.0, 300_000), _quote("q2", 10.0, 300_000)]  # $3,000 each
        selection = await _book(orchestrator, clients, quotes, budget=5_000.0)

        assert [d.deal_id for d in selection.booked_deals] == ["DEAL-q1"]
        assert selection.failed_bookings[0]["quote_id"] == "q2"
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"
        assert selection.total_spend == 3000.0

    @pytest.mark.asyncio
    async def test_spend_uses_confirmed_terms(self, orchestrator, clients):
        # The seller confirms a lower CPM than quoted: spend follows the deal.
        selection = await _book(
            orchestrator,
            clients,
            [_quote("q1", 10.0, 100_000)],
            budget=5_000.0,
            booked={"q1": _deal("q1", 8.0, 100_000)},
        )
        assert selection.total_spend == 800.0

    @pytest.mark.asyncio
    async def test_unknown_volume_keeps_minimum_spend_behaviour(self, orchestrator, clients):
        # No impressions on the quote: cost can't be computed, so only the
        # minimum spend is checked, as before.
        selection = await _book(
            orchestrator, clients, [_quote("q1", 6.8, None, minimum_spend=20.0)], budget=50.0
        )
        assert len(selection.booked_deals) == 1
        assert selection.total_spend == 20.0


class TestUncheckedSpendIsLogged:
    """What the budget can't cap is logged, not booked silently."""

    @pytest.mark.asyncio
    async def test_unpriced_quote_with_volume_is_logged(self, orchestrator, clients, caplog):
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        selection = await _book(orchestrator, clients, [_quote("q1", None, 500_000)], budget=50.0)
        assert len(selection.booked_deals) == 1  # unchanged: only minimum spend is checked
        assert "Quote q1 has no CPM; budget checks only its minimum spend" in caplog.text

    @pytest.mark.asyncio
    async def test_open_volume_quote_is_logged(self, orchestrator, clients, caplog):
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        await _book(orchestrator, clients, [_quote("q1", 6.8, None)], budget=50.0)
        assert "Quote q1 has no impression volume" in caplog.text

    @pytest.mark.asyncio
    async def test_confirmed_cost_above_the_check_is_logged(self, orchestrator, clients, caplog):
        # Checked at $1,000 (10 CPM x 100k); the seller confirms 12 CPM ($1,200).
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        selection = await _book(
            orchestrator,
            clients,
            [_quote("q1", 10.0, 100_000)],
            budget=1_100.0,
            booked={"q1": _deal("q1", 12.0, 100_000)},
        )
        assert selection.total_spend == 1_200.0
        assert selection.remaining_budget == -100.0
        assert "confirmed cost 1200.00, above the 1000.00 checked" in caplog.text
        assert "remaining budget is now -100.00" in caplog.text

    @pytest.mark.asyncio
    async def test_confirmed_cost_within_the_check_is_quiet(self, orchestrator, clients, caplog):
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        await _book(orchestrator, clients, [_quote("q1", 10.0, 100_000)], budget=5_000.0)
        assert "confirmed cost" not in caplog.text


class TestMinimumSpendAboveCpmCost:
    """The commitment is the larger of the CPM cost and the minimum spend."""

    @pytest.mark.asyncio
    async def test_minimum_spend_over_budget_is_refused(self, orchestrator, clients):
        # CPM cost $100 fits a $500 budget, but the $1,000 minimum spend doesn't.
        selection = await _book(
            orchestrator, clients, [_quote("q1", 10.0, 10_000, minimum_spend=1_000.0)], budget=500.0
        )
        assert selection.booked_deals == []
        clients[_url("q1")].book_deal.assert_not_called()
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"
        assert "1,000.00" in selection.failed_bookings[0]["error"]

    @pytest.mark.asyncio
    async def test_minimum_spend_is_the_spend_when_larger(self, orchestrator, clients):
        selection = await _book(
            orchestrator,
            clients,
            [_quote("q1", 10.0, 10_000, minimum_spend=1_000.0)],
            budget=5_000.0,
        )
        assert len(selection.booked_deals) == 1
        assert selection.total_spend == 1_000.0
        assert selection.remaining_budget == 4_000.0


# ---------------------------------------------------------------------------
# The flow's lines must be bookable: cost and volume agree
# ---------------------------------------------------------------------------


def _bounds(max_cost: float | None = 10_000.0, max_cpm: float | None = None):
    from ad_buyer.booking.recommendation_guard import RecommendationBounds

    return RecommendationBounds(max_cpm=max_cpm, max_cost=max_cost)


def _guard(item: dict, bounds):
    from ad_buyer.booking.recommendation_guard import validate_and_clamp_recommendation

    return validate_and_clamp_recommendation({"product_id": "p1", **item}, "branding", bounds)


class TestRecommendationCostAndVolumeAgree:
    def test_clamped_cost_scales_impressions(self):
        rec = _guard({"cpm": 13.5, "impressions": 5_000_000, "cost": 67_500.0}, _bounds())
        assert rec.cost == 10_000.0
        assert rec.impressions == 740_740  # floor(10,000 / 13.5 * 1000)
        assert _deal_cost(rec.cpm, rec.impressions) <= rec.cost

    def test_missing_cost_is_computed(self):
        rec = _guard({"cpm": 13.5, "impressions": 500_000}, _bounds())
        assert rec.cost == 6_750.0
        assert rec.impressions == 500_000

    def test_missing_cost_is_bounded_by_channel_budget(self):
        rec = _guard({"cpm": 13.5, "impressions": 500_000}, _bounds(max_cost=5_000.0))
        assert rec.cost == 5_000.0
        assert rec.impressions == 370_370
        assert _deal_cost(rec.cpm, rec.impressions) <= rec.cost

    def test_clamped_cpm_keeps_a_consistent_line(self):
        # CPM 200 clamped to 20: 100k impressions now cost $2,000, within cost.
        rec = _guard({"cpm": 200.0, "impressions": 100_000, "cost": 5_000.0}, _bounds(max_cpm=20.0))
        assert (rec.cpm, rec.impressions, rec.cost) == (20.0, 100_000, 5_000.0)

    def test_low_llm_cost_scales_impressions(self):
        rec = _guard({"cpm": 10.0, "impressions": 100_000, "cost": 500.0}, _bounds())
        assert rec.impressions == 50_000
        assert rec.cost == 500.0

    def test_consistent_line_is_unchanged(self):
        rec = _guard({"cpm": 12.0, "impressions": 100_000, "cost": 1_200.0}, _bounds())
        assert (rec.cpm, rec.impressions, rec.cost) == (12.0, 100_000, 1_200.0)

    @pytest.mark.parametrize("max_cost", [0.01, 0.0])
    def test_line_that_cant_buy_one_impression_is_rejected(self, max_cost):
        # $0.01 at $13.50 CPM is 0.74 impressions. 0 impressions would book
        # as an open-volume deal that the budget doesn't cap.
        rec = _guard({"cpm": 13.5, "impressions": 500_000, "cost": 6_750.0}, _bounds(max_cost))
        assert rec is None

    def test_line_that_buys_one_impression_is_kept(self):
        rec = _guard({"cpm": 13.5, "impressions": 500_000, "cost": 6_750.0}, _bounds(0.02))
        assert rec.impressions == 1
        assert _deal_cost(rec.cpm, rec.impressions) <= rec.cost

    @pytest.mark.parametrize(
        "item",
        [
            {"cpm": 0, "impressions": 100_000, "cost": 0},
            {"cpm": 10.0, "impressions": 0, "cost": 0},
        ],
    )
    def test_uncostable_line_is_left_alone(self, item):
        rec = _guard(item, _bounds())
        assert (rec.cpm, rec.impressions, rec.cost) == (
            float(item["cpm"]),
            item["impressions"],
            float(item["cost"]),
        )


class TestFlowBooksAClampedLine:
    """Kishore's case: a guard-clamped line used to reach select_and_book
    with 5,000,000 impressions and a $10,000 budget, and was refused."""

    @pytest.mark.parametrize(
        "llm_line",
        [
            # cost clamped to the channel budget
            {"cpm": 13.5, "impressions": 5_000_000, "cost": 67_500.0},
            # cost missing
            {"cpm": 13.5, "impressions": 5_000_000},
        ],
    )
    def test_clamped_line_books(self, llm_line):
        import json
        from unittest.mock import MagicMock

        from ad_buyer.flows.deal_booking_flow import DealBookingFlow
        from ad_buyer.models.flow_state import ChannelAllocation, ExecutionStatus
        from ad_buyer.orchestration.multi_seller import OrchestrationResult

        seller = AsyncMock()
        seen: list[dict] = []

        async def _book_deal(request):
            return _deal(request.quote_id, 13.5, seen[-1]["impressions"])

        seller.book_deal = AsyncMock(side_effect=_book_deal)
        real = MultiSellerOrchestrator(
            registry_client=AsyncMock(),
            deals_client_factory=lambda url, **kw: seller,
            event_bus=AsyncMock(),
            quote_normalizer=QuoteNormalizer(),
        )

        class _Orchestrator:
            """Quotes at the line's CPM and volume, then runs the real select_and_book."""

            async def orchestrate(self, inventory_requirements, deal_params, budget, max_deals=3):
                seen.append({"impressions": deal_params.impressions, "budget": budget})
                quote = _quote("q1", 13.5, deal_params.impressions)
                selection = await real.select_and_book(
                    ranked_quotes=[quote],
                    budget=budget,
                    count=max_deals,
                    quote_seller_map={"q1": "http://seller"},
                )
                return OrchestrationResult(
                    discovered_sellers=[],
                    quote_results=[],
                    ranked_quotes=[quote],
                    selection=selection,
                )

        flow = DealBookingFlow(
            client=MagicMock(),
            orchestrator=_Orchestrator(),
            campaign_brief={
                "objectives": ["awareness"],
                "budget": 50_000.0,
                "start_date": "2027-04-01",
                "end_date": "2027-04-30",
                "target_audience": {"geo": ["US"]},
            },
        )
        flow.state.budget_allocations = {
            "branding": ChannelAllocation(
                channel="branding", budget=10_000.0, percentage=20.0, rationale="x"
            )
        }
        payload = json.dumps([{"product_id": "p1", "product_name": "N", **llm_line}])
        flow.state.pending_approvals = flow._parse_recommendations(payload, "branding")
        flow.state.execution_status = ExecutionStatus.AWAITING_APPROVAL

        result = flow.approve_all()

        assert seen == [{"impressions": 740_740, "budget": 10_000.0}]
        assert result["booked"] == 1, result
        assert flow.state.booked_lines[0].cost <= 10_000.0


class TestFlowDropsALineTooSmallToBook:
    def test_one_cent_channel_budget_books_nothing(self):
        import json
        from unittest.mock import MagicMock

        from ad_buyer.flows.deal_booking_flow import DealBookingFlow
        from ad_buyer.models.flow_state import ChannelAllocation

        flow = DealBookingFlow(
            client=MagicMock(),
            orchestrator=MagicMock(),
            campaign_brief={
                "objectives": ["awareness"],
                "budget": 50_000.0,
                "start_date": "2027-04-01",
                "end_date": "2027-04-30",
                "target_audience": {"geo": ["US"]},
            },
        )
        flow.state.budget_allocations = {
            "branding": ChannelAllocation(
                channel="branding", budget=0.01, percentage=0.0, rationale="x"
            )
        }
        line = {"product_id": "p1", "cpm": 13.5, "impressions": 500_000, "cost": 6_750.0}
        assert flow._parse_recommendations(json.dumps([line]), "branding") == []


class TestChatShowsOpenVolume:
    def test_open_volume_deal_is_flagged_not_reported_as_free(self):
        from types import SimpleNamespace

        from ad_buyer.interfaces.chat.main import _format_orchestration_result

        selection = SimpleNamespace(
            booked_deals=[_deal("q1", 13.5, None)],
            failed_bookings=[],
            total_spend=0.0,
            remaining_budget=50.0,
        )
        text = _format_orchestration_result(
            SimpleNamespace(selection=selection, discovered_sellers=[], ranked_quotes=[])
        )
        assert "open volume" in text
        assert "not capped by the budget" in text

    def test_fixed_volume_has_no_note(self):
        from types import SimpleNamespace

        from ad_buyer.interfaces.chat.main import _format_orchestration_result

        selection = SimpleNamespace(
            booked_deals=[_deal("q1", 13.5, 500_000)],
            failed_bookings=[],
            total_spend=6_750.0,
            remaining_budget=3_250.0,
        )
        text = _format_orchestration_result(
            SimpleNamespace(selection=selection, discovered_sellers=[], ranked_quotes=[])
        )
        assert "500,000 impressions" in text
        assert "not capped" not in text


# ---------------------------------------------------------------------------
# A booking the seller holds for approval reserves what it will cost
# ---------------------------------------------------------------------------


def _hold(quote_id: str):
    from ad_buyer.clients.deals_client import DealBookingPendingApproval

    return DealBookingPendingApproval(
        quote_id=quote_id,
        approval_id=f"apr-{quote_id}",
        message="held",
        body={"status": "pending_approval", "quote_id": quote_id},
    )


class TestHeldBookingReservesItsCost:
    """A held booking may still be approved and booked, without another
    budget check, so it reserves its full commitment, not only its minimum
    spend."""

    @pytest.mark.asyncio
    async def test_held_quote_blocks_a_second_quote_over_budget(self, orchestrator, clients):
        # $5,000 budget, max 3 deals; A and B each cost $3,400. A is held.
        # Reserving only A's minimum spend ($0) let B book too: $6,800 once
        # A is approved.
        orchestrator._deals_client_factory(_url("A")).book_deal.side_effect = _hold("A")
        orchestrator._deals_client_factory(_url("B")).book_deal.return_value = _deal(
            "B", 6.8, 500_000
        )
        quotes = [_quote("A", 6.8, 500_000), _quote("B", 6.8, 500_000)]
        selection = await orchestrator.select_and_book(
            ranked_quotes=quotes,
            budget=5_000.0,
            count=3,
            quote_seller_map={q.quote_id: _url(q.quote_id) for q in quotes},
        )

        assert [p["quote_id"] for p in selection.pending_approvals] == ["A"]
        assert selection.pending_approvals[0]["reserved_spend"] == 3_400.0
        assert selection.booked_deals == []
        clients[_url("B")].book_deal.assert_not_called()
        assert selection.failed_bookings[0]["quote_id"] == "B"
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"
        assert "remaining budget 1,600.00" in selection.failed_bookings[0]["error"]
        assert selection.total_spend == 0.0
        assert selection.remaining_budget == 1_600.0

    @pytest.mark.asyncio
    async def test_a_quote_that_fits_beside_the_hold_still_books(self, orchestrator, clients):
        orchestrator._deals_client_factory(_url("A")).book_deal.side_effect = _hold("A")
        orchestrator._deals_client_factory(_url("C")).book_deal.return_value = _deal(
            "C", 10.0, 100_000
        )
        quotes = [_quote("A", 6.8, 500_000), _quote("C", 10.0, 100_000)]  # $3,400 + $1,000
        selection = await orchestrator.select_and_book(
            ranked_quotes=quotes,
            budget=5_000.0,
            count=3,
            quote_seller_map={q.quote_id: _url(q.quote_id) for q in quotes},
        )
        assert [d.deal_id for d in selection.booked_deals] == ["DEAL-C"]
        assert selection.total_spend == 1_000.0
        assert selection.remaining_budget == 600.0  # 5,000 - 3,400 held - 1,000 booked

    @pytest.mark.asyncio
    async def test_minimum_spend_is_reserved_when_larger(self, orchestrator, clients):
        orchestrator._deals_client_factory(_url("A")).book_deal.side_effect = _hold("A")
        quotes = [_quote("A", 10.0, 10_000, minimum_spend=1_000.0)]  # CPM cost $100
        selection = await orchestrator.select_and_book(
            ranked_quotes=quotes, budget=5_000.0, count=3, quote_seller_map={"A": _url("A")}
        )
        assert selection.pending_approvals[0]["reserved_spend"] == 1_000.0
        assert selection.remaining_budget == 4_000.0

    @pytest.mark.asyncio
    async def test_open_volume_hold_reserves_its_minimum_spend(self, orchestrator, clients):
        # No volume: the cost can't be computed, so only the minimum spend is
        # reserved, as for a booking.
        orchestrator._deals_client_factory(_url("A")).book_deal.side_effect = _hold("A")
        quotes = [_quote("A", 6.8, None, minimum_spend=20.0)]
        selection = await orchestrator.select_and_book(
            ranked_quotes=quotes, budget=50.0, count=3, quote_seller_map={"A": _url("A")}
        )
        assert selection.pending_approvals[0]["reserved_spend"] == 20.0
        assert selection.remaining_budget == 30.0

    @pytest.mark.asyncio
    async def test_hold_over_budget_is_refused_before_it_is_sent(self, orchestrator, clients):
        quotes = [_quote("A", 6.8, 500_000)]
        selection = await orchestrator.select_and_book(
            ranked_quotes=quotes, budget=3_000.0, count=3, quote_seller_map={"A": _url("A")}
        )
        orchestrator._deals_client_factory(_url("A")).book_deal.assert_not_called()
        assert selection.pending_approvals == []
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"


class TestApprovedHoldCost:
    @pytest.mark.asyncio
    async def test_approved_at_the_reserved_cost_is_quiet(self, orchestrator, clients, caplog):
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        orchestrator._deals_client_factory(_url("A")).book_deal.return_value = _deal(
            "A", 6.8, 500_000
        )
        outcome = await orchestrator.resubmit_pending_booking(
            {
                "quote_id": "A",
                "approval_id": "apr-A",
                "seller_url": _url("A"),
                "reserved_spend": 3_400.0,
            }
        )
        assert outcome["status"] == "booked"
        assert "above the" not in caplog.text

    @pytest.mark.asyncio
    async def test_approved_above_the_reserved_cost_is_logged(self, orchestrator, clients, caplog):
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        orchestrator._deals_client_factory(_url("A")).book_deal.return_value = _deal(
            "A", 8.0, 500_000
        )
        outcome = await orchestrator.resubmit_pending_booking(
            {
                "quote_id": "A",
                "approval_id": "apr-A",
                "seller_url": _url("A"),
                "reserved_spend": 3_400.0,
            }
        )
        assert outcome["status"] == "booked"  # booked, not undone
        assert "costing 4000.00, above the 3400.00 reserved" in caplog.text


class TestConfirmedBookingCost:
    """A booking whose answer was lost warns like a held one (issue #187)."""

    @staticmethod
    async def _lose_then_confirm(orchestrator, confirmed):
        """Book A (3,400 reserved) with no answer, then confirm it as ``confirmed``."""
        book = orchestrator._deals_client_factory(_url("A")).book_deal
        book.side_effect = DealBookingOutcomeUnknown(
            "timed out",
            status_code=0,
            error_code="timeout",
            quote_id="A",
            idempotency_key="key-A",
            booking_request=DealBookingRequest(quote_id="A"),
        )
        selection = await orchestrator.select_and_book(
            ranked_quotes=[_quote("A", 6.8, 500_000)],
            budget=5_000.0,
            count=1,
            quote_seller_map={"A": _url("A")},
        )
        (entry,) = selection.unconfirmed_bookings
        book.side_effect = None
        book.return_value = confirmed
        return await orchestrator.confirm_unconfirmed_booking(entry)

    @pytest.mark.asyncio
    async def test_confirmed_above_the_reserved_cost_is_logged(self, orchestrator, clients, caplog):
        outcome = await self._lose_then_confirm(orchestrator, _deal("A", 8.0, 500_000))

        assert outcome["status"] == "booked"  # booked, not undone
        assert "Unconfirmed booking of quote A was confirmed as deal" in caplog.text
        assert "costing 4000.00, above the 3400.00 reserved" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("cpm", "impressions"), [(6.8, 500_000), (5.0, 500_000), (8.0, None)])
    async def test_no_warning_without_a_known_overspend(
        self, orchestrator, clients, caplog, cpm, impressions
    ):
        outcome = await self._lose_then_confirm(orchestrator, _deal("A", cpm, impressions))

        assert outcome["status"] == "booked"
        assert "above the" not in caplog.text


class TestReservedCurrency:
    """A late confirmation in another currency is never compared with the
    reservation as if the amounts were in the same currency."""

    @staticmethod
    def _deal_in(currency: str, cpm: float, impressions: int | None) -> DealResponse:
        deal = _deal("A", cpm, impressions)
        deal.pricing.currency = currency
        return deal

    @staticmethod
    async def _hold(orchestrator, exc, currency="USD"):
        """Book A (600.00 reserved, in ``currency``) and get ``exc`` back."""
        book = orchestrator._deals_client_factory(_url("A")).book_deal
        book.side_effect = exc
        quote = _quote("A", 6.0, 100_000)
        quote.currency = currency
        selection = await orchestrator.select_and_book(
            ranked_quotes=[quote],
            budget=5_000.0,
            count=1,
            quote_seller_map={"A": _url("A")},
        )
        book.side_effect = None
        return book, selection

    @staticmethod
    def _unknown():
        return DealBookingOutcomeUnknown(
            "timed out",
            status_code=0,
            error_code="timeout",
            quote_id="A",
            idempotency_key="key-A",
            booking_request=DealBookingRequest(quote_id="A"),
        )

    @staticmethod
    def _held():
        return DealBookingPendingApproval(
            quote_id="A", approval_id="apr-A", message="held for review", body={}
        )

    @pytest.mark.asyncio
    async def test_held_and_unconfirmed_entries_keep_the_quote_currency(
        self, orchestrator, clients
    ):
        _, unconfirmed = await self._hold(orchestrator, self._unknown(), currency="EUR")
        assert unconfirmed.unconfirmed_bookings[0]["reserved_currency"] == "EUR"

        clients.clear()
        _, held = await self._hold(orchestrator, self._held(), currency="EUR")
        assert held.pending_approvals[0]["reserved_currency"] == "EUR"

    @pytest.mark.asyncio
    async def test_unconfirmed_booking_confirmed_in_another_currency(
        self, orchestrator, clients, caplog
    ):
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        book, selection = await self._hold(orchestrator, self._unknown())
        (entry,) = selection.unconfirmed_bookings
        book.return_value = self._deal_in("JPY", 10.0, 100_000)  # 1,000.00 JPY

        outcome = await orchestrator.confirm_unconfirmed_booking(entry)

        assert outcome["status"] == "booked"  # the deal is still recorded
        assert "above the" not in caplog.text
        assert "confirmed as deal DEAL-A in JPY" in caplog.text
        assert "reserved 600.00 USD" in caplog.text

    @pytest.mark.asyncio
    async def test_held_booking_approved_in_another_currency(self, orchestrator, clients, caplog):
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        book, selection = await self._hold(orchestrator, self._held())
        (entry,) = selection.pending_approvals
        book.return_value = self._deal_in("JPY", 10.0, 100_000)

        outcome = await orchestrator.resubmit_pending_booking(entry)

        assert outcome["status"] == "booked"
        assert "above the" not in caplog.text
        assert "approved as deal DEAL-A in JPY" in caplog.text
        assert "reserved 600.00 USD" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("currency", ["USD", "usd", " USD "])
    async def test_same_currency_still_compares_amounts(
        self, orchestrator, clients, caplog, currency
    ):
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        book, selection = await self._hold(orchestrator, self._unknown())
        (entry,) = selection.unconfirmed_bookings
        book.return_value = self._deal_in(currency, 10.0, 100_000)  # 1,000.00 USD

        outcome = await orchestrator.confirm_unconfirmed_booking(entry)

        assert outcome["status"] == "booked"
        assert "costing 1000.00, above the 600.00 reserved" in caplog.text
        assert " in JPY" not in caplog.text

    @pytest.mark.asyncio
    async def test_entry_without_a_recorded_currency_compares_amounts(
        self, orchestrator, clients, caplog
    ):
        """Entries saved before the currency was recorded keep today's check."""
        caplog.set_level("WARNING", logger="ad_buyer.orchestration.multi_seller")
        orchestrator._deals_client_factory(_url("A")).book_deal.return_value = self._deal_in(
            "USD", 8.0, 500_000
        )
        outcome = await orchestrator.resubmit_pending_booking(
            {
                "quote_id": "A",
                "approval_id": "apr-A",
                "seller_url": _url("A"),
                "reserved_spend": 3_400.0,
            }
        )

        assert outcome["status"] == "booked"
        assert "costing 4000.00, above the 3400.00 reserved" in caplog.text


class TestHeldBookingOverHttp:
    """The same budget scenario through the real DealsClient, against a fake
    approval-gated seller (HTTP 202 for A, 201 for B)."""

    @pytest.mark.asyncio
    async def test_held_quote_reserves_over_http(self):
        import httpx

        from ad_buyer.clients.deals_client import DealsClient

        posted: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            quote_id = json.loads(request.content)["quote_id"]
            posted.append(quote_id)
            if quote_id == "A":
                return httpx.Response(
                    202,
                    json={
                        "status": "pending_approval",
                        "quote_id": "A",
                        "approval_id": "apr-A",
                        "message": "This booking requires seller approval.",
                    },
                )
            return httpx.Response(201, json=_deal(quote_id, 6.8, 500_000).model_dump(mode="json"))

        def factory(seller_url: str, **kwargs):
            c = DealsClient(seller_url=seller_url, timeout=5.0)
            c._client = httpx.AsyncClient(
                base_url=seller_url, transport=httpx.MockTransport(handler)
            )
            return c

        orchestrator = MultiSellerOrchestrator(
            registry_client=AsyncMock(),
            deals_client_factory=factory,
            event_bus=AsyncMock(),
            quote_normalizer=QuoteNormalizer(),
        )
        quotes = [_quote("A", 6.8, 500_000), _quote("B", 6.8, 500_000)]
        selection = await orchestrator.select_and_book(
            ranked_quotes=quotes,
            budget=5_000.0,
            count=3,
            quote_seller_map={q.quote_id: "http://seller.test" for q in quotes},
        )
        assert posted == ["A"]  # B was never sent
        assert selection.pending_approvals[0]["approval_id"] == "apr-A"
        assert selection.pending_approvals[0]["reserved_spend"] == 3_400.0
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"


class TestChatShowsTheReservation:
    def test_held_booking_shows_what_it_reserves(self):
        from types import SimpleNamespace

        from ad_buyer.interfaces.chat.main import _format_orchestration_result

        selection = SimpleNamespace(
            booked_deals=[],
            failed_bookings=[],
            pending_approvals=[
                {
                    "quote_id": "A",
                    "seller_id": "s",
                    "approval_id": "apr-A",
                    "reserved_spend": 3_400.0,
                }
            ],
            total_spend=0.0,
            remaining_budget=1_600.0,
        )
        text = _format_orchestration_result(
            SimpleNamespace(selection=selection, discovered_sellers=[], ranked_quotes=[])
        )
        assert "reserves $3,400.00 of the budget" in text


# ---------------------------------------------------------------------------
# A booking with no answer reserves what it may already have cost
# ---------------------------------------------------------------------------


def _lost(quote_id: str):
    from ad_buyer.clients.deals_client import DealBookingOutcomeUnknown
    from ad_buyer.models.deals import DealBookingRequest

    return DealBookingOutcomeUnknown(
        "timeout",
        status_code=0,
        error_code="timeout",
        quote_id=quote_id,
        idempotency_key=f"key-{quote_id}",
        booking_request=DealBookingRequest(quote_id=quote_id),
    )


class TestUnconfirmedBookingReservesItsCost:
    """No answer came back, so the seller may have booked: the booking
    reserves its full commitment, as a held one does."""

    @pytest.mark.asyncio
    async def test_unconfirmed_quote_blocks_a_second_quote_over_budget(self, orchestrator, clients):
        # $5,000 budget, max 3 deals; A and B each cost $3,400. A's answer
        # is lost. Reserving only A's minimum spend ($0) let B book too:
        # $6,800 if the seller booked A.
        orchestrator._deals_client_factory(_url("A")).book_deal.side_effect = _lost("A")
        orchestrator._deals_client_factory(_url("B")).book_deal.return_value = _deal(
            "B", 6.8, 500_000
        )
        quotes = [_quote("A", 6.8, 500_000), _quote("B", 6.8, 500_000)]
        selection = await orchestrator.select_and_book(
            ranked_quotes=quotes,
            budget=5_000.0,
            count=3,
            quote_seller_map={q.quote_id: _url(q.quote_id) for q in quotes},
        )

        assert [u["quote_id"] for u in selection.unconfirmed_bookings] == ["A"]
        assert selection.unconfirmed_bookings[0]["reserved_spend"] == 3_400.0
        assert selection.booked_deals == []
        clients[_url("B")].book_deal.assert_not_called()
        assert selection.failed_bookings[0]["quote_id"] == "B"
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"
        assert "remaining budget 1,600.00" in selection.failed_bookings[0]["error"]
        assert selection.remaining_budget == 1_600.0

    @pytest.mark.asyncio
    async def test_minimum_spend_is_reserved_when_larger(self, orchestrator, clients):
        orchestrator._deals_client_factory(_url("A")).book_deal.side_effect = _lost("A")
        quotes = [_quote("A", 10.0, 10_000, minimum_spend=1_000.0)]  # CPM cost $100
        selection = await orchestrator.select_and_book(
            ranked_quotes=quotes, budget=5_000.0, count=3, quote_seller_map={"A": _url("A")}
        )
        assert selection.unconfirmed_bookings[0]["reserved_spend"] == 1_000.0
        assert selection.remaining_budget == 4_000.0


class TestChatShowsUnconfirmedBookings:
    def test_unconfirmed_booking_is_listed_with_its_reservation(self):
        from types import SimpleNamespace

        from ad_buyer.interfaces.chat.main import _format_orchestration_result

        selection = SimpleNamespace(
            booked_deals=[],
            failed_bookings=[],
            pending_approvals=[],
            unconfirmed_bookings=[{"quote_id": "A", "seller_id": "s", "reserved_spend": 4_500.0}],
            total_spend=0.0,
            remaining_budget=500.0,
        )
        text = _format_orchestration_result(
            SimpleNamespace(selection=selection, discovered_sellers=[], ranked_quotes=[])
        )
        assert "Unconfirmed bookings (1):" in text
        assert "quote A" in text
        assert "reserves $4,500.00 of the budget" in text
        assert "Remaining budget: $500.00" in text


class TestChatShowsTheReservedCurrency:
    """A reservation in another currency is shown with its code, not as dollars (#192)."""

    @staticmethod
    def _text(pending=(), unconfirmed=()):
        from types import SimpleNamespace

        from ad_buyer.interfaces.chat.main import _format_orchestration_result

        selection = SimpleNamespace(
            booked_deals=[],
            failed_bookings=[],
            pending_approvals=list(pending),
            unconfirmed_bookings=list(unconfirmed),
            total_spend=0.0,
            remaining_budget=0.0,
        )
        return _format_orchestration_result(
            SimpleNamespace(selection=selection, discovered_sellers=[], ranked_quotes=[])
        )

    def test_held_booking_in_yen(self):
        text = self._text(
            pending=[
                {
                    "quote_id": "A",
                    "seller_id": "s",
                    "approval_id": "apr-A",
                    "reserved_spend": 1_000.0,
                    "reserved_currency": "JPY",
                }
            ]
        )
        assert "reserves 1,000.00 JPY of the budget" in text
        assert "$1,000.00" not in text

    def test_unconfirmed_booking_in_euros(self):
        text = self._text(
            unconfirmed=[
                {
                    "quote_id": "B",
                    "seller_id": "s",
                    "reserved_spend": 2_500.0,
                    "reserved_currency": " eur",
                }
            ]
        )
        assert "reserves 2,500.00 EUR of the budget" in text
        assert "$2,500.00" not in text

    def test_usd_and_older_entries_stay_in_dollars(self):
        text = self._text(
            pending=[
                {
                    "quote_id": "A",
                    "seller_id": "s",
                    "approval_id": "apr-A",
                    "reserved_spend": 600.0,
                    "reserved_currency": "USD",
                }
            ],
            unconfirmed=[{"quote_id": "B", "seller_id": "s", "reserved_spend": 700.0}],
        )
        assert "reserves $600.00 of the budget" in text
        assert "reserves $700.00 of the budget" in text


# ---------------------------------------------------------------------------
# A CPM that can't be checked is refused; the tolerance is half a cent
# ---------------------------------------------------------------------------


class TestInvalidCpmIsRefused:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("cpm", [float("nan"), float("inf"), -6.8])
    async def test_invalid_cpm_is_not_booked(self, orchestrator, clients, cpm):
        selection = await _book(orchestrator, clients, [_quote("q1", cpm, 500_000)], budget=50.0)

        assert selection.booked_deals == []
        clients[_url("q1")].book_deal.assert_not_called()
        assert selection.failed_bookings[0]["error_code"] == "invalid_price"
        assert selection.remaining_budget == 50.0

    @pytest.mark.asyncio
    async def test_zero_cpm_still_books(self, orchestrator, clients):
        selection = await _book(orchestrator, clients, [_quote("q1", 0.0, 500_000)], budget=50.0)
        assert len(selection.booked_deals) == 1


class TestBudgetTolerance:
    @pytest.mark.asyncio
    async def test_a_cent_over_budget_is_refused(self, orchestrator, clients):
        # $3,400.00 against $3,399.99.
        selection = await _book(
            orchestrator, clients, [_quote("q1", 6.8, 500_000)], budget=3_399.99
        )
        assert selection.booked_deals == []
        assert selection.failed_bookings[0]["error_code"] == "budget_exceeded"

    @pytest.mark.asyncio
    async def test_under_half_a_cent_over_books(self, orchestrator, clients):
        selection = await _book(
            orchestrator, clients, [_quote("q1", 6.8, 500_000)], budget=3_399.996
        )
        assert len(selection.booked_deals) == 1
