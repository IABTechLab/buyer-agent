# Meta Ads Integration

The buyer agent integrates with the Meta Marketing API to book and report on social channel campaigns across Facebook and Instagram. This page covers authentication setup, the booking flow, and reporting endpoints.

The buyer agent calls `graph.facebook.com` directly using a system user access token. This is the same endpoint used by the official Meta Marketing API SDKs — no browser OAuth is required.

## Configuration

| Variable | Type | Default | Description |
|---|---|---|---|
| `META_ACCESS_TOKEN` | `str` | `""` | System user access token from Meta Business Manager |
| `META_AD_ACCOUNT_ID` | `str` | `""` | Ad account ID — format `act_XXXXXXXXX` |
| `META_PAGE_ID` | `str` | `""` | Facebook Page ID — required for ad creative creation |
| `META_API_VERSION` | `str` | `v21.0` | Meta Graph API version |

Add these to your `.env` file:

```bash
META_ACCESS_TOKEN=your-system-user-token
META_AD_ACCOUNT_ID=act_XXXXXXXXX
META_PAGE_ID=XXXXXXXXX
META_API_VERSION=v21.0
```

### Generating a System User Token

1. Open **Meta Business Manager → Business Settings → System Users**
2. Create or select a system user
3. Click **Generate Token** → select your app
4. Required scopes: `ads_management`, `ads_read`, `business_management`
5. Assign the system user to your ad account: **Business Settings → System Users → Add Assets → Ad Accounts**

### Installation

```bash
pip install -e ".[meta]"
```

!!! note "Sandbox accounts"
    Meta provides sandbox ad accounts for development. Campaigns created in a sandbox account are API-only and not visible in the Ads Manager UI. They are created in `PAUSED` state and never serve impressions.

---

## Booking Flow

When a booking brief includes `"channels": ["social"]` or `"channels": ["meta"]`, the buyer agent routes through the Meta booking path.

```mermaid
sequenceDiagram
    participant Buyer as Buyer Agent
    participant Meta as graph.facebook.com

    Buyer->>Meta: GET /{account}/reachestimate
    Meta-->>Buyer: Reach + CPM estimates

    Note over Buyer: Awaiting approval

    loop Per placement (Instagram Reels, Facebook Feed, etc.)
        Buyer->>Meta: POST /act_{id}/campaigns
        Meta-->>Buyer: campaign_id (PAUSED)

        Buyer->>Meta: POST /act_{id}/adsets
        Meta-->>Buyer: ad_set_id (PAUSED)
    end
```

### Research Phase

The `SocialCrew` uses `MetaInventoryTool` to call `GET /{account}/reachestimate` and estimate reach and CPM for four placements:

- Instagram Reels
- Facebook Video Feeds
- Instagram Feed
- Facebook Feed

`/reachestimate` returns the total addressable audience for the targeting, not what the budget will deliver, so the tool reports it as **Audience Size** only. Impressions and reach are derived from the budget at a benchmark CPM of $4.00 (frequency 2.5), capped by the audience size; when the audience caps delivery, the estimated cost drops below the budget instead of the CPM falling. If the reach estimate API returns an error, the same budget-based estimate is used without the audience cap.

### Booking Phase

After the user approves recommendations, the buyer agent creates two resources per placement:

| Step | API Call | Status |
|---|---|---|
| 1 | `POST /act_{id}/campaigns` | PAUSED |
| 2 | `POST /act_{id}/adsets` | PAUSED |

On the MCP path (`META_USE_MCP=true`), `ads_create_campaign` and `ads_create_ad_set` are sent `status: PAUSED` when Meta's tool schema takes a status. Otherwise each is paused with `ads_update_entity` right after it is created, unless Meta reports it as `PAUSED` already. If that pause fails, the new campaign or ad set is deleted and the booking fails. If Meta refuses the delete too, the booking error says `could not delete it` and the failure is logged: stop that campaign or ad set in Meta Ads Manager.

!!! note "Creative step"
    Ad creative creation (step 3) requires an uploaded image asset. This step is skipped — campaign and ad set creation is sufficient to confirm booking.

Both paths set a daily budget of the recommendation's cost divided by the days in the brief's flight (30 if the brief has no valid dates), with a minimum of $1.00.

!!! warning "Meta is not sent the flight's end date"
    Campaigns are created paused, with no end date. Once activated they keep spending the daily budget until you pause them or set an end date in Meta Ads Manager.

!!! warning "The budget sits in a different place on the Graph API and MCP paths"
    - `META_USE_MCP=false` (Graph API): the campaign is created without a budget, and the ad set holds the daily budget. No bid cap is set.
    - `META_USE_MCP=true` (Ads MCP): the campaign uses campaign budget optimization (CBO) and holds the daily budget, and the ad set has no budget or bid cap, because CBO campaigns reject ad-set bid fields. The ad-set `optimization_goal` is taken from the goals Meta allows for the campaign objective, falling back to Meta's recommended goal.

    Switching the flag therefore changes how spend is controlled, not just the transport.

### Objective Mapping

| IAB Objective | Meta Objective |
|---|---|
| `brand_awareness`, `reach` | `OUTCOME_AWARENESS` |
| `traffic` | `OUTCOME_TRAFFIC` |
| `conversions` | `OUTCOME_SALES` |
| `video_views` | `OUTCOME_ENGAGEMENT` |
| `lead_generation` | `OUTCOME_LEADS` |

### Budget Allocation

The `PortfolioCrew` LLM allocates budget across channels based on campaign objectives, audience fit, and KPIs. If `channels` is specified in the brief, the LLM is instructed to allocate only to those channels:

```json
{
  "channels": ["branding", "ctv", "social"],
  "budget": 15000
}
```

The LLM will distribute the `$15,000` across `branding`, `ctv`, and `social` based on which best fits the campaign objectives.

### Example Booking Request

```
POST /bookings
Content-Type: application/json
```

```json
{
  "brief": {
    "name": "Summer Campaign 2026",
    "objectives": ["brand_awareness", "reach"],
    "budget": 5000,
    "start_date": "2026-06-01",
    "end_date": "2026-06-30",
    "channels": ["social"],
    "target_audience": {
      "demographics": {"age": "18-45"},
      "interests": ["technology", "gaming"]
    }
  },
  "auto_approve": false
}
```

Poll `GET /bookings/{job_id}` until `status: awaiting_approval`, then approve:

```
POST /bookings/{job_id}/approve-all
```

Booked lines for the social channel will have `booking_status: "paused"`.

---

## Reporting

### List Campaigns

Returns all campaigns in the ad account — no booking job ID required.

```
GET /meta/campaigns?limit=10
```

| Parameter | Type | Default | Description |
|---|---|---|---|
| `limit` | `int` | `10` | Number of campaigns to return |

```json
{
  "ad_account_id": "act_XXXXXXXXX",
  "campaigns": [
    {
      "id": "23856xxxxxxxxx",
      "name": "Summer Campaign 2026 — Instagram Reels",
      "effective_status": "PAUSED",
      "objective": "OUTCOME_AWARENESS",
      "daily_budget": "125000",
      "created_time": "2026-05-11T15:35:59+0530"
    }
  ],
  "count": 10
}
```

### Campaign Report

Returns campaign details combined with delivery insights for one or more campaign IDs.

```
GET /meta/report?campaign_ids=CAMPAIGN_ID_1,CAMPAIGN_ID_2&date_preset=last_30d
```

| Parameter | Type | Default | Description |
|---|---|---|---|
| `campaign_ids` | `string` | required | Comma-separated Meta campaign IDs |
| `date_preset` | `string` | `last_30d` | `last_7d` / `last_14d` / `last_30d` / `last_90d` |

```json
{
  "ad_account_id": "act_XXXXXXXXX",
  "date_preset": "last_30d",
  "campaigns": [
    {
      "campaign_id":   "23856xxxxxxxxx",
      "campaign_name": "Summer Campaign 2026 — Instagram Reels",
      "status":        "PAUSED",
      "objective":     "OUTCOME_AWARENESS",
      "daily_budget":  "125000",
      "created_time":  "2026-05-11T15:35:59+0530",
      "spend":         0.0,
      "impressions":   0,
      "reach":         0,
      "frequency":     0.0,
      "clicks":        0,
      "ctr":           0.0,
      "cpm":           0.0
    }
  ],
  "summary": {
    "total_spend": 0.0,
    "total_impressions": 0,
    "total_clicks": 0,
    "total_reach": 0
  }
}
```

### Job-Scoped Report

To report on all campaigns booked within a specific job:

```
GET /reports/{job_id}?date_range=last_30d
```

The buyer agent automatically identifies Meta campaign IDs from `booked_lines` and pulls insights for each. IAB OpenDirect order IDs in the same job are routed to the seller agent's delivery performance endpoint. See [Bookings API](../api/bookings.md) for details.

!!! tip "Access token security"
    The Meta access token is never exposed in API error responses. It is automatically redacted to `***` before any error message reaches the HTTP response.

---

## Related

- [Seller Agent Integration](seller-agent.md) --- How buyer and seller agents communicate
- [Bookings API](../api/bookings.md) --- Full booking flow reference
- [Configuration Reference](../guides/configuration.md) --- All environment variables
