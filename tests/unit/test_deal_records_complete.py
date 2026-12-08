"""Booked deals are recorded with the seller's terms; CLI ``book`` saves and shows them.

On main, after a real booking the DealStore row kept the LLM's publisher
label as ``seller_url`` ("Premium Publisher Inc") and had a null
``seller_deal_id``, price, impressions and flight dates; CLI ``book`` used
no store at all and printed only totals, never the deal IDs.
"""

import json
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from typer.testing import CliRunner

from ad_buyer.flows.deal_booking_flow import DealBookingFlow
from ad_buyer.models.deals import (
    DealResponse,
    PricingInfo,
    ProductInfo,
    QuoteResponse,
    TermsInfo,
)
from ad_buyer.models.flow_state import ChannelAllocation, ProductRecommendation
from ad_buyer.orchestration.multi_seller import (
    DealSelection,
    MultiSellerOrchestrator,
    OrchestrationResult,
    SellerQuoteResult,
)
from ad_buyer.storage.deal_store import DealStore

SELLER_URL = "http://seller.example.com"


@pytest.fixture
def store(tmp_path):
    s = DealStore(f"sqlite:///{tmp_path / 'deals.db'}")
    s.connect()
    return s


# ---------------------------------------------------------------------------
# DealStore.record_booking_terms
# ---------------------------------------------------------------------------


class TestRecordBookingTerms:
    def test_fills_terms_and_skips_none(self, store):
        deal_id = store.save_deal(seller_url="", product_id="p1", flight_start="2027-01-10")

        assert store.record_booking_terms(
            deal_id, seller_url=SELLER_URL, seller_deal_id="DEAL-1", price=6.8, flight_start=None
        )

        row = store.get_deal(deal_id)
        assert row["seller_url"] == SELLER_URL
        assert row["seller_deal_id"] == "DEAL-1"
        assert row["price"] == 6.8
        assert row["flight_start"] == "2027-01-10"  # None never blanks a field

    def test_unknown_column_is_rejected(self, store):
        deal_id = store.save_deal(seller_url="", product_id="p1")
        with pytest.raises(ValueError):
            store.record_booking_terms(deal_id, status="booked")

    def test_missing_row_or_nothing_to_write(self, store):
        assert store.record_booking_terms("nope", price=1.0) is False
        deal_id = store.save_deal(seller_url="", product_id="p1")
        assert store.record_booking_terms(deal_id, price=None) is False


# ---------------------------------------------------------------------------
# Flow: the stored row carries the seller-confirmed terms
# ---------------------------------------------------------------------------


def _orchestrator() -> AsyncMock:
    async def orchestrate(inventory_requirements, deal_params, budget, max_deals=3):
        quote = QuoteResponse(
            quote_id="qt-1",
            status="available",
            product=ProductInfo(product_id=deal_params.product_id, name="ROS"),
            pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8),
            terms=TermsInfo(impressions=500_000),
        )
        deal = DealResponse(
            deal_id="SELLER-DEAL-1",
            deal_type="PG",
            status="active",
            quote_id="qt-1",
            product=ProductInfo(product_id=deal_params.product_id, name="ROS"),
            pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8),
            terms=TermsInfo(
                impressions=450_000, flight_start="2027-01-11", flight_end="2027-01-30"
            ),
        )
        return OrchestrationResult(
            discovered_sellers=[],
            quote_results=[
                SellerQuoteResult(
                    seller_id="seller-1",
                    seller_url=SELLER_URL,
                    quote=quote,
                    deal_type="PG",
                    error=None,
                )
            ],
            ranked_quotes=[],
            selection=DealSelection(
                booked_deals=[deal], failed_bookings=[], total_spend=0.0, remaining_budget=0.0
            ),
        )

    orch = AsyncMock(spec=MultiSellerOrchestrator)
    orch.orchestrate.side_effect = orchestrate
    return orch


def _held_flow(store) -> DealBookingFlow:
    flow = DealBookingFlow(client=MagicMock(), orchestrator=_orchestrator(), store=store)
    flow.state.campaign_brief = {
        "budget": 50_000,
        "start_date": "2027-01-10",
        "end_date": "2027-01-31",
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


class TestFlowRecordsConfirmedTerms:
    def test_awaiting_row_has_no_fake_seller_url(self, store):
        _held_flow(store)

        [row] = store.list_deals()
        assert row["status"] == "awaiting_approval"
        assert row["seller_url"] == ""  # not the LLM's publisher label
        assert row["impressions"] == 500_000
        assert (row["flight_start"], row["flight_end"]) == ("2027-01-10", "2027-01-31")

    def test_booked_row_has_seller_terms(self, store):
        flow = _held_flow(store)

        assert flow.approve_all()["status"] == "success"

        [row] = store.list_deals()
        assert row["status"] == "booked"
        assert row["seller_url"] == SELLER_URL
        assert row["seller_deal_id"] == "SELLER-DEAL-1"
        assert row["seller_id"] == "seller-1"
        assert row["deal_type"] == "PG"
        assert row["price"] == 6.8
        assert row["original_price"] == 8.0
        assert row["impressions"] == 450_000
        assert (row["flight_start"], row["flight_end"]) == ("2027-01-11", "2027-01-30")


# ---------------------------------------------------------------------------
# CLI book: saves to the store and prints the deal IDs
# ---------------------------------------------------------------------------


class TestCliBook:
    def _run(self, monkeypatch, tmp_path, store):
        from ad_buyer.interfaces.cli import main as cli

        brief = tmp_path / "brief.json"
        brief.write_text(
            json.dumps(
                {
                    "name": "c",
                    "objectives": ["awareness"],
                    "budget": 50_000,
                    "start_date": "2027-01-10",
                    "end_date": "2027-01-31",
                    "target_audience": {},
                }
            )
        )
        captured = {}

        def make_flow(client, store=None, campaign_brief=None):
            captured["store"] = store
            flow = _held_flow(store)
            flow.kickoff = lambda: None
            return flow

        monkeypatch.setattr(cli, "DealBookingFlow", make_flow)
        monkeypatch.setattr(cli, "_create_client", lambda: MagicMock())
        monkeypatch.setattr(cli, "_open_deal_store", lambda: store)
        result = CliRunner().invoke(cli.app, ["book", str(brief), "--auto-approve"])
        return result, captured

    def test_book_saves_deals_and_prints_ids(self, monkeypatch, tmp_path, store):
        result, captured = self._run(monkeypatch, tmp_path, store)

        assert result.exit_code == 0, result.output
        assert captured["store"] is store
        assert "SELLER-DEAL-1" in result.output
        [row] = store.list_deals()
        assert row["seller_deal_id"] == "SELLER-DEAL-1"

    def test_open_deal_store_uses_database_url(self, monkeypatch, tmp_path):
        from ad_buyer.interfaces.cli import main as cli

        db = tmp_path / "cli.db"
        monkeypatch.setattr(cli, "settings", SimpleNamespace(database_url=f"sqlite:///{db}"))
        assert isinstance(cli._open_deal_store(), DealStore)
        assert pathlib.Path(db).exists()


class TestCliFailureOutput:
    """`book` explains failed lines in readable text."""

    def _output(self, result):
        from rich.console import Console

        from ad_buyer.interfaces.cli import main as cli

        console = Console(record=True, width=200)
        original = cli.console
        cli.console = console
        try:
            cli._show_booking_result(result)
        finally:
            cli.console = original
        return console.export_text()

    def test_reasons_replace_unknown_error(self):
        out = self._output(
            {"status": "failed", "failed": [{"product_id": "prod-1", "error": "seller timeout"}]}
        )
        assert "Unknown error" not in out
        assert "Booking failed." in out
        assert "Not booked: prod-1: seller timeout" in out

    def test_orchestrator_details_are_readable(self):
        out = self._output(
            {
                "status": "failed",
                "failed": [
                    {
                        "product_id": "prod-2",
                        "details": [
                            {"seller_id": "seller-a", "quote_id": "q1", "error": "quote expired"},
                            {"error": "no viable quotes from any seller"},
                        ],
                    }
                ],
            }
        )
        expected = "seller-a: quote expired; no viable quotes from any seller"
        assert f"Not booked: prod-2: {expected}" in out
        assert "{" not in out and "quote_id" not in out

    def test_no_reasons_still_says_unknown(self):
        assert "Booking failed: Unknown error" in self._output({"status": "failed"})
