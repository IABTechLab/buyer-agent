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


# ---------------------------------------------------------------------------
# Review follow-ups: currency, one write, re-submitted deals, CLI held list
# ---------------------------------------------------------------------------


def _deal(deal_id="SELLER-DEAL-1", currency="USD") -> DealResponse:
    return DealResponse(
        deal_id=deal_id,
        deal_type="PD",
        status="active",
        quote_id="qt-1",
        product=ProductInfo(product_id="prod-ros", name="ROS"),
        pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8, currency=currency),
        terms=TermsInfo(impressions=450_000, flight_start="2027-01-11", flight_end="2027-01-30"),
    )


class TestCurrencyIsRecorded:
    def test_booked_row_keeps_the_sellers_currency(self, store):
        flow = _held_flow(store)
        orch = flow._orchestrator

        async def orchestrate(inventory_requirements, deal_params, budget, max_deals=3):
            return OrchestrationResult(
                discovered_sellers=[],
                quote_results=[],
                ranked_quotes=[],
                selection=DealSelection(
                    booked_deals=[_deal(currency="EUR")],
                    failed_bookings=[],
                    total_spend=0.0,
                    remaining_budget=0.0,
                ),
            )

        orch.orchestrate.side_effect = orchestrate
        flow.approve_all()

        [row] = store.list_deals()
        assert row["currency"] == "EUR"  # not the column's USD default

    def test_currency_is_a_booking_term(self, store):
        deal_id = store.save_deal(seller_url="", product_id="p1")
        assert store.record_booking_terms(deal_id, currency="GBP")
        assert store.get_deal(deal_id)["currency"] == "GBP"


class TestTermsAndStatusInOneWrite:
    def test_status_and_terms_written_together(self, store):
        deal_id = store.save_deal(seller_url="", product_id="p1", status="awaiting_approval")
        commits = []
        store._conn = _CommitSpy(store._conn, commits)

        assert store.update_deal_status(
            deal_id, "booked", terms={"seller_deal_id": "D-1", "price": 6.8, "currency": None}
        )
        store._conn = store._conn.inner

        row = store.get_deal(deal_id)
        assert (row["status"], row["seller_deal_id"], row["price"]) == ("booked", "D-1", 6.8)
        assert row["currency"] == "USD"  # None never blanks a field
        assert len(commits) == 1  # one commit for terms + status (the history is separate)

    def test_terms_kept_when_the_transition_is_refused(self, store):
        deal_id = store.save_deal(seller_url="", product_id="p1", status="cancelled")
        assert store.update_deal_status(deal_id, "booked", terms={"seller_deal_id": "D-1"}) is False
        row = store.get_deal(deal_id)
        assert (row["status"], row["seller_deal_id"]) == ("cancelled", "D-1")

    def test_unknown_term_writes_nothing(self, store):
        deal_id = store.save_deal(seller_url="", product_id="p1", status="awaiting_approval")
        with pytest.raises(ValueError):
            store.update_deal_status(deal_id, "booked", terms={"status": "x"})
        assert store.get_deal(deal_id)["status"] == "awaiting_approval"

    def test_flow_books_with_one_status_call(self, store):
        flow = _held_flow(store)
        calls = []
        real = store.update_deal_status

        def spy(deal_id, new_status, **kw):
            calls.append((new_status, sorted((kw.get("terms") or {}).keys())))
            return real(deal_id, new_status, **kw)

        store.update_deal_status = spy
        store.record_booking_terms = MagicMock(side_effect=AssertionError("separate write"))

        flow.approve_all()

        assert [c for c in calls if c[0] == "booked"] == [
            (
                "booked",
                sorted(
                    [
                        "seller_url",
                        "seller_deal_id",
                        "seller_id",
                        "deal_type",
                        "price",
                        "original_price",
                        "currency",
                        "impressions",
                        "flight_start",
                        "flight_end",
                    ]
                ),
            )
        ]

    def test_a_store_without_terms_still_gets_status_updates(self):
        class OldStore:
            def __init__(self):
                self.calls = []

            def update_deal_status(self, deal_id, new_status, triggered_by="system"):
                self.calls.append(new_status)
                return True

        flow = DealBookingFlow(client=MagicMock(), orchestrator=_orchestrator(), store=None)
        old = OldStore()
        flow._store = old
        flow._persist_deal_status("d-1", "failed")
        assert old.calls == ["failed"]


class _CommitSpy:
    """Wraps a sqlite3 connection and counts commit() calls."""

    def __init__(self, inner, commits):
        self.inner = inner
        self._commits = commits

    def commit(self):
        self._commits.append(1)
        return self.inner.commit()

    def __getattr__(self, name):
        return getattr(self.inner, name)


class TestResubmittedDealIsRecorded:
    def test_deal_booked_on_resubmit_gets_the_sellers_terms(self, store):
        flow = _held_flow(store)
        orch = flow._orchestrator

        async def hold(inventory_requirements, deal_params, budget, max_deals=3):
            quote = QuoteResponse(
                quote_id="qt-1",
                status="available",
                product=ProductInfo(product_id="prod-ros", name="ROS"),
                pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8),
                terms=TermsInfo(impressions=450_000),
            )
            return OrchestrationResult(
                discovered_sellers=[],
                quote_results=[
                    SellerQuoteResult(
                        seller_id="seller-1",
                        seller_url=SELLER_URL,
                        quote=quote,
                        deal_type="PD",
                        error=None,
                    )
                ],
                ranked_quotes=[],
                selection=DealSelection(
                    booked_deals=[],
                    failed_bookings=[],
                    total_spend=0.0,
                    remaining_budget=0.0,
                    pending_approvals=[
                        {
                            "quote_id": "qt-1",
                            "approval_id": "apr-1",
                            "seller_id": "publisher-own-id",  # the quote's seller_id
                            "seller_url": SELLER_URL,
                            "reserved_spend": 0.0,
                            "message": "held",
                            "booking_request": {"quote_id": "qt-1"},
                        }
                    ],
                ),
            )

        orch.orchestrate.side_effect = hold
        assert flow.approve_all()["status"] == "pending_seller_approval"
        orch.resubmit_pending_booking.return_value = {
            "quote_id": "qt-1",
            "approval_id": "apr-1",
            "status": "booked",
            "deal": _deal(),
        }

        flow.resubmit_seller_approvals()

        [row] = store.list_deals()
        assert row["status"] == "booked"
        assert row["seller_url"] == SELLER_URL
        assert row["seller_deal_id"] == "SELLER-DEAL-1"
        assert row["price"] == 6.8
        # Same seller key as a directly booked line: the registry's id.
        assert row["seller_id"] == "seller-1"
        assert flow.state.booked_lines[0].seller_id == "seller-1"


class TestCliListsHeldBookings:
    """The #160 merge put the held list after ``_failure_reason``'s return,
    where it never ran."""

    def _output(self, result, booked_lines=None):
        from rich.console import Console

        from ad_buyer.interfaces.cli import main as cli

        console = Console(record=True, width=200)
        original = cli.console
        cli.console = console
        try:
            cli._show_booking_result(result, booked_lines)
        finally:
            cli.console = original
        return console.export_text()

    def test_all_held(self):
        out = self._output(
            {
                "status": "pending_seller_approval",
                "pending_seller_approval": [
                    {"product_id": "prod-1", "quote_id": "q-1", "approval_id": "apr-1"}
                ],
            }
        )
        assert "Waiting for seller approval" in out
        assert "Pending seller approval (1)" in out
        assert "prod-1 | quote q-1 | approval apr-1" in out
        assert "Booking failed" not in out

    def test_booked_table_then_held_list(self):
        from datetime import UTC, datetime

        from ad_buyer.models.flow_state import BookedLine

        line = BookedLine(
            deal_id="DEAL-9",
            product_id="prod-2",
            product_name="ROS",
            channel="branding",
            impressions=1_000,
            cpm=5.0,
            cost=5.0,
            booking_status="booked",
            booked_at=datetime.now(UTC),
            seller_id="seller-1",
        )
        out = self._output(
            {
                "status": "success",
                "booked": 1,
                "pending_seller_approval": [{"product_id": "prod-1", "quote_id": "q-1"}],
            },
            [line],
        )
        assert out.index("DEAL-9") < out.index("Pending seller approval (1)")


class TestConfirmedAfterTimeoutIsRecorded:
    """#168's confirm path: a booking whose answer timed out and is confirmed
    on the retry gets the same complete row as a direct booking."""

    def test_confirmed_deal_gets_the_sellers_terms(self, store):
        flow = _held_flow(store)
        orch = flow._orchestrator

        async def timed_out(inventory_requirements, deal_params, budget, max_deals=3):
            quote = QuoteResponse(
                quote_id="qt-1",
                status="available",
                product=ProductInfo(product_id="prod-ros", name="ROS"),
                pricing=PricingInfo(base_cpm=8.0, final_cpm=6.8),
                terms=TermsInfo(impressions=450_000),
            )
            return OrchestrationResult(
                discovered_sellers=[],
                quote_results=[
                    SellerQuoteResult(
                        seller_id="seller-1",
                        seller_url=SELLER_URL,
                        quote=quote,
                        deal_type="PD",
                        error=None,
                    )
                ],
                ranked_quotes=[],
                selection=DealSelection(
                    booked_deals=[],
                    failed_bookings=[],
                    total_spend=0.0,
                    remaining_budget=0.0,
                    unconfirmed_bookings=[
                        {
                            "quote_id": "qt-1",
                            "seller_id": "publisher-own-id",  # the quote's, not the registry's
                            "seller_url": SELLER_URL,
                            "idempotency_key": "k-1",
                            "booking_request": {"quote_id": "qt-1"},
                            "reserved_spend": 0.0,
                            "error": "timeout",
                        }
                    ],
                ),
            )

        orch.orchestrate.side_effect = timed_out
        flow.approve_all()
        [row] = store.list_deals()
        assert row["seller_deal_id"] is None  # not confirmed yet
        assert row["status"] == "booking"  # outcome unknown, not terminal "failed"

        orch.confirm_unconfirmed_booking.return_value = {"status": "unknown", "error": "t"}
        flow.approve_all()  # still no answer: stays "booking"
        assert store.list_deals()[0]["status"] == "booking"

        orch.confirm_unconfirmed_booking.return_value = {"status": "booked", "deal": _deal()}
        flow.approve_all()

        [row] = store.list_deals()
        assert row["status"] == "booked"
        assert row["seller_url"] == SELLER_URL
        assert row["seller_deal_id"] == "SELLER-DEAL-1"
        assert row["seller_id"] == "seller-1"
        assert row["price"] == 6.8
        assert flow.state.booked_lines[0].seller_id == "seller-1"
        assert orch.orchestrate.call_count == 1  # confirmed, never re-quoted


class TestRetryAfterAFailedBooking:
    """A failed line can be approved again, so its row must be able to leave
    ``failed`` (#177: it stayed ``failed`` with the seller's booked terms)."""

    @staticmethod
    def _no_viable_quote(*_args, **_kwargs):
        return OrchestrationResult(
            discovered_sellers=[],
            quote_results=[],
            ranked_quotes=[],
            selection=DealSelection(
                booked_deals=[], failed_bookings=[], total_spend=0.0, remaining_budget=0.0
            ),
        )

    def _failed_flow(self, store, failure):
        flow = _held_flow(store)
        books = flow._orchestrator.orchestrate.side_effect
        flow._orchestrator.orchestrate.side_effect = failure
        assert flow.approve_all()["booked"] == 0
        assert store.list_deals()[0]["status"] == "failed"
        return flow, books

    @pytest.mark.parametrize("failure", ["no viable quote", "orchestrator error"])
    def test_row_is_booked_when_the_retry_books(self, store, failure):
        flow, books = self._failed_flow(
            store,
            self._no_viable_quote if failure == "no viable quote" else RuntimeError("seller down"),
        )
        flow._orchestrator.orchestrate.side_effect = books
        assert flow.approve_all()["booked"] == 1

        [row] = store.list_deals(status="booked")
        assert (row["seller_deal_id"], row["price"]) == ("SELLER-DEAL-1", 6.8)
        assert store.list_deals(status="failed") == []
        steps = [
            (h["from_status"], h["to_status"]) for h in store.get_status_history("deal", row["id"])
        ]
        assert ("awaiting_approval", "failed") in steps
        assert ("failed", "booked") in steps

    def test_row_is_booking_when_the_retry_gets_no_answer(self, store):
        flow, _ = self._failed_flow(store, self._no_viable_quote)
        result = self._no_viable_quote()
        result.selection.unconfirmed_bookings = [
            {"quote_id": "qt-1", "seller_url": SELLER_URL, "error": "timeout"}
        ]
        flow._orchestrator.orchestrate.side_effect = lambda *_a, **_k: result
        flow.approve_all()
        assert store.list_deals()[0]["status"] == "booking"  # the seller may have booked it
