# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Static seller registry backed by the operator's SELLER_ENDPOINTS."""

from __future__ import annotations

from .models import AgentCard, TrustLevel


class StaticSellerRegistry:
    """Discovery over a fixed list of seller URLs.

    Used when the operator configures ``SELLER_ENDPOINTS`` and no agent
    registry: every configured seller is returned (the operator chose them,
    so they are treated as verified), and the orchestrator's own exclusion,
    SGP and quoting stages decide what is booked.
    """

    def __init__(self, seller_urls: list[str]):
        seen: set[str] = set()
        self._urls: list[str] = []
        for url in seller_urls:
            normalized = url.strip().rstrip("/")
            if normalized and normalized not in seen:
                seen.add(normalized)
                self._urls.append(normalized)

    @property
    def seller_urls(self) -> list[str]:
        return list(self._urls)

    async def discover_sellers(
        self, capabilities_filter: list[str] | None = None
    ) -> list[AgentCard]:
        """Return every configured seller; capabilities are not declared statically."""
        return [
            AgentCard(agent_id=url, name=url, url=url, trust_level=TrustLevel.VERIFIED)
            for url in self._urls
        ]
