"""Booking discovery honours SELLER_ENDPOINTS when no agent registry is set.

On main build_default_orchestrator always used the legacy registry at
IAB_SERVER_URL, so a deployment that listed its sellers in SELLER_ENDPOINTS
(as chat, the CLI and run-demo.sh do) discovered no sellers and booked
nothing through the REST/flow path.
"""

import pytest

from ad_buyer.config.settings import Settings
from ad_buyer.orchestration.multi_seller import InventoryRequirements
from ad_buyer.registry import (
    AampRegistryClient,
    RegistryClient,
    StaticSellerRegistry,
    create_booking_registry,
)
from ad_buyer.registry.models import TrustLevel


def _settings(**overrides) -> Settings:
    base = {"seller_endpoints": "", "aamp_registry_url": ""}
    base.update(overrides)
    return Settings(_env_file=None, **base)


class TestCreateBookingRegistry:
    def test_seller_endpoints_give_static_registry(self):
        registry = create_booking_registry(
            _settings(seller_endpoints="http://a.test, http://b.test/")
        )
        assert isinstance(registry, StaticSellerRegistry)
        assert registry.seller_urls == ["http://a.test", "http://b.test"]

    def test_seller_endpoints_win_over_iab_server_url(self):
        # .env.example sets IAB_SERVER_URL, so most deployments have both.
        registry = create_booking_registry(
            _settings(seller_endpoints="http://a.test", iab_server_url="http://registry.test")
        )
        assert isinstance(registry, StaticSellerRegistry)

    def test_aamp_registry_wins_over_seller_endpoints(self):
        registry = create_booking_registry(
            _settings(seller_endpoints="http://a.test", aamp_registry_url="http://aamp.test")
        )
        assert isinstance(registry, AampRegistryClient)

    def test_no_endpoints_keeps_legacy_registry(self):
        registry = create_booking_registry(_settings(iab_server_url="http://registry.test"))
        assert isinstance(registry, RegistryClient)


class TestStaticSellerRegistry:
    @pytest.mark.asyncio
    async def test_returns_every_configured_seller_once(self):
        registry = StaticSellerRegistry(["http://a.test", " http://a.test/ ", "", "http://b.test"])

        cards = await registry.discover_sellers(capabilities_filter=["display"])

        assert [c.url for c in cards] == ["http://a.test", "http://b.test"]
        assert all(c.trust_level == TrustLevel.VERIFIED for c in cards)


class TestBuildDefaultOrchestrator:
    @pytest.mark.asyncio
    async def test_discovers_configured_sellers(self, monkeypatch):
        import importlib

        settings_module = importlib.import_module("ad_buyer.config.settings")
        from ad_buyer.flows.deal_booking_flow import build_default_orchestrator

        monkeypatch.setattr(
            settings_module,
            "get_settings",
            lambda: _settings(seller_endpoints="http://a.test,http://b.test"),
        )

        orchestrator = build_default_orchestrator()
        sellers = await orchestrator.discover_sellers(
            InventoryRequirements(media_type="display", deal_types=["PD"])
        )

        assert [s.url for s in sellers] == ["http://a.test", "http://b.test"]
