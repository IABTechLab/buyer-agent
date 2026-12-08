"""Prices carry the campaign's currency, and prices in another currency are never compared.

Every price the buyer sends (quote target, linear TV target CPP, negotiation
offer) is labelled with the campaign's ISO 4217 currency instead of USD. A
quote, re-quote or negotiation counter in a different currency is skipped
with ``currency_mismatch``: there is no exchange-rate conversion, so its
number means nothing against the buyer's ceiling.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ad_buyer.clients.contract_mappers import (
    normalize_negotiation_round_response,
    to_wire_negotiation_message,
    to_wire_quote_request,
)
from ad_buyer.events.models import EventType
from ad_buyer.flows.deal_booking_flow import DealBookingFlow
from ad_buyer.interfaces.api.main import CampaignBrief
from ad_buyer.models.currency import normalize_currency_code
from ad_buyer.models.deals import PricingInfo, QuoteRequest
from ad_buyer.models.flow_state import (
    BookedLine,
    ChannelAllocation,
    ExecutionStatus,
    ProductRecommendation,
)
from ad_buyer.models.linear_tv import LinearTVParams
from ad_buyer.negotiation.client import NegotiationClient
from ad_buyer.negotiation.models import NegotiationSession
from ad_buyer.orchestration.multi_seller import DealSelection, OrchestrationResult
from ad_buyer.storage.deal_store import DealStore
from tests.unit import test_orchestrator_negotiation as negotiation_tests
from tests.unit.test_deal_records_complete import _deal as _seller_deal
from tests.unit.test_deal_records_complete import _orchestrator as _records_orchestrator
from tests.unit.test_negotiation_quote_correlation import _patched_httpx
from tests.unit.test_orchestrator_negotiation import (
    CEILING,
    SELLER_URL,
    TARGET,
    _deal,
    _deal_params,
    _orchestrator,
    _quote,
    _requirements,
    _round,
)

mock_deals_client_factory = negotiation_tests.mock_deals_client_factory
mock_event_bus = negotiation_tests.mock_event_bus
mock_negotiation_client = negotiation_tests.mock_negotiation_client
mock_registry_client = negotiation_tests.mock_registry_client


def _in(currency, quote):
    quote.pricing = PricingInfo(
        base_cpm=quote.pricing.base_cpm, final_cpm=quote.pricing.final_cpm, currency=currency
    )
    return quote


def _eur_params(**overrides):
    params = _deal_params(**overrides)
    params.currency = "EUR"
    return params


class TestCurrencyCode:
    @pytest.mark.parametrize("raw, code", [("EUR", "EUR"), (" eur ", "EUR"), ("gbp", "GBP")])
    def test_normalizes(self, raw, code):
        assert normalize_currency_code(raw) == code

    @pytest.mark.parametrize("raw", ["", "EU", "EURO", "E1R", None, 978])
    def test_rejects(self, raw):
        with pytest.raises(ValueError):
            normalize_currency_code(raw)


class TestOutgoingPrices:
    def test_quote_target_defaults_to_usd(self):
        body = to_wire_quote_request(QuoteRequest(product_id="p", target_cpm=35.0))

        assert body.target_cpm.currency == "USD"

    def test_quote_target_carries_campaign_currency(self):
        body = to_wire_quote_request(
            QuoteRequest(product_id="p", target_cpm=35.0, currency="eur")
        ).model_dump(mode="json", exclude_none=True)

        assert body["target_cpm"] == {"amount_micros": 35_000_000, "currency": "EUR"}

    def test_linear_tv_target_cpp_carries_campaign_currency(self):
        req = QuoteRequest(
            product_id="p",
            media_type="linear_tv",
            currency="EUR",
            linear_tv=LinearTVParams(target_demo="A25-54", target_cpp=40.0),
        )

        assert to_wire_quote_request(req).linear_tv.target_cpp.currency == "EUR"

    def test_invalid_currency_rejected(self):
        with pytest.raises(ValidationError):
            QuoteRequest(product_id="p", currency="EURO")

    def test_negotiation_offer_carries_currency(self):
        msg = to_wire_negotiation_message(
            action="counter", proposal_id="p-1", buyer_price=12.0, currency="EUR"
        )

        assert msg.buyer_price.currency == "EUR"

    def test_seller_round_currency_is_read(self):
        data = normalize_negotiation_round_response(
            {
                "negotiation_id": "neg-1",
                "status": "active",
                "round": {
                    "round_number": 2,
                    "buyer_price": {"amount_micros": 10_000_000, "currency": "EUR"},
                    "seller_price": {"amount_micros": 13_000_000, "currency": "GBP"},
                    "action": "counter",
                },
            }
        )

        assert (data["seller_price"], data["currency"]) == (13.0, "GBP")


class TestNegotiationClient:
    async def test_counter_offer_sends_session_currency_and_records_seller_currency(self):
        bodies = []

        def handler(request):
            bodies.append(json.loads(request.content))
            return __import__("httpx").Response(
                200,
                json={
                    "negotiation_id": "neg-1",
                    "status": "active",
                    "round": {
                        "round_number": 2,
                        "buyer_price": {"amount_micros": 10_000_000, "currency": "EUR"},
                        "seller_price": {"amount_micros": 11_000_000, "currency": "EUR"},
                        "action": "counter",
                    },
                },
            )

        session = NegotiationSession(
            proposal_id="prop-1",
            seller_url=SELLER_URL,
            negotiation_id="neg-1",
            current_seller_price=13.0,
            currency="EUR",
        )
        with _patched_httpx(handler):
            round_result = await NegotiationClient().counter_offer(session, 10.0)
            await NegotiationClient().accept(session)

        assert [b["buyer_price"]["currency"] for b in bodies] == ["EUR", "EUR"]
        assert round_result.currency == "EUR"


class TestQuotesInAnotherCurrency:
    async def test_matching_currency_books(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _in("EUR", _quote(quote_id="q-eur", final_cpm=11.0))
        client.book_deal.return_value = _deal(quote_id="q-eur", final_cpm=11.0)
        orch = _orchestrator(
            mock_registry_client, mock_deals_client_factory, mock_event_bus, mock_negotiation_client
        )

        result = await orch.orchestrate(_requirements(), _eur_params(), budget=100_000.0)

        assert len(result.selection.booked_deals) == 1
        sent = client.request_quote.call_args.args[0]
        assert (sent.currency, sent.target_cpm) == ("EUR", TARGET)

    async def test_cheaper_quote_in_another_currency_is_not_booked(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _in("USD", _quote(quote_id="q-usd", final_cpm=5.0))
        orch = _orchestrator(
            mock_registry_client, mock_deals_client_factory, mock_event_bus, mock_negotiation_client
        )

        result = await orch.orchestrate(_requirements(), _eur_params(), budget=100_000.0)

        assert result.selection.booked_deals == []
        client.book_deal.assert_not_awaited()
        [quote_result] = result.quote_results
        assert quote_result.quote is None
        assert quote_result.error.startswith("currency_mismatch: seller priced in USD")

    async def test_usd_campaign_unchanged(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _quote(quote_id="q-usd", final_cpm=11.0)
        client.book_deal.return_value = _deal(quote_id="q-usd", final_cpm=11.0)
        orch = _orchestrator(
            mock_registry_client, mock_deals_client_factory, mock_event_bus, mock_negotiation_client
        )

        result = await orch.orchestrate(_requirements(), _deal_params(), budget=100_000.0)

        assert len(result.selection.booked_deals) == 1
        assert client.request_quote.call_args.args[0].currency == "USD"


class TestNegotiationInAnotherCurrency:
    async def test_counter_in_another_currency_walks(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.return_value = _in("EUR", _quote(quote_id="q-high", final_cpm=15.0))
        counter = _round(2, TARGET, 9.0)
        counter.currency = "USD"
        mock_negotiation_client.counter_offer.return_value = counter
        orch = _orchestrator(
            mock_registry_client, mock_deals_client_factory, mock_event_bus, mock_negotiation_client
        )

        result = await orch.orchestrate(_requirements(), _eur_params(), budget=100_000.0)

        assert result.selection.booked_deals == []
        assert result.negotiations[0]["outcome"] == "currency_mismatch"
        mock_negotiation_client.accept.assert_not_awaited()
        mock_negotiation_client.decline.assert_awaited()
        session = mock_negotiation_client.counter_offer.call_args.args[0]
        assert session.currency == "EUR"

    async def test_counter_in_campaign_currency_still_books(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.side_effect = [
            _in("EUR", _quote(quote_id="q-high", final_cpm=15.0)),
            _in("EUR", _quote(quote_id="q-neg", final_cpm=11.5)),
        ]
        client.book_deal.return_value = _deal(quote_id="q-neg", final_cpm=11.5)
        counter = _round(2, TARGET, 11.5)
        counter.currency = "EUR"
        mock_negotiation_client.counter_offer.return_value = counter
        orch = _orchestrator(
            mock_registry_client, mock_deals_client_factory, mock_event_bus, mock_negotiation_client
        )

        result = await orch.orchestrate(_requirements(), _eur_params(), budget=100_000.0)

        assert len(result.selection.booked_deals) == 1
        assert client.request_quote.call_args_list[1].args[0].currency == "EUR"

    async def test_requote_in_another_currency_is_refused(
        self,
        mock_registry_client,
        mock_deals_client_factory,
        mock_event_bus,
        mock_negotiation_client,
    ):
        client = mock_deals_client_factory(SELLER_URL)
        client.request_quote.side_effect = [
            _in("EUR", _quote(quote_id="q-high", final_cpm=15.0)),
            _in("USD", _quote(quote_id="q-neg", final_cpm=11.5)),
        ]
        mock_negotiation_client.counter_offer.return_value = _round(2, TARGET, 11.5)
        orch = _orchestrator(
            mock_registry_client, mock_deals_client_factory, mock_event_bus, mock_negotiation_client
        )

        result = await orch.orchestrate(_requirements(), _eur_params(), budget=100_000.0)

        assert result.selection.booked_deals == []
        client.book_deal.assert_not_awaited()
        assert result.negotiations[0]["outcome"] == "requote_currency_mismatch"


class _BriefOnlyFlow(DealBookingFlow):
    """The booking flow's brief handling, without a CrewAI flow run."""

    def __init__(self, brief):
        self._brief_state = MagicMock(campaign_brief=brief)

    @property
    def state(self):
        return self._brief_state


def _flow(brief):
    return _BriefOnlyFlow(brief)


class TestBriefPriceLimits:
    def test_eur_brief_reads_plain_limits(self):
        flow = _flow({"currency": "EUR", "kpis": {"max_cpm": 14.0, "target_cpm": 11.0}})

        assert flow._campaign_currency() == "EUR"
        assert flow._brief_price_split() == (14.0, 11.0)

    def test_eur_brief_ignores_usd_named_limits(self):
        flow = _flow({"currency": "EUR", "kpis": {"max_cpm_usd": 14.0, "target_cpm_usd": 11.0}})

        assert flow._brief_price_split() == (None, None)

    def test_usd_brief_keeps_legacy_keys(self):
        flow = _flow({"kpis": {"max_cpm_usd": 14.0, "target_cpm_usd": 11.0}})

        assert flow._campaign_currency() == "USD"
        assert flow._brief_price_split() == (14.0, 11.0)

    async def test_booking_threads_campaign_currency(self):
        flow = _flow({"currency": "EUR", "kpis": {"max_cpm": CEILING}, "start_date": "2099-01-01"})
        orchestrator = MagicMock()
        orchestrator.orchestrate = AsyncMock(return_value=MagicMock())
        flow._get_orchestrator = MagicMock(return_value=orchestrator)
        flow._typed_audience_plan = MagicMock(return_value=None)
        rec = MagicMock(
            channel="display", product_id="p", product_name="P", impressions=1000, cpm=10.0
        )

        await flow._book_approved([rec])

        kwargs = orchestrator.orchestrate.call_args.kwargs
        assert kwargs["deal_params"].currency == "EUR"
        assert kwargs["inventory_requirements"].max_cpm == CEILING


class TestRestBrief:
    def _brief(self, **overrides):
        return {
            "name": "Spring",
            "objectives": ["awareness"],
            "budget": 50_000,
            "start_date": "2099-03-01",
            "end_date": "2099-03-31",
            "target_audience": {},
            **overrides,
        }

    def test_defaults_to_usd(self):
        assert CampaignBrief(**self._brief()).currency == "USD"

    def test_currency_normalized(self):
        assert CampaignBrief(**self._brief(currency="eur")).currency == "EUR"

    def test_invalid_currency_rejected(self):
        with pytest.raises(ValidationError):
            CampaignBrief(**self._brief(currency="euros"))

    def test_usd_named_limits_on_non_usd_brief_rejected(self):
        with pytest.raises(ValidationError, match="kpis.max_cpm_usd are USD amounts"):
            CampaignBrief(**self._brief(currency="EUR", kpis={"max_cpm_usd": 14.0}))

    def test_usd_named_limits_on_usd_brief_allowed(self):
        brief = CampaignBrief(**self._brief(kpis={"max_cpm_usd": 14.0, "target_cpm_usd": 11.0}))

        assert brief.kpis["max_cpm_usd"] == 14.0

    def test_bookings_route_returns_422(self):
        from ad_buyer.auth.dependencies import require_operator_key
        from ad_buyer.interfaces.api.main import app

        app.dependency_overrides[require_operator_key] = lambda: None
        try:
            resp = TestClient(app).post(
                "/bookings",
                json={"brief": self._brief(currency="EUR", kpis={"max_cpm_usd": 14.0})},
            )
        finally:
            app.dependency_overrides.pop(require_operator_key, None)

        assert resp.status_code == 422
        assert "USD amounts" in resp.text


class TestBookedLine:
    def test_carries_currency(self):
        line = BookedLine(
            dealId="d",
            productId="p",
            productName="P",
            channel="display",
            impressions=1,
            cost=1.0,
            bookingStatus="booked",
            bookedAt="2099-01-01T00:00:00Z",
            currency="EUR",
        )

        assert line.currency == "EUR"


@pytest.fixture
def store(tmp_path):
    deal_store = DealStore(f"sqlite:///{tmp_path / 'deals.db'}")
    deal_store.connect()
    return deal_store


def _eur_held_flow(store):
    flow = DealBookingFlow(client=MagicMock(), orchestrator=_records_orchestrator(), store=store)
    flow.state.campaign_brief = {
        "budget": 50_000,
        "start_date": "2027-01-10",
        "end_date": "2027-01-31",
        "currency": "EUR",
    }
    flow.state.budget_allocations = {
        "branding": ChannelAllocation(
            channel="branding", budget=10_000, percentage=100, rationale="x"
        )
    }
    flow.state.channel_recommendations = {
        "branding": [
            ProductRecommendation(
                product_id="prod-ros",
                product_name="Standard Display - ROS",
                publisher="Premium Publisher Inc",
                channel="branding",
                impressions=500_000,
                cpm=8.0,
                cost=4_000.0,
            )
        ]
    }
    flow.consolidate_recommendations({})
    return flow


class TestBookingRecordsCurrency:
    def test_awaiting_row_is_in_the_campaign_currency(self, store):
        _eur_held_flow(store)

        [row] = store.list_deals()
        assert (row["status"], row["currency"]) == ("awaiting_approval", "EUR")

    def test_booked_line_and_event_carry_the_sellers_currency(self, store):
        flow = _eur_held_flow(store)
        flow._orchestrator.orchestrate.side_effect = None
        flow._orchestrator.orchestrate.return_value = OrchestrationResult(
            discovered_sellers=[],
            quote_results=[],
            ranked_quotes=[],
            selection=DealSelection(
                booked_deals=[_seller_deal(currency="EUR")],
                failed_bookings=[],
                total_spend=0.0,
                remaining_budget=0.0,
            ),
        )

        with patch("ad_buyer.flows.deal_booking_flow.emit_event_sync") as emit:
            assert flow.approve_all()["status"] == "success"

        assert [line.currency for line in flow.state.booked_lines] == ["EUR"]
        [booked] = [c for c in emit.call_args_list if c.args[0] == EventType.DEAL_BOOKED]
        assert booked.kwargs["payload"]["currency"] == "EUR"


class TestFlowBriefValidation:
    """Briefs that skip the REST model (CLI, direct flow use) get the same currency checks."""

    BASE = {
        "objectives": ["reach"],
        "budget": 1000,
        "start_date": "2027-01-04",
        "end_date": "2027-01-31",
        "target_audience": {"geo": ["GB"]},
    }

    def _receive(self, **extra):
        flow = DealBookingFlow(MagicMock(), campaign_brief={**self.BASE, **extra})
        with patch("ad_buyer.flows.deal_booking_flow.emit_event_sync"):
            return flow, flow.receive_campaign_brief()

    def test_invalid_currency_fails_validation(self):
        flow, result = self._receive(currency="POUNDS")

        assert result["status"] == "failed"
        assert flow.state.execution_status == ExecutionStatus.VALIDATION_FAILED
        assert "3-letter ISO 4217" in flow.state.errors[0]

    def test_usd_named_limits_on_non_usd_brief_fail_validation(self):
        flow, result = self._receive(currency="GBP", kpis={"max_cpm_usd": 12.0})

        assert result["status"] == "failed"
        assert "kpis.max_cpm_usd are USD amounts but the brief is in GBP" in flow.state.errors[0]

    @pytest.mark.parametrize(
        "extra",
        [
            {"currency": "gbp", "kpis": {"max_cpm": 12.0}},
            {"kpis": {"max_cpm_usd": 12.0, "target_cpm_usd": 9.0}},
            {},
        ],
    )
    def test_valid_briefs_are_received(self, extra):
        flow, result = self._receive(**extra)

        assert result["status"] == "success"
        assert flow.state.errors == []
