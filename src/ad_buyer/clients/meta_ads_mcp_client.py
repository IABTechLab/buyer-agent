# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Meta Ads MCP client — calls mcp.facebook.com/ads via MCP Streamable HTTP.

Replaces direct Graph API calls (meta_ads_client.py / meta_ads_api_client.py)
when META_USE_MCP=true. Auth: user access token in Authorization: Bearer header.
All write operations create resources in PAUSED state by default.
"""

import json
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MCP_URL = "https://mcp.facebook.com/ads"
_TOOL_TIMEOUT = 30.0
_INSIGHTS_MAX_PAGES = 5
_DATE_PRESETS = frozenset(
    {
        "today",
        "yesterday",
        "this_month",
        "last_month",
        "this_quarter",
        "maximum",
        "data_maximum",
        "last_3d",
        "last_7d",
        "last_14d",
        "last_28d",
        "last_30d",
        "last_90d",
        "last_week_mon_sun",
        "last_week_sun_sat",
        "last_quarter",
        "last_year",
        "this_week_mon_today",
        "this_week_sun_today",
        "this_year",
    }
)
_INSIGHTS_METRICS = ("spend", "impressions", "reach", "frequency", "clicks", "ctr", "cpm")


def _parse_jsonrpc_response(text: str, request_id: Any) -> dict[str, Any]:
    """Return the JSON-RPC response for ``request_id`` from a JSON or SSE body.

    An error with a null id (the server couldn't read the request) is
    returned too. Anything else raises ``MetaAPIError`` naming the ids seen,
    so notifications and other requests' responses are never taken as ours.
    """
    body = text.strip()
    if body.startswith("{"):
        candidates = [body]
    else:
        candidates = []
        for event in body.replace("\r\n", "\n").split("\n\n"):
            data_lines = [
                line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")
            ]
            if data_lines:
                candidates.append("\n".join(data_lines))

    messages = []
    for candidate in candidates:
        try:
            message = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict):
            messages.append(message)

    if not messages:
        raise MetaAPIError(f"Meta MCP returned an unparseable response: {body[:200]!r}")
    for message in messages:
        message_id = message.get("id")
        if (
            not isinstance(message_id, bool)
            and message_id == request_id
            and ("result" in message or "error" in message)
        ):
            return message
    for message in messages:
        if "id" in message and message["id"] is None and "error" in message:
            return message
    seen = [message["id"] for message in messages if "id" in message]
    raise MetaAPIError(
        f"Meta MCP sent no response for request id {request_id!r} "
        f"(ids seen: {seen or 'none'}, {len(messages)} message(s))"
    )


def _normalize_insight_row(row: dict[str, Any], campaign_id: str) -> dict[str, Any]:
    amount_spent = row.get("amount_spent")
    if "spend" not in row and isinstance(amount_spent, dict):
        row["spend"] = amount_spent.get("value")
    for metric in _INSIGHTS_METRICS:
        if row.get(metric) is None:
            row[metric] = 0
    row.setdefault("campaign_name", row.get("name", campaign_id))
    return row


class MetaAuthError(Exception):
    """Raised when the Meta MCP server rejects the access token."""


class MetaAPIError(Exception):
    """Raised when a Meta MCP tool call returns an error."""


class MetaAdsMCPClient:
    """Meta Ads client via Meta's official MCP server (mcp.facebook.com/ads).

    Uses JSON-RPC 2.0 over HTTP POST with a user access token.
    Requires the app to have the 'Create & manage ads with ads MCP server'
    use case enabled and Advanced Access for ads_management.

    Auth: user access token (not system user token) in Authorization: Bearer.
    """

    def __init__(
        self,
        access_token: str,
        ad_account_id: str,
        page_id: str = "",
        mcp_url: str = MCP_URL,
        timeout: float = _TOOL_TIMEOUT,
    ) -> None:
        self._token = access_token
        # Ads MCP tools take the bare numeric account ID, no "act_" prefix.
        self._ad_account_id = ad_account_id.removeprefix("act_")
        self._page_id = page_id
        self._mcp_url = mcp_url
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._tools: dict[str, Any] = {}

    # ── Lifecycle ──────────────────────────────────────────────────────────

    async def __aenter__(self) -> "MetaAdsMCPClient":
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            timeout=self._timeout,
        )
        await self._discover_tools()
        return self

    async def __aexit__(self, *_: Any) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _discover_tools(self) -> None:
        try:
            result = await self._call("tools/list", {})
            tools = result.get("tools", [])
            self._tools = {t["name"]: t for t in tools if "name" in t}
            logger.info("Meta Ads MCP: %d tools discovered", len(self._tools))
        except Exception as exc:
            logger.warning("Meta Ads MCP tool discovery failed: %s", exc)

    # ── Core JSON-RPC caller ───────────────────────────────────────────────

    async def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self._client, "Use async with MetaAdsMCPClient(...) as client"
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "id": 1}
        if params:
            payload["params"] = params

        try:
            resp = await self._client.post(self._mcp_url, json=payload)
        except httpx.TimeoutException as exc:
            raise MetaAPIError(f"Meta MCP request timed out: {exc}") from exc

        if resp.status_code == 401:
            raise MetaAuthError(
                "Meta MCP auth failed — ensure token is a user access token (not system user) "
                "from an app with Advanced Access for ads_management. "
                f"Detail: {resp.text}"
            )
        if resp.status_code >= 400:
            raise MetaAPIError(f"Meta MCP HTTP {resp.status_code}: {resp.text}")

        data = _parse_jsonrpc_response(resp.text, payload["id"])
        if "error" in data:
            err = data["error"]
            raise MetaAPIError(f"Meta MCP error {err.get('code')}: {err.get('message')}")
        return data.get("result", data)

    async def _call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        result = await self._call("tools/call", {"name": tool_name, "arguments": arguments})
        # MCP tools/call returns content array
        content = result.get("content", [])
        if result.get("isError"):
            message = " ".join(
                item.get("text", "") for item in content if item.get("type") == "text"
            )
            raise MetaAPIError(f"{tool_name}: {message or result}")
        for item in content:
            if item.get("type") == "text":
                try:
                    return json.loads(item["text"])
                except (json.JSONDecodeError, KeyError):
                    return item.get("text", result)
        return result

    # ── Campaign ──────────────────────────────────────────────────────────

    async def create_campaign(
        self,
        name: str,
        objective: str,
        daily_budget_cents: int,
    ) -> dict[str, Any]:
        """Create a campaign in PAUSED state. objective must be an ODAX value."""
        return await self._create_paused(
            "ads_create_campaign",
            {
                "ad_account_id": self._ad_account_id,
                "campaign_name": name,
                "objective": objective,
                "buying_type": "AUCTION",
                "campaign_daily_budget": daily_budget_cents,
            },
            entity_type="campaign",
            id_key="campaign_id",
        )

    def _accepts(self, tool_name: str, param: str) -> bool:
        schema = (self._tools.get(tool_name) or {}).get("inputSchema") or {}
        return param in (schema.get("properties") or {})

    async def _create_paused(
        self, tool_name: str, arguments: dict[str, Any], entity_type: str, id_key: str
    ) -> Any:
        """Create an entity and make sure it is PAUSED, never relying on Meta's default.

        ``status: PAUSED`` is sent when the tool's schema takes a status. The
        entity is paused right after create when it wasn't sent, or when the
        response reports another status. If that pause fails, the entity is
        deleted and ``MetaAPIError`` is raised; the message says whether the
        delete worked, and a failed delete is logged.
        """
        sent_status = self._accepts(tool_name, "status")
        if sent_status:
            arguments = {**arguments, "status": "PAUSED"}
        created = await self._call_tool(tool_name, arguments)
        if not isinstance(created, dict):
            return created
        entity_id = created.get(id_key) or created.get("id")
        status = created.get("status")
        if not entity_id or status == "PAUSED" or (sent_status and status is None):
            return created
        try:
            await self._update_entity_status(entity_id, entity_type, "PAUSED")
        except Exception as exc:
            try:
                await self._update_entity_status(entity_id, entity_type, "DELETED")
                outcome = "deleted it"
            except Exception:
                logger.exception("Could not delete unpaused Meta %s %s", entity_type, entity_id)
                outcome = "could not delete it"
            raise MetaAPIError(
                f"{tool_name}: created {entity_type} {entity_id} but could not pause it "
                f"({exc}); {outcome}"
            ) from exc
        return {**created, "status": "PAUSED"}

    async def _update_entity_status(
        self, entity_id: str, entity_type: str, status: str
    ) -> dict[str, Any]:
        """Update a campaign/ad_set/ad's status: ACTIVE | PAUSED | DELETED.

        Raises ``MetaAPIError`` when Meta answers ``success: false``.
        """
        arguments: dict[str, Any] = {
            "ad_account_id": self._ad_account_id,
            "entity_id": entity_id,
            "entity_type": entity_type,
        }
        if status == "ACTIVE":
            tool_name = "ads_activate_entity"
        else:
            tool_name = "ads_update_entity"
            arguments["fields"] = json.dumps({"status": status})
        result = await self._call_tool(tool_name, arguments)
        if isinstance(result, dict) and result.get("success") is False:
            raise MetaAPIError(f"{tool_name}: {result}")
        return result

    async def update_campaign(self, campaign_id: str, status: str) -> dict[str, Any]:
        """Update campaign status: ACTIVE | PAUSED | DELETED."""
        return await self._update_entity_status(campaign_id, "campaign", status)

    async def list_campaigns(self) -> list[dict[str, Any]]:
        """List campaigns for the ad account. Not implemented -- no MCP tool for this exists."""
        raise MetaAPIError(
            "list_campaigns() has no supported Meta Ads MCP tool — "
            "use MetaAdsAPIClient for campaign listing via Graph API"
        )

    async def pause(self, campaign_id: str) -> dict[str, Any]:
        return await self.update_campaign(campaign_id, "PAUSED")

    async def activate(self, campaign_id: str) -> dict[str, Any]:
        return await self.update_campaign(campaign_id, "ACTIVE")

    async def delete(self, campaign_id: str) -> dict[str, Any]:
        return await self.update_campaign(campaign_id, "DELETED")

    # ── Ad Set ────────────────────────────────────────────────────────────

    async def create_adset(
        self,
        campaign_id: str,
        name: str,
        optimization_goal: str,
        billing_event: str,
        targeting_countries: list[str],
    ) -> dict[str, Any]:
        """Create an ad set under a campaign in PAUSED state.

        create_campaign() always creates CBO (campaign-budget-optimized)
        campaigns, which reject bid_amount/bid_strategy on the ad set --
        confirmed live: Meta returns a VALIDATION error otherwise.
        """
        targeting = {
            "age_min": 18,
            "age_max": 65,
            "geo_locations": {"countries": targeting_countries},
            "publisher_platforms": ["facebook", "instagram"],
        }
        return await self._create_paused(
            "ads_create_ad_set",
            {
                "ad_account_id": self._ad_account_id,
                "campaign_id": campaign_id,
                "ad_set_name": name,
                "optimization_goal": optimization_goal,
                "billing_event": billing_event,
                "targeting": json.dumps(targeting),
            },
            entity_type="ad_set",
            id_key="ad_set_id",
        )

    # ── Creative ──────────────────────────────────────────────────────────

    async def create_creative(
        self,
        name: str,
        body: str,
        title: str,
        link_url: str,
        call_to_action: str = "LEARN_MORE",
        image_path: str | None = None,
    ) -> dict[str, Any]:
        """Create an ad creative."""
        args: dict[str, Any] = {
            "ad_account_id": self._ad_account_id,
            "name": name,
            "message": body,
            "headline": title,
            "link_url": link_url,
            "call_to_action_type": call_to_action,
        }
        if self._page_id:
            args["page_id"] = self._page_id
        if image_path:
            args["image_url"] = image_path
        return await self._call_tool("ads_create_creative", args)

    # ── Ad ────────────────────────────────────────────────────────────────

    async def create_ad(self, adset_id: str, name: str, creative_id: str) -> dict[str, Any]:
        """Create an ad linking a creative to an ad set."""
        return await self._call_tool(
            "ads_create_ad",
            {
                "ad_account_id": self._ad_account_id,
                "ad_set_id": adset_id,
                "ad_name": name,
                "creative": json.dumps({"creative_id": creative_id}),
            },
        )

    async def update_ad(self, ad_id: str, status: str) -> dict[str, Any]:
        return await self._update_entity_status(ad_id, "ad", status)

    # ── Insights ──────────────────────────────────────────────────────────

    async def get_insights(
        self,
        campaign_id: str,
        date_preset: str = "last_30d",
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Get performance metrics for a campaign via ads_get_ad_entities."""
        if date_preset not in _DATE_PRESETS:
            raise MetaAPIError(f"invalid date_preset {date_preset!r}")
        args: dict[str, Any] = {
            "ad_account_id": self._ad_account_id,
            "level": "campaign",
            "object_ids": [campaign_id],
            "fields": fields
            or [
                "name",
                "amount_spent",
                "impressions",
                "reach",
                "frequency",
                "clicks",
                "ctr",
                "cpm",
            ],
            "date_preset": date_preset,
        }

        rows: list[dict[str, Any]] = []
        for _ in range(_INSIGHTS_MAX_PAGES):
            result = await self._call_tool("ads_get_ad_entities", args)
            if not isinstance(result, dict):
                raise MetaAPIError(f"ads_get_ad_entities: {result}")
            entities = result.get("ad_entities", [])
            if isinstance(entities, str):
                entities = json.loads(entities)
            rows.extend(_normalize_insight_row(row, campaign_id) for row in entities)
            cursor = (result.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
            args = {**args, "cursor": cursor}
        return rows

    # ── Reach Estimate ────────────────────────────────────────────────────

    async def get_reach_estimate(
        self,
        targeting: dict[str, Any],
        daily_budget: float,
        optimize_for: str = "REACH",
    ) -> dict[str, Any]:
        """Estimate reach for a targeting + daily budget. Not implemented -- no MCP tool exists."""
        raise MetaAPIError(
            "get_reach_estimate() has no supported Meta Ads MCP tool — "
            "use MetaAdsAPIClient for reach estimates via Graph API"
        )

    # ── Tools list ────────────────────────────────────────────────────────

    @property
    def available_tools(self) -> list[str]:
        return list(self._tools.keys())
