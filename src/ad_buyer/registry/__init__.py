# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Agent registry discovery client for finding seller agents via IAB AAMP."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .aamp_client import AampRegistryClient
from .cache import SellerCache
from .client import RegistryClient
from .models import AgentCapability, AgentCard, AgentTrustInfo, TrustLevel
from .static import StaticSellerRegistry

if TYPE_CHECKING:
    from ..config.settings import Settings


def create_registry_client(settings: Settings) -> AampRegistryClient | RegistryClient:
    """Build the discovery client from settings — config-swap, not code-swap.

    When ``AAMP_REGISTRY_URL`` is configured, discovery goes through the
    real IAB agent registry (``/api/agents``, JWT bearer auth) via the
    shared contract library. Otherwise the legacy in-process/sandbox path
    (``IAB_SERVER_URL``) is used — the default for tests and local dev.
    """
    if settings.aamp_registry_url:
        return AampRegistryClient(
            base_url=settings.aamp_registry_url,
            auth_token=settings.aamp_registry_auth_token or None,
        )
    return RegistryClient(registry_url=settings.iab_server_url)


def create_booking_registry(
    settings: Settings,
) -> AampRegistryClient | RegistryClient | StaticSellerRegistry:
    """Discovery client for booking, honouring ``SELLER_ENDPOINTS``.

    Precedence:

    1. ``AAMP_REGISTRY_URL`` -- the real agent registry.
    2. ``SELLER_ENDPOINTS`` -- a static registry of exactly those sellers,
       so a deployment that lists its sellers books with them without
       running a registry (chat already discovers this way, and settings
       give SELLER_ENDPOINTS precedence over the legacy URL elsewhere).
    3. The legacy registry at ``IAB_SERVER_URL``.
    """
    if not settings.aamp_registry_url:
        endpoints = settings.get_seller_endpoints()
        if endpoints:
            return StaticSellerRegistry(endpoints)
    return create_registry_client(settings)


__all__ = [
    "AampRegistryClient",
    "AgentCapability",
    "AgentCard",
    "AgentTrustInfo",
    "RegistryClient",
    "SellerCache",
    "StaticSellerRegistry",
    "TrustLevel",
    "create_booking_registry",
    "create_registry_client",
]
