# Author: Agent Range
# Donated to IAB Tech Lab

"""Negotiation client for multi-turn buyer-seller negotiation.

Handles HTTP communication with the seller's negotiation endpoints
and drives the negotiation loop using a pluggable NegotiationStrategy.
"""

import logging
from typing import Any

import httpx

from ..clients.contract_mappers import (
    normalize_negotiation_round_response,
    to_wire_negotiation_message,
)
from .models import (
    NegotiationOutcome,
    NegotiationResult,
    NegotiationRound,
    NegotiationSession,
)
from .strategy import NegotiationContext, NegotiationStrategy

logger = logging.getLogger(__name__)

# Canonical shared-contract negotiation endpoint (EP-12.1). The retired
# `/proposals/{id}/counter` route and its bare-`price` payload are replaced by
# the shared NegotiationMessage POSTed here (see iab_agentic_primitives
# .protocol.negotiation — this is the structural fix for the historical 422).
_NEGOTIATION_MESSAGES_PATH = "/api/v1/negotiations/messages"


class NegotiationClient:
    """Client for multi-turn negotiation with ad sellers.

    Supports both manual step-by-step negotiation and fully automatic
    negotiation via the auto_negotiate method. Uses a pluggable
    NegotiationStrategy to decide accept/counter/walk-away.

    Example (auto):
        client = NegotiationClient()
        strategy = SimpleThresholdStrategy(target_cpm=20, max_cpm=30, ...)
        result = await client.auto_negotiate(seller_url, proposal_id, strategy)

    Example (manual):
        session = await client.start_negotiation(seller_url, proposal_id, 20.0, strategy)
        round_result = await client.counter_offer(session, 22.0)
        if round_result.action == "accept":
            await client.accept(session)
    """

    def __init__(
        self,
        timeout: float = 30.0,
        api_key: str | None = None,
    ) -> None:
        """Initialize the negotiation client.

        Args:
            timeout: HTTP request timeout in seconds.
            api_key: Optional API key for authenticated requests.
        """
        self._timeout = timeout
        self._api_key = api_key

    def _build_headers(self) -> dict[str, str]:
        """Build request headers, including auth if configured."""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["X-API-Key"] = self._api_key
        return headers

    async def submit_proposal(
        self,
        seller_url: str,
        *,
        product_id: str,
        deal_type: str,
        price: float,
        impressions: int,
        start_date: str,
        end_date: str,
        buyer_id: str | None = None,
        agency_id: str | None = None,
        advertiser_id: str | None = None,
        agent_url: str | None = None,
        quote_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit a proposal to open a proposal-led negotiation.

        The seller's canonical negotiation surface
        (``POST /api/v1/negotiations/messages``) is proposal-led: it keys
        negotiations by ``proposal_id`` and rejects quote-led opens
        (``quote_led_negotiation`` unsupported). A buyer holding only a
        quote must therefore first submit a proposal via the seller's
        ``POST /proposals`` and negotiate against the returned
        ``proposal_id``.

        The response is the seller's ``ProposalResponse`` dict:
        ``proposal_id``, ``recommendation`` (accept/counter/reject),
        ``status``, and optional ``counter_terms`` carrying the seller's
        round-1 counter (``proposed_price``, ``negotiation_id``, ...).

        Args:
            seller_url: Base URL of the seller API.
            product_id: Seller product the proposal is for.
            deal_type: Deal type (PG, PD, PA).
            price: The buyer's proposed CPM (the opening offer).
            impressions: Desired impression volume.
            start_date: Flight start (ISO date string).
            end_date: Flight end (ISO date string).
            buyer_id / agency_id / advertiser_id / agent_url: Optional
                buyer identity fields per the seller's ProposalRequest.
            quote_id: The quote this proposal is about, when the buyer
                holds one. A seller that indexes accepted proposals by
                quote (seller-agent #199) needs it on the OPENING call: an
                outright accept has no later message to carry it, and
                without it booking that quote strikes the quoted price,
                not the accepted one. Omitted entirely when None; sellers
                that predate the field ignore it.

        Returns:
            The seller's proposal response as a dict.
        """
        url = f"{seller_url}/proposals"
        payload: dict[str, Any] = {
            "product_id": product_id,
            "deal_type": deal_type,
            "price": price,
            "impressions": impressions,
            "start_date": start_date,
            "end_date": end_date,
        }
        if buyer_id is not None:
            payload["buyer_id"] = buyer_id
        if agency_id is not None:
            payload["agency_id"] = agency_id
        if advertiser_id is not None:
            payload["advertiser_id"] = advertiser_id
        if agent_url is not None:
            payload["agent_url"] = agent_url
        if quote_id is not None:
            payload["quote_id"] = quote_id

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, json=payload, headers=self._build_headers())
            response.raise_for_status()
            data: dict[str, Any] = response.json()

        logger.info(
            "Proposal submitted: %s | product=%s | price=$%.2f | recommendation=%s",
            data.get("proposal_id"),
            product_id,
            price,
            data.get("recommendation"),
        )
        return data

    async def start_negotiation(
        self,
        seller_url: str,
        proposal_id: str,
        initial_price: float,
        strategy: NegotiationStrategy,
        negotiation_enabled: bool = True,
        quote_id: str | None = None,
        currency: str = "USD",
    ) -> NegotiationSession:
        """Start a negotiation by sending the first counter-offer.

        Posts to the seller's proposals/{id}/counter endpoint with
        the buyer's initial offer (typically the strategy's target price).

        Args:
            seller_url: Base URL of the seller API.
            proposal_id: The proposal to negotiate.
            initial_price: Our opening offer.
            strategy: The negotiation strategy (stored for reference).
            negotiation_enabled: Whether the seller's package allows
                negotiation.  When False, raises ValueError.
            quote_id: The quote this negotiation concerns, when the buyer
                holds one. Sent on this and every subsequent message of the
                negotiation so the seller can correlate the agreed price to
                the quote that will be booked. Stored on the returned
                session.

        Returns:
            A NegotiationSession tracking the negotiation state.

        Raises:
            ValueError: If negotiation is not enabled on the package.
        """
        if not negotiation_enabled:
            raise ValueError(
                f"Negotiation is not enabled on package for proposal "
                f"{proposal_id}. Book at the listed price instead."
            )

        url = f"{seller_url}{_NEGOTIATION_MESSAGES_PATH}"
        # Opening move: a shared NegotiationMessage with action="counter" and
        # negotiation_id=None (the seller mints the negotiation on open). Money
        # crosses as the shared Money via buyer_price. quote_id rides along
        # when known: the shared model requires AT LEAST one of
        # negotiation_id/proposal_id/quote_id, so sending the quote id
        # alongside proposal_id is valid and leaves the seller's
        # proposal-first key derivation untouched.
        payload = to_wire_negotiation_message(
            action="counter",
            proposal_id=proposal_id,
            quote_id=quote_id,
            buyer_price=initial_price,
            currency=currency,
        ).model_dump(mode="json", exclude_none=True)

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, json=payload, headers=self._build_headers())
            response.raise_for_status()
            data = normalize_negotiation_round_response(response.json())

        session = NegotiationSession(
            proposal_id=proposal_id,
            seller_url=seller_url,
            negotiation_id=data.get("negotiation_id", f"neg-{proposal_id}"),
            current_seller_price=data.get("seller_price", data.get("current_price", 0.0)),
            our_last_offer=initial_price,
            quote_id=quote_id,
            currency=currency,
            rounds=[],
        )

        # Record the first round
        round_result = NegotiationRound(
            round_number=data.get("round_number", 1),
            buyer_price=initial_price,
            seller_price=data.get("seller_price", data.get("current_price", 0.0)),
            action=data.get("action", "counter"),
            rationale=data.get("rationale", ""),
            currency=data.get("currency"),
        )
        session.rounds.append(round_result)

        logger.info(
            "Negotiation started: %s | proposal=%s | our_offer=$%.2f | seller=$%.2f",
            session.negotiation_id,
            proposal_id,
            initial_price,
            session.current_seller_price,
        )
        return session

    async def counter_offer(
        self,
        session: NegotiationSession,
        price: float,
    ) -> NegotiationRound:
        """Send a counter-offer to the seller.

        Args:
            session: Active negotiation session.
            price: Our counter-offer price.

        Returns:
            The seller's response as a NegotiationRound.
        """
        url = f"{session.seller_url}{_NEGOTIATION_MESSAGES_PATH}"
        payload = to_wire_negotiation_message(
            action="counter",
            proposal_id=session.proposal_id,
            negotiation_id=session.negotiation_id,
            quote_id=session.quote_id,
            buyer_price=price,
            currency=session.currency,
        ).model_dump(mode="json", exclude_none=True)

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, json=payload, headers=self._build_headers())
            response.raise_for_status()
            data = normalize_negotiation_round_response(response.json())

        round_result = NegotiationRound(
            round_number=data.get("round_number", len(session.rounds) + 1),
            buyer_price=price,
            seller_price=data.get("seller_price", data.get("current_price", 0.0)),
            action=data.get("action", "counter"),
            rationale=data.get("rationale", ""),
            currency=data.get("currency"),
        )

        # Update session state
        session.current_seller_price = round_result.seller_price
        session.our_last_offer = price
        session.rounds.append(round_result)

        logger.info(
            "Counter-offer round %d: our=$%.2f | seller=$%.2f | action=%s",
            round_result.round_number,
            price,
            round_result.seller_price,
            round_result.action,
        )
        return round_result

    async def accept(self, session: NegotiationSession) -> dict[str, Any]:
        """Accept the seller's current offer.

        Posts acceptance to the seller. The deal price is the seller's
        last stated price.

        Args:
            session: Active negotiation session.

        Returns:
            Seller's confirmation response.
        """
        url = f"{session.seller_url}{_NEGOTIATION_MESSAGES_PATH}"
        # TERMINAL accept: echoes the counterparty's last stated price as
        # buyer_price (optional on accept per the shared contract).
        payload = to_wire_negotiation_message(
            action="accept",
            proposal_id=session.proposal_id,
            negotiation_id=session.negotiation_id,
            quote_id=session.quote_id,
            buyer_price=session.current_seller_price,
            currency=session.currency,
        ).model_dump(mode="json", exclude_none=True)

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, json=payload, headers=self._build_headers())
            response.raise_for_status()
            data = response.json()

        logger.info(
            "Negotiation accepted: %s at $%.2f",
            session.negotiation_id,
            session.current_seller_price,
        )
        return data

    async def decline(self, session: NegotiationSession) -> None:
        """Decline/walk away from the negotiation.

        Args:
            session: Active negotiation session.
        """
        url = f"{session.seller_url}{_NEGOTIATION_MESSAGES_PATH}"
        # TERMINAL walk-away: action="reject" carries no buyer_price (the shared
        # contract forbids a price on reject). The buyer's retired "decline" verb
        # maps onto the shared NegotiationAction.REJECT.
        payload = to_wire_negotiation_message(
            action="reject",
            proposal_id=session.proposal_id,
            negotiation_id=session.negotiation_id,
            quote_id=session.quote_id,
        ).model_dump(mode="json", exclude_none=True)

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, json=payload, headers=self._build_headers())
            response.raise_for_status()

        logger.info("Negotiation declined: %s", session.negotiation_id)

    async def auto_negotiate(
        self,
        seller_url: str,
        proposal_id: str,
        strategy: NegotiationStrategy,
        negotiation_enabled: bool = True,
        quote_id: str | None = None,
    ) -> NegotiationResult:
        """Run a full negotiation loop automatically using the strategy.

        The loop:
        1. Send initial offer (strategy.next_offer with no prior context)
        2. Check seller's response
        3. If strategy.should_accept -> accept and return
        4. If strategy.should_walk_away -> decline and return
        5. Otherwise, compute next_offer and counter
        6. Repeat until resolution

        Args:
            seller_url: Base URL of the seller API.
            proposal_id: The proposal to negotiate.
            strategy: The negotiation strategy to use.
            negotiation_enabled: Whether the seller's package allows
                negotiation.  When False, returns DECLINED immediately.
            quote_id: The quote this negotiation concerns, when the buyer
                holds one; sent on every outbound message of the loop.

        Returns:
            NegotiationResult with the outcome and history.
        """
        # Guard: reject negotiation when the seller has disabled it
        if not negotiation_enabled:
            logger.info(
                "Negotiation not enabled for proposal %s; declining.",
                proposal_id,
            )
            return NegotiationResult(
                proposal_id=proposal_id,
                outcome=NegotiationOutcome.DECLINED,
                final_price=None,
                rounds_count=0,
                rounds=[],
            )

        # Build initial context (no prior rounds)
        initial_context = NegotiationContext(
            rounds_completed=0,
            seller_last_price=0.0,
            our_last_offer=None,
        )
        initial_price = strategy.next_offer(0.0, initial_context)

        # Start the negotiation
        session = await self.start_negotiation(
            seller_url=seller_url,
            proposal_id=proposal_id,
            initial_price=initial_price,
            strategy=strategy,
            quote_id=quote_id,
        )

        # Check if seller already accepted or if we should accept their counter
        last_round = session.rounds[-1]
        if last_round.action == "accept":
            return NegotiationResult(
                proposal_id=proposal_id,
                outcome=NegotiationOutcome.ACCEPTED,
                final_price=last_round.seller_price,
                rounds_count=len(session.rounds),
                rounds=list(session.rounds),
            )

        # Build context after first round
        context = NegotiationContext(
            rounds_completed=len(session.rounds),
            seller_last_price=session.current_seller_price,
            our_last_offer=session.our_last_offer,
        )

        # Check if we should accept the seller's first counter
        if strategy.should_accept(session.current_seller_price, context):
            await self.accept(session)
            return NegotiationResult(
                proposal_id=proposal_id,
                outcome=NegotiationOutcome.ACCEPTED,
                final_price=session.current_seller_price,
                rounds_count=len(session.rounds),
                rounds=list(session.rounds),
            )

        # Negotiation loop
        seller_previous_price = None
        while True:
            # Check walk-away conditions
            walk_context = NegotiationContext(
                rounds_completed=len(session.rounds),
                seller_last_price=session.current_seller_price,
                our_last_offer=session.our_last_offer,
                seller_previous_price=seller_previous_price,
            )

            if strategy.should_walk_away(session.current_seller_price, walk_context):
                await self.decline(session)
                return NegotiationResult(
                    proposal_id=proposal_id,
                    outcome=NegotiationOutcome.WALKED_AWAY,
                    final_price=None,
                    rounds_count=len(session.rounds),
                    rounds=list(session.rounds),
                )

            # Calculate and send next offer
            offer_context = NegotiationContext(
                rounds_completed=len(session.rounds),
                seller_last_price=session.current_seller_price,
                our_last_offer=session.our_last_offer,
                seller_previous_price=seller_previous_price,
            )
            next_price = strategy.next_offer(session.current_seller_price, offer_context)

            # Track previous seller price before getting new response
            seller_previous_price = session.current_seller_price

            round_result = await self.counter_offer(session, next_price)

            # Check if seller accepted
            if round_result.action == "accept":
                return NegotiationResult(
                    proposal_id=proposal_id,
                    outcome=NegotiationOutcome.ACCEPTED,
                    final_price=round_result.seller_price,
                    rounds_count=len(session.rounds),
                    rounds=list(session.rounds),
                )

            # Check if we should accept seller's new counter
            new_context = NegotiationContext(
                rounds_completed=len(session.rounds),
                seller_last_price=session.current_seller_price,
                our_last_offer=session.our_last_offer,
                seller_previous_price=seller_previous_price,
            )
            if strategy.should_accept(session.current_seller_price, new_context):
                await self.accept(session)
                return NegotiationResult(
                    proposal_id=proposal_id,
                    outcome=NegotiationOutcome.ACCEPTED,
                    final_price=session.current_seller_price,
                    rounds_count=len(session.rounds),
                    rounds=list(session.rounds),
                )

            # Check if seller rejected (walk-away from their side)
            if round_result.action == "reject":
                return NegotiationResult(
                    proposal_id=proposal_id,
                    outcome=NegotiationOutcome.WALKED_AWAY,
                    final_price=None,
                    rounds_count=len(session.rounds),
                    rounds=list(session.rounds),
                )
