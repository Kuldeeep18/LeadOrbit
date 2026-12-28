# API Contracts

The backend uses Django REST Framework and JWT authentication.

## General Principles

- **Base path:** `/api/v1/`
- **Authentication:** `Authorization: Bearer <access-token>`
- **Success responses:** JSON objects or arrays with their normal HTTP status.
- **Error responses:** DRF validation or error objects, commonly
  `{"detail": "Error message"}` or `{"error": "Error message"}`.

## Authentication

### Obtain a token

**`POST /api/v1/token/`**

Request:

```json
{"email": "user@example.com", "password": "password"}
```

Response (`200`):

```json
{"access": "jwt...", "refresh": "jwt..."}
```

### Refresh a token

**`POST /api/v1/token/refresh/`**

Request:

```json
{"refresh": "jwt..."}
```

Response (`200`):

```json
{"access": "jwt..."}
```

The configured refresh endpoint returns only a new access token.

### Register

**`POST /api/v1/auth/register/`**

Request:

```json
{
  "email": "user@example.com",
  "password": "password",
  "organization_name": "Example Org"
}
```

Response (`201`):

```json
{
  "user": {
    "id": "uuid",
    "email": "user@example.com",
    "role": "ADMIN",
    "organization": {
      "id": "uuid",
      "name": "Example Org",
      "billing_plan": "FREE",
      "created_at": "2026-01-01T00:00:00Z",
      "enable_ai_personalization": false,
      "has_gemini_api_key": false,
      "webhook_url": null,
      "has_webhook_secret": false,
      "custom_tracking_domain": null,
      "custom_tracking_domain_verified": false,
      "custom_tracking_domain_verified_at": null,
      "tracking_cname_target": ""
    },
    "is_active": true,
    "is_email_verified": false,
    "deletion_scheduled_at": null
  },
  "refresh": "jwt...",
  "access": "jwt...",
  "verification_email_sent": true
}
```

## Leads

### List leads

**`GET /api/v1/leads/`**

The list endpoint returns a raw JSON array, not a paginated object with
`results`.

Supported query parameters include `status`, `search`, `tags`,
`created_after`, `created_before`, and `ordering`. `status` is `active` or
`unsubscribed`; dates use `YYYY-MM-DD`.

Response (`200`):

```json
[
  {
    "id": "uuid",
    "email": "lead@example.com",
    "first_name": "Ada",
    "last_name": "Lovelace",
    "company": "Example",
    "phone": "+1234567890",
    "linkedin_url": "https://linkedin.example.com/in/ada",
    "custom_data": {},
    "custom_variables": {},
    "global_unsubscribe": false,
    "score": 0,
    "tags": [{"id": "uuid", "name": "Prospect", "color": "#6366f1"}],
    "created_at": "2026-01-01T00:00:00Z"
  }
]
```

### Create a lead

**`POST /api/v1/leads/`**

Request:

```json
{
  "email": "lead@example.com",
  "first_name": "Ada",
  "last_name": "Lovelace",
  "company": "Example",
  "custom_data": {"role": "CEO"},
  "custom_variables": {"region": "EMEA"},
  "tag_ids": ["uuid"]
}
```

Response (`201`): the lead object shown above.

### Import leads from CSV

**`POST /api/v1/leads/import_csv/`**

Send `multipart/form-data` with:

- `file`: CSV file
- `mapping` (optional): JSON object string mapping CSV headers to Lead fields

Example mapping:

```json
{"Email": "email", "First Name": "first_name"}
```

Response (`202`):

```json
{
  "message": "File received. Processing in background.",
  "filename": "leads.csv",
  "job_id": "uuid"
}
```

The import job is available through
`GET /api/v1/lead-import-jobs/{id}/`.

## Campaigns

### List campaigns

**`GET /api/v1/campaigns/`**

Response (`200`): a raw JSON array of campaign objects.

### Create a campaign

**`POST /api/v1/campaigns/`**

Sequence steps are embedded in the campaign payload. They are not created
through a separate `POST /campaigns/{id}/steps/` route.

Request:

```json
{
  "name": "Q3 Outreach",
  "settings": {"schedule": "weekday-morning"},
  "steps": [
    {
      "channel_type": "EMAIL",
      "delay_minutes": 0,
      "template_subject": "Hello {{first_name}}",
      "template_body": "..."
    }
  ],
  "connected_account_id": "uuid"
}
```

Response (`201`):

```json
{
  "id": "uuid",
  "name": "Q3 Outreach",
  "status": "DRAFT",
  "settings": {
    "schedule": "weekday-morning",
    "steps": [
      {
        "channel_type": "EMAIL",
        "delay_minutes": 0,
        "template_subject": "Hello {{first_name}}",
        "template_body": "..."
      }
    ]
  },
  "steps": [
    {
      "id": "uuid",
      "step_order": 1,
      "channel_type": "EMAIL",
      "delay_minutes": 0,
      "template_subject": "Hello {{first_name}}",
      "template_body": "..."
    }
  ],
  "enrolled_count": 0,
  "enrolled_lead_ids": [],
  "sent_count": 0,
  "open_count": 0,
  "reply_count": 0,
  "clicked_count": 0,
  "bounced_count": 0,
  "created_at": "2026-01-01T00:00:00Z",
  "connected_account": {
    "id": "uuid",
    "email": "sender@example.com",
    "provider": "GOOGLE"
  },
  "is_stale": false
}
```

The `connected_account_id` field is write-only and is not returned in the
campaign object.

### Enroll leads

**`POST /api/v1/campaigns/{id}/enroll/`**

Request:

```json
{"lead_ids": ["uuid", "uuid"]}
```

Response (`200`):

```json
{
  "message": "Successfully enrolled 2 leads.",
  "total_enrolled": 2
}
```

## Campaign Analytics

### Campaign metrics

**`GET /api/v1/campaigns/{id}/metrics/`**

Response (`200`):

```json
{
  "campaign_id": "uuid",
  "campaign_name": "Q3 Outreach",
  "total_leads": 500,
  "active": 450,
  "replied": 25,
  "bounced": 5,
  "opened": 200,
  "clicked": 50,
  "engagement_rate": 40.0,
  "conversion_rate": 5.0,
  "click_through_rate": 10.0
}
```

When a campaign has no enrolled leads, the response instead contains only
`total_leads`, `active`, `replied`, `bounced`, `opened`, `clicked`,
`engagement_rate`, `conversion_rate`, and `click_through_rate`, with
`total_leads` and all other values set to `0`.

### Campaign leads

**`GET /api/v1/campaigns/{id}/leads/`**

Query parameters:

- `status`: an implemented campaign-lead status
- `limit`: integer from 1 to 200 (default `50`)
- `offset`: non-negative integer (default `0`)

Response (`200`):

```json
{
  "campaign_id": "uuid",
  "total_leads": 500,
  "offset": 0,
  "limit": 50,
  "leads": [
    {
      "lead_id": "uuid",
      "email": "lead@example.com",
      "status": "ACTIVE",
      "reply_classification": null,
      "current_step": 1,
      "last_sent_message_id": "message-id",
      "last_opened_at": "2026-01-01T00:00:00Z",
      "last_clicked_at": null,
      "last_replied_at": null,
      "next_execution": "2026-01-02T00:00:00Z"
    }
  ]
}
```

### Dashboard analytics

**`GET /api/v1/analytics/dashboard/?days=30`**

`days` is clamped to the range 1 through 365 and defaults to 30.

Response (`200`):

```json
{
  "total_leads": 500,
  "active_campaigns": 3,
  "emails_sent": 450,
  "opened": 200,
  "replied": 25,
  "clicked": 50,
  "bounced": 5,
  "open_rate": 44.4,
  "reply_rate": 5.6,
  "click_rate": 11.1,
  "bounce_rate": 1.1,
  "time_series": {
    "labels": ["2026-01-01"],
    "sent": [10],
    "opened": [5],
    "replied": [1]
  },
  "campaign_stats": [
    {
      "id": "uuid",
      "name": "Q3 Outreach",
      "status": "ACTIVE",
      "enrolled": 500,
      "sent": 450,
      "opened": 200,
      "replied": 25,
      "bounced": 5
    }
  ],
  "recent_activity": [
    {
      "type": "lead_active",
      "description": "lead@example.com — active in Q3 Outreach",
      "time": "2026-01-01T00:00:00Z"
    }
  ]
}
```
