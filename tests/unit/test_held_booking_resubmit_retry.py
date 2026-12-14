"""Re-submitting a held booking is safe to repeat (buyer-agent#160 review).

A re-submit that times out after the seller booked, or two re-submits at
once, must never record the seller's live deal as rejected or failed.
Every re-submit of one held booking carries the same idempotency key, so
the seller replays the deal it booked; a ``quote_already_booked`` the
replay can't resolve keeps the booking held for reconciliation.
"""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from ad_buyer.booking.quote_normalizer import QuoteNormalizer
from ad_buyer.clients.deals_client import DealsClient
from ad_buyer.orchestration.multi_seller import MultiSellerOrchestrator
from ad_buyer.services import booking_service

SELLER = "http://seller.example.com"


class GatedSeller:
    """POST /api/v1/deals like an approval-gated seller (seller-agent#156).

    Holds (202) until approved; a held answer is never recorded under the
    idempotency key. Once booked, a replay of the booking key returns the
    deal and any other key gets 409 ``quote_already_booked``.
    """

    def __init__(self) -> None:
        self.approved = False
        self.deal_id: str | None = None
        self.booked_under: str | None = None
        self.bookings = 0
        self.keys_seen: list[str] = []
        self.timeouts_left = 0  # time out after booking, like a slow response

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        key = body["idempotency_key"]
        self.keys_seen.append(key)
        if self.deal_id and key != self.booked_under:
            return httpx.Response(
                409,
                json={"detail": {"error": "quote_already_booked", "message": "booked"}},
            )
        if not self.deal_id:
            if not self.approved:
                return httpx.Response(
                    202,
                    json={
                        "status": "pending_approval",
                        "quote_id": body["quote_id"],
                        "approval_id": "apr-1",
                        "message": "held",
                    },
                )
            self.bookings += 1
            self.deal_id, self.booked_under = f"DEMO-{self.bookings}", key
        if self.timeouts_left > 0:
            self.timeouts_left -= 1
            raise httpx.ReadTimeout("seller slow", request=request)
        return httpx.Response(
            201,
            json={
                "deal": {
                    "deal_id": self.deal_id,
                    "deal_type": "PD",
                    "status": "proposed",
                    "quote_id": body["quote_id"],
                    "product": {"product_id": "prod-1", "name": "Display"},
                    "pricing": {
                        "pricing_type": "fixed",
                        "base_cpm": {"amount_micros": 10_000_000, "currency": "USD"},
                        "final_cpm": {"amount_micros": 10_000_000, "currency": "USD"},
                        "pricing_model": "cpm",
                    },
                    "terms": {"impressions": 100_000, "guaranteed": False},
                }
            },
        )

    def client(self) -> DealsClient:
        c = DealsClient(seller_url=SELLER, timeout=1.0, max_retries=3)
        c._client = httpx.AsyncClient(base_url=SELLER, transport=httpx.MockTransport(self.handler))
        return c


@pytest.fixture
def seller():
    return GatedSeller()


@pytest.fixture
def orchestrator(seller):
    bus = AsyncMock()
    bus.publish = AsyncMock()
    return MultiSellerOrchestrator(
        registry_client=AsyncMock(),
        deals_client_factory=lambda url, **kw: seller.client(),
        event_bus=bus,
        quote_normalizer=QuoteNormalizer(),
        quote_timeout=5.0,
    )


def _held() -> dict:
    return {
        "quote_id": "qt-held",
        "approval_id": "apr-1",
        "seller_id": "seller-a",
        "seller_url": SELLER,
        "reserved_spend": 0.0,
        "message": "held",
        "booking_request": {"quote_id": "qt-held"},
    }


@pytest.mark.asyncio
class TestResubmitIsSafeToRepeat:
    async def test_timeout_after_booking_then_resubmit_records_that_deal(
        self, seller, orchestrator
    ):
        entry = _held()
        seller.approved = True
        seller.timeouts_left = 3  # every try of the first re-submit loses the answer

        first = await orchestrator.resubmit_pending_booking(entry)
        second = await orchestrator.resubmit_pending_booking(entry)

        assert first["status"] == "error"
        assert second["status"] == "booked"
        assert second["deal"].deal_id == "DEMO-1"
        assert seller.bookings == 1

    async def test_every_resubmit_of_one_hold_uses_one_key(self, seller, orchestrator):
        entry = _held()
        assert (await orchestrator.resubmit_pending_booking(entry))["status"] == "pending"
        seller.approved = True
        assert (await orchestrator.resubmit_pending_booking(entry))["status"] == "booked"
        assert (await orchestrator.resubmit_pending_booking(entry))["status"] == "booked"
        assert len(set(seller.keys_seen)) == 1
        assert seller.bookings == 1

    async def test_concurrent_resubmits_both_see_the_one_deal(self, seller, orchestrator):
        entry = _held()
        seller.approved = True
        a, b = await asyncio.gather(
            orchestrator.resubmit_pending_booking(entry),
            orchestrator.resubmit_pending_booking(entry),
        )
        assert (a["status"], b["status"]) == ("booked", "booked")
        assert a["deal"].deal_id == b["deal"].deal_id == "DEMO-1"
        assert seller.bookings == 1

    async def test_already_booked_under_another_key_is_not_a_rejection(self, seller, orchestrator):
        # Booked by something this entry has no key for (e.g. an entry
        # stored before this change, re-submitted from another copy).
        seller.deal_id, seller.booked_under = "DEMO-9", "someone-else"

        out = await orchestrator.resubmit_pending_booking(_held())

        assert out["status"] == "already_booked"
        assert out["error_code"] == "quote_already_booked"


class TestBeginResubmit:
    def _job(self, **extra):
        return {
            "status": "pending_seller_approval",
            "seller_pending_approvals": [{"quote_id": "q"}],
            "_flow": object(),
            **extra,
        }

    def test_claims_the_job(self):
        job = self._job()
        assert booking_service.begin_resubmit(job) is None
        assert job["status"] == booking_service.RESUBMITTING

    def test_second_claim_is_409(self):
        job = self._job()
        booking_service.begin_resubmit(job)
        assert booking_service.begin_resubmit(job)[0] == 409

    def test_nothing_held_is_400(self):
        assert booking_service.begin_resubmit(self._job(seller_pending_approvals=[]))[0] == 400

    def test_missing_flow_is_500(self):
        assert booking_service.begin_resubmit(self._job(_flow=None))[0] == 500

    @pytest.mark.asyncio
    async def test_a_crash_releases_the_claim(self):
        class Flow:
            def resubmit_seller_approvals(self):
                raise RuntimeError("seller down")

        job = self._job(_flow=Flow())
        booking_service.begin_resubmit(job)
        # Same policy as an approval that raises: recorded, job failed and
        # retryable, the claim released, the held bookings kept.
        response = await booking_service.resubmit("j", job, persist=lambda *_: None)
        assert response == {"status": "failed", "job_status": "failed", "error": "seller down"}
        assert job["status"] == "failed"
        assert job["errors"] == ["Re-submit failed: seller down"]
        assert job["seller_pending_approvals"] == [{"quote_id": "q"}]
        assert booking_service.begin_resubmit(job) is None
