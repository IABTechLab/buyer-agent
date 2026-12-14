# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""IAB Deals API v1.0 Client.

Async HTTP client for the seller's quote-then-book deal endpoints:

- POST /api/v1/quotes            -- request a non-binding price quote
- GET  /api/v1/quotes/{id}       -- retrieve a quote
- POST /api/v1/deals             -- book a deal from a quote
- GET  /api/v1/deals/{id}        -- retrieve a deal
- POST /api/v1/deals/{id}/makegoods -- request makegood (linear TV)
- POST /api/v1/deals/{id}/cancel    -- request cancellation (linear TV)

Follows the API contract defined in docs/api/deal-creation-api-contract.md.
Uses httpx for async HTTP, with auth header injection, configurable
timeouts, and retry logic for transient server failures (502/503/504).
Optionally persists results to a DealStore when one is attached.
"""

import json
import logging
import sqlite3
from typing import Any
from uuid import uuid4

import httpx

# Shared contract envelopes (iab_agentic_primitives) adopted at the wire edge.
# Internal code keeps using ad_buyer.models; only serialize/deserialize speaks
# the shared schema (EP-12.1).
from iab_agentic_primitives.protocol import DealBookingResponse as WireDealBookingResponse
from iab_agentic_primitives.protocol import QuoteResponse as WireQuoteResponse

from ..models.deals import (
    DealBookingRequest,
    DealResponse,
    QuoteRequest,
    QuoteResponse,
)
from ..models.linear_tv import CancellationRequest, MakegoodRequest
from .contract_mappers import (
    from_wire_deal_booking_response,
    from_wire_quote_response,
    to_wire_deal_booking_request,
    to_wire_quote_request,
)

logger = logging.getLogger(__name__)

# Dedicated logger for booking-time forensic events. Per proposal §5.1 Step 2
# / §6 row 14b, the buyer logs the `audience_plan_id` hash at the moment a
# `DealBookingRequest` carrying an audience plan is sent. The seller logs the
# same hash on its side. Both sides logging the same hash is the forensic
# anchor for any future dispute about what was actually frozen at booking.
booking_logger = logging.getLogger("ad_buyer.audience.booking")

# HTTP status codes that indicate transient failures worth retrying
_RETRYABLE_STATUS_CODES = {502, 503, 504}

# Default configuration
_DEFAULT_TIMEOUT = 30.0
_DEFAULT_MAX_RETRIES = 3

# Wire-format media types for `AudiencePlan`-bearing requests. Per proposal
# §5.6 (locked decision: dual-name "Agentic Audiences (UCP)") and the
# wire-format spec §8 (docs/api/audience_plan_wire_format.md):
#
#   - The legacy UCP carrier remains the primary `Content-Type` the buyer
#     emits during the transition window, for backward compat with sellers
#     that pre-date the rename.
#   - The new IAB Agentic Audiences alias is advertised in `Accept` so
#     compliant sellers know the buyer can read either.
#
# Code-internal naming continues to use `ucp_*` (no rename per §5.6 lock).
_UCP_CONTENT_TYPE = "application/vnd.ucp.embedding+json; v=1"
_AGENTIC_AUDIENCES_CONTENT_TYPE = "application/vnd.iab.agentic-audiences+json; v=1"
_AUDIENCE_PLAN_ACCEPT = f"{_UCP_CONTENT_TYPE}, {_AGENTIC_AUDIENCES_CONTENT_TYPE}"


class DealsClientError(Exception):
    """Error raised by the DealsClient for API or transport failures.

    Attributes:
        status_code: HTTP status code (0 for transport errors like timeout).
        error_code: Machine-readable error code from the seller, if available.
        detail: Human-readable detail message.
        unsupported: When the seller rejects with the structured
            `audience_plan_unsupported` shape (proposal §5.7 layer 3),
            this carries the list of `{"path": ..., "reason": ...}` entries
            so the orchestrator's retry path can run
            `degrade_plan_for_seller` against the precise drops the seller
            asked for. Empty list for any other error.
    """

    def __init__(
        self,
        message: str,
        status_code: int = 0,
        error_code: str = "",
        detail: str = "",
        unsupported: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.detail = detail
        self.unsupported: list[dict[str, Any]] = unsupported or []


# Booking failures after which the seller may still have booked: the request
# was (or may have been) delivered, but no answer came back. A connection
# that was never established (``connect_error``) is not one of them.
_OUTCOME_UNKNOWN_ERROR_CODES = {"timeout", "http_error"}


class DealBookingOutcomeUnknown(DealsClientError):  # noqa: N818 - an outcome, not only an error
    """A booking whose result the buyer never saw: the seller may have booked.

    Raised by ``book_deal`` when every attempt timed out, the connection
    broke after sending, or a gateway answered 502/503/504. The seller
    dedupes on the idempotency key, so re-posting the SAME request with the
    SAME ``idempotency_key`` returns the deal if it was booked, or books it
    now if it wasn't. Re-quoting instead (a new quote and a new key) can
    book a second deal.

    Attributes:
        quote_id: The quote whose booking is unconfirmed.
        idempotency_key: The key the request was sent with.
        booking_request: The request that was sent.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        error_code: str,
        quote_id: str,
        idempotency_key: str,
        booking_request: Any,
    ) -> None:
        super().__init__(message, status_code=status_code, error_code=error_code)
        self.quote_id = quote_id
        self.idempotency_key = idempotency_key
        self.booking_request = booking_request


def _outcome_unknown(exc: DealsClientError) -> bool:
    return exc.error_code in _OUTCOME_UNKNOWN_ERROR_CODES or (
        exc.status_code in _RETRYABLE_STATUS_CODES
    )


def _is_pending_approval(payload: Any) -> bool:
    """True when a booking response is a seller approval hold, not a deal.

    Keyed on the body's ``status`` (a deal is never ``pending_approval``);
    seller-agent sends it with HTTP 202.
    """
    return isinstance(payload, dict) and payload.get("status") == "pending_approval"


class DealBookingPendingApproval(Exception):  # noqa: N818 - an outcome, not an error
    """The seller is holding a booking for operator approval (HTTP 202).

    An approval-gated seller answers ``POST /api/v1/deals`` with HTTP 202
    and ``{"status": "pending_approval", "approval_id": ..., ...}`` instead
    of a deal. No deal exists yet: once the seller's operator decides,
    re-submitting the same ``quote_id`` returns the deal (200/201) or a
    409 rejection.

    This is deliberately NOT a ``DealsClientError`` subclass, so the
    booking wrappers' ``except DealsClientError`` retry paths let it pass
    through untouched.

    Attributes:
        quote_id: The quote whose booking is held.
        approval_id: The seller's approval request id.
        message: The seller's human-readable message.
        body: The full 202 response body.
        booking_request: The booking request the seller is holding. The
            seller's approval covers its terms (audience plan included), so
            a re-submission must send exactly this request.
        degradation_log: Audience-plan degradation that produced
            ``booking_request``'s plan, filled in by the orchestrator's
            booking wrappers (empty when the plan went out as briefed).
    """

    def __init__(
        self,
        *,
        quote_id: str,
        approval_id: str,
        message: str,
        body: dict[str, Any],
        booking_request: Any = None,
    ):
        super().__init__(message or f"Booking of quote {quote_id} is pending seller approval")
        self.quote_id = quote_id
        self.approval_id = approval_id
        self.message = message
        self.body = body
        self.booking_request = booking_request
        self.degradation_log: list[Any] = []


class DealsClient:
    """Async client for the IAB Deals API v1.0 (quote-then-book flow).

    Args:
        seller_url: Base URL of the seller system (e.g. ``http://seller.example.com``).
        api_key: Optional API key sent via ``X-Api-Key`` header.
        bearer_token: Optional bearer token sent via ``Authorization`` header.
        timeout: Request timeout in seconds.
        max_retries: Maximum retries for transient failures (502/503/504).
        deal_store: Optional DealStore for persisting quotes and deals.
    """

    def __init__(
        self,
        seller_url: str,
        *,
        api_key: str | None = None,
        bearer_token: str | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        max_retries: int = _DEFAULT_MAX_RETRIES,
        deal_store: Any = None,
    ) -> None:
        self.seller_url = seller_url.rstrip("/")
        self._api_key = api_key
        self._bearer_token = bearer_token
        self._timeout = timeout
        self._max_retries = max_retries
        self.deal_store = deal_store

        # Build default headers
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            headers["X-Api-Key"] = api_key
        elif bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"

        self._client = httpx.AsyncClient(
            base_url=self.seller_url,
            headers=headers,
            timeout=timeout,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def request_quote(self, quote_request: QuoteRequest) -> QuoteResponse:
        """Request a non-binding price quote from the seller.

        POST /api/v1/quotes

        Args:
            quote_request: Quote request parameters.

        Returns:
            QuoteResponse from the seller.

        Raises:
            DealsClientError: On HTTP or transport errors.
        """
        # Serialize the outbound request as the shared QuoteRequest envelope:
        # money crosses as the shared Money (micros), and the request carries a
        # required idempotency_key (FD-12). Map back to the internal model at the
        # boundary so callers keep seeing ad_buyer.models types.
        wire_request = to_wire_quote_request(quote_request)
        body = wire_request.model_dump(mode="json", exclude_none=True)
        response = await self._request_with_retry("POST", "/api/v1/quotes", json=body)
        wire_response = WireQuoteResponse.model_validate(response.json())
        result = from_wire_quote_response(wire_response)

        # Persist to DealStore if available
        self._persist_quote(result, quote_request)

        return result

    async def get_quote(self, quote_id: str) -> QuoteResponse:
        """Retrieve a previously issued quote.

        GET /api/v1/quotes/{quote_id}

        Args:
            quote_id: The quote identifier.

        Returns:
            QuoteResponse reflecting current state.

        Raises:
            DealsClientError: On HTTP or transport errors.
        """
        response = await self._request_with_retry("GET", f"/api/v1/quotes/{quote_id}")
        wire_response = WireQuoteResponse.model_validate(response.json())
        return from_wire_quote_response(wire_response)

    async def book_deal(
        self,
        booking_request: DealBookingRequest,
        *,
        idempotency_key: str | None = None,
    ) -> DealResponse:
        """Book a deal from an existing quote.

        POST /api/v1/deals

        When the request carries an ``audience_plan`` (proposal §5.1 Step 1),
        the request goes out with the dual wire-format media types per
        proposal §5.6 + §6 row 14b:

          - ``Content-Type: application/vnd.ucp.embedding+json; v=1``
            (legacy UCP carrier, kept as the emit name for backward compat
            with pre-rename sellers).
          - ``Accept: application/vnd.ucp.embedding+json; v=1,
            application/vnd.iab.agentic-audiences+json; v=1`` -- advertises
            that the buyer can read either name on the seller's response.

        The buyer additionally logs the plan's ``audience_plan_id`` hash at
        INFO via ``ad_buyer.audience.booking``. The seller logs the same
        hash on its side; matching log entries are the forensic anchor for
        post-booking dispute resolution.

        Args:
            booking_request: Deal booking parameters including the quote_id.
            idempotency_key: Key to send with the booking. Reusing a key
                with the same body makes the seller replay the deal it
                booked under that key instead of booking again. Pass the key
                from a ``DealBookingOutcomeUnknown`` to confirm that booking.
                A fresh key is minted when omitted.

        Returns:
            DealResponse with the seller-issued Deal ID.

        Raises:
            DealBookingPendingApproval: The seller is holding the booking
                for operator approval (HTTP 202, ``pending_approval``).
            DealBookingOutcomeUnknown: No answer came back (timeouts,
                broken connection, 502/503/504); the seller may have booked.
            DealsClientError: On other HTTP or transport errors.
        """
        # Serialize the outbound booking as the shared DealBookingRequest
        # envelope (money-mutating commit: carries a required idempotency_key,
        # FD-12). The audience-plan header/logging logic below still reads the
        # internal booking_request so the wire-format carriers are unchanged.
        key = idempotency_key or uuid4().hex
        wire_request = to_wire_deal_booking_request(booking_request, idempotency_key=key)
        body = wire_request.model_dump(mode="json", exclude_none=True)

        # Build per-request headers when the booking carries an audience plan.
        # Otherwise we let the client's default JSON headers ride (which is
        # what every non-audience booking has always done).
        headers: dict[str, str] | None = None
        plan = booking_request.audience_plan
        if plan is not None:
            headers = {
                "Content-Type": _UCP_CONTENT_TYPE,
                "Accept": _AUDIENCE_PLAN_ACCEPT,
            }
            # Log forensic anchor hash (proposal §5.1 Step 2 / row 14b).
            # Use the canonical id if populated; otherwise compute it now.
            plan_id = plan.audience_plan_id or plan.compute_id()
            booking_logger.info(
                "deal_booking audience_plan_id=%s quote_id=%s",
                plan_id,
                booking_request.quote_id,
            )

        kwargs: dict[str, Any] = {"json": body}
        if headers:
            kwargs["headers"] = headers
        try:
            response = await self._request_with_retry("POST", "/api/v1/deals", **kwargs)
        except DealsClientError as exc:
            if not _outcome_unknown(exc):
                raise
            raise DealBookingOutcomeUnknown(
                f"Booking outcome unknown for quote {booking_request.quote_id}: {exc}",
                status_code=exc.status_code,
                error_code=exc.error_code,
                quote_id=booking_request.quote_id,
                idempotency_key=key,
                booking_request=booking_request,
            ) from exc
        payload = response.json()
        if _is_pending_approval(payload):
            raise DealBookingPendingApproval(
                quote_id=str(payload.get("quote_id") or booking_request.quote_id),
                approval_id=str(payload.get("approval_id") or ""),
                message=str(payload.get("message") or ""),
                body=payload,
                booking_request=booking_request,
            )
        wire_response = WireDealBookingResponse.model_validate(payload)
        result = from_wire_deal_booking_response(wire_response)

        # Persist to DealStore if available
        self._persist_deal(result)

        return result

    async def get_deal(self, deal_id: str) -> DealResponse:
        """Retrieve the current state of a deal.

        GET /api/v1/deals/{deal_id}

        Args:
            deal_id: The deal identifier.

        Returns:
            DealResponse reflecting current status.

        Raises:
            DealsClientError: On HTTP or transport errors.
        """
        response = await self._request_with_retry("GET", f"/api/v1/deals/{deal_id}")
        wire_response = WireDealBookingResponse.model_validate(response.json())
        result = from_wire_deal_booking_response(wire_response)

        # Update stored status if DealStore is available
        self._update_stored_deal_status(result)

        return result

    # ------------------------------------------------------------------
    # Linear TV post-booking endpoints
    # ------------------------------------------------------------------

    async def request_makegood(
        self, deal_id: str, makegood_request: MakegoodRequest
    ) -> dict[str, Any]:
        """Request makegood inventory for a linear TV deal.

        POST /api/v1/deals/{deal_id}/makegoods

        Sent when audience delivery falls short of the guaranteed
        GRP level. The seller responds with offered replacement
        inventory.

        Args:
            deal_id: The deal identifier.
            makegood_request: Makegood request parameters.

        Returns:
            Dict with makegood offer details from the seller.

        Raises:
            DealsClientError: On HTTP or transport errors.
        """
        body = makegood_request.model_dump(exclude_none=True)
        response = await self._request_with_retry(
            "POST", f"/api/v1/deals/{deal_id}/makegoods", json=body
        )
        return response.json()

    async def request_cancellation(
        self, deal_id: str, cancellation_request: CancellationRequest
    ) -> dict[str, Any]:
        """Request cancellation of a linear TV deal.

        POST /api/v1/deals/{deal_id}/cancel

        Supports full and partial cancellation with notice period
        awareness. The seller validates against the deal's
        cancellation terms before processing.

        Args:
            deal_id: The deal identifier.
            cancellation_request: Cancellation request parameters.

        Returns:
            Dict with cancellation result from the seller.

        Raises:
            DealsClientError: On HTTP or transport errors (including
                422 if cancellation window has expired).
        """
        body = cancellation_request.model_dump(exclude_none=True)
        response = await self._request_with_retry(
            "POST", f"/api/v1/deals/{deal_id}/cancel", json=body
        )
        return response.json()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def __aenter__(self) -> "DealsClient":
        """Async context manager entry."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Async context manager exit."""
        await self.close()

    # ------------------------------------------------------------------
    # Internal: HTTP with retry
    # ------------------------------------------------------------------

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send an HTTP request with retry logic for transient failures.

        Retries on 502, 503, 504 status codes up to ``_max_retries`` times.
        Client errors (4xx) are NOT retried.

        Args:
            method: HTTP method (GET, POST, etc.).
            path: URL path relative to seller_url.
            **kwargs: Additional arguments passed to httpx (json, params, etc.).

        Returns:
            The successful httpx.Response.

        Raises:
            DealsClientError: On non-retryable errors or when retries are exhausted.
        """
        last_error: DealsClientError | None = None

        for attempt in range(1, self._max_retries + 1):
            try:
                response = await self._client.request(method, path, **kwargs)
            except httpx.TimeoutException as exc:
                last_error = DealsClientError(
                    f"Request timeout after {self._timeout}s: {exc}",
                    status_code=0,
                    error_code="timeout",
                )
                if attempt < self._max_retries:
                    logger.warning(
                        "Timeout on attempt %d/%d for %s %s",
                        attempt,
                        self._max_retries,
                        method,
                        path,
                    )
                    continue
                raise last_error from exc
            except httpx.ConnectError as exc:
                raise DealsClientError(
                    f"Connection error: {exc}",
                    status_code=0,
                    error_code="connect_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise DealsClientError(
                    f"HTTP error: {exc}",
                    status_code=0,
                    error_code="http_error",
                ) from exc

            # Success
            if response.is_success:
                return response

            # Retryable server error
            if response.status_code in _RETRYABLE_STATUS_CODES:
                last_error = self._build_error_from_response(response)
                if attempt < self._max_retries:
                    logger.warning(
                        "Retryable error %d on attempt %d/%d for %s %s",
                        response.status_code,
                        attempt,
                        self._max_retries,
                        method,
                        path,
                    )
                    continue
                raise last_error

            # Non-retryable error (4xx or other 5xx)
            raise self._build_error_from_response(response)

        # Should not reach here, but just in case
        if last_error:
            raise last_error
        raise DealsClientError("Unexpected retry loop exit", status_code=0)

    @staticmethod
    def _build_error_from_response(response: httpx.Response) -> DealsClientError:
        """Extract error details from an HTTP error response.

        Handles two seller error shapes:

        1. Flat: ``{"error": "...", "detail": "..."}`` -- legacy / non-
           HTTPException-wrapped errors. The buyer's pre-existing tests use
           this shape.
        2. FastAPI-wrapped: ``{"detail": {"error": "...", ...}}`` -- emitted
           when the seller raises ``HTTPException(detail=<dict>)``. The
           ``audience_plan_unsupported`` rejection (proposal §5.7 layer 3)
           lives here, with an additional ``unsupported`` list inside the
           wrapped ``detail``.

        Falls back to the raw response text if JSON parsing fails entirely.
        """
        error_code = ""
        detail: str = ""
        unsupported: list[dict[str, Any]] = []
        try:
            data = response.json()
        except (json.JSONDecodeError, ValueError):
            data = None

        if isinstance(data, dict):
            # Try the FastAPI-wrapped shape first: detail is itself a dict.
            inner = data.get("detail")
            if isinstance(inner, dict):
                error_code = str(inner.get("error", "") or "")
                # Surface the inner "message" / "detail" / repr for humans.
                detail = str(inner.get("message") or inner.get("detail") or "")
                raw_unsupported = inner.get("unsupported")
                if isinstance(raw_unsupported, list):
                    unsupported = [u for u in raw_unsupported if isinstance(u, dict)]
            else:
                # Flat shape: {"error": "...", "detail": "..."}
                error_code = str(data.get("error", "") or "")
                detail = str(data.get("detail", "") or "")

        if not detail and not error_code and response.text:
            detail = response.text[:500]

        message = f"Seller API error {response.status_code}"
        if error_code:
            message += f": {error_code}"
        if detail:
            message += f" - {detail}"

        return DealsClientError(
            message=message,
            status_code=response.status_code,
            error_code=error_code,
            detail=detail,
            unsupported=unsupported,
        )

    # ------------------------------------------------------------------
    # Internal: DealStore persistence
    # ------------------------------------------------------------------

    def _persist_quote(self, quote: QuoteResponse, request: QuoteRequest) -> None:
        """Save a quote to the DealStore as a deal record with status 'quoted'.

        Non-fatal: logs errors but does not re-raise.
        """
        if self.deal_store is None:
            return
        try:
            self.deal_store.save_deal(
                seller_url=self.seller_url,
                product_id=quote.product.product_id,
                product_name=quote.product.name,
                deal_type=request.deal_type,
                status="quoted",
                price=quote.pricing.final_cpm if quote.pricing.final_cpm is not None else 0.0,
                original_price=quote.pricing.base_cpm
                if quote.pricing.base_cpm is not None
                else 0.0,  # noqa: E501
                impressions=quote.terms.impressions,
                flight_start=quote.terms.flight_start,
                flight_end=quote.terms.flight_end,
                metadata=json.dumps(
                    {
                        "quote_id": quote.quote_id,
                        "buyer_tier": quote.buyer_tier,
                        "expires_at": quote.expires_at,
                    }
                ),
            )
        except (sqlite3.Error, OSError, ValueError, AttributeError):
            logger.exception("Failed to persist quote %s to DealStore", quote.quote_id)

    def _persist_deal(self, deal: DealResponse) -> None:
        """Save a booked deal to the DealStore with status 'booked'.

        Non-fatal: logs errors but does not re-raise.
        """
        if self.deal_store is None:
            return
        try:
            self.deal_store.save_deal(
                seller_url=self.seller_url,
                seller_deal_id=deal.deal_id,
                product_id=deal.product.product_id,
                product_name=deal.product.name,
                deal_type=deal.deal_type,
                status="booked",
                price=deal.pricing.final_cpm if deal.pricing.final_cpm is not None else 0.0,
                original_price=deal.pricing.base_cpm if deal.pricing.base_cpm is not None else 0.0,
                impressions=deal.terms.impressions,
                flight_start=deal.terms.flight_start,
                flight_end=deal.terms.flight_end,
                metadata=json.dumps(
                    {
                        "quote_id": deal.quote_id,
                        "buyer_tier": deal.buyer_tier,
                        "expires_at": deal.expires_at,
                        "activation_instructions": deal.activation_instructions,
                        "openrtb_params": (
                            deal.openrtb_params.model_dump() if deal.openrtb_params else None
                        ),
                    }
                ),
            )
        except (sqlite3.Error, OSError, ValueError, AttributeError):
            logger.exception("Failed to persist deal %s to DealStore", deal.deal_id)

    def _update_stored_deal_status(self, deal: DealResponse) -> None:
        """Update the status of a stored deal after a GET /deals/{id} call.

        Non-fatal: logs errors but does not re-raise.
        """
        if self.deal_store is None:
            return
        try:
            # Find by seller_deal_id and update status
            existing_deals = self.deal_store.list_deals(seller_url=self.seller_url)
            for stored in existing_deals:
                if stored.get("seller_deal_id") == deal.deal_id:
                    self.deal_store.update_deal_status(
                        stored["id"],
                        deal.status,
                        triggered_by="deals_client",
                        notes=f"Updated from GET /api/v1/deals/{deal.deal_id}",
                    )
                    break
        except (sqlite3.Error, OSError, ValueError, AttributeError):
            logger.exception("Failed to update stored deal status for %s", deal.deal_id)
