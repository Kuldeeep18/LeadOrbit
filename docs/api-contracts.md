# API contracts

Use the base path `/api/v1/` for all routes below. Send JSON unless a route
specifies multipart form data. For authenticated requests, send
`Authorization: Bearer <access>`. Depending on the endpoint, errors contain
`detail`, `error`, or a mapping of field names to validation messages.

## Accounts and tokens

| Method and path | Request fields | Success response |
| --- | --- | --- |
| `POST auth/register/` | `email`, `password`, `organization_name` | 201 with `user`, `access`, `refresh` and boolean `verification_email_sent` |
| `POST token/` | `email`, `password` | 200 with `access` and `refresh` |
| `POST token/refresh/` | `refresh` | 200 with a new `access` token |

Email verification is required before accessing protected endpoints.
After registration, follow the verification link sent to your email.

- `GET auth/verify-email/{token}/` verifies the email address.
  Invalid or expired tokens return 400.
- If `verification_email_sent` is false or the verification email
  was not received, use `POST auth/resend-verification/` with
  `{"email":"sam@example.org"}`.
- The resend endpoint returns 200 with a generic confirmation
  message. A missing email returns 400.

## Leads and CSV imports

- `GET leads/` returns a JSON array. Use `status=active` or
  `status=unsubscribed`, comma-separated tag IDs in `tags`, or
  `created_after` and `created_before` to narrow the results.
- `POST leads/` accepts a lead such as
  `{"email":"sam@example.org","first_name":"Sam","custom_data":{"role":"CEO"}}`
  and returns the created lead (201).
- `POST leads/import_csv/` accepts multipart form data with a CSV in `file`
  and an optional JSON object encoded as text in `mapping`, for example
  `{"headers":["Work Email"],"fields":["email"]}`.
  The headers must match the CSV headers in order, with one mapping per column.
  Include a header
  and at least one data row. A 202 response confirms receipt, for example
  `{"message":"File received. Processing in background.","filename":"leads.csv","job_id":"<uuid>"}`.
  Poll `GET lead-import-jobs/{job_id}/` for the import result.

## Campaigns and sequences

`GET campaigns/` returns an array of campaigns including `steps`,
`enrolled_count` and delivery counters. Create a campaign with
`POST campaigns/` (201) or update it with `PATCH campaigns/{id}/` (200).
Both return the campaign object. For example, create a one-step campaign with:

```json
{
  "name": "Q3 outreach",
  "settings": {},
  "steps": [
    {
      "channel_type": "EMAIL",
      "delay_minutes": 0,
      "template_subject": "Welcome",
      "template_body": "Hello {{first_name}}"
    }
  ]
}
```

The array determines step order. When replacing a sequence, send the full
list with existing step IDs for retained steps and explicitly set `"id": null`
for newly added steps. Omitting a step ID may reuse an existing step by
position for legacy compatibility. Omit the array to leave the sequence
unchanged. The same rules apply when using `settings.steps`. Read saved IDs
from the top-level `steps` array in the campaign response, not from
`settings.steps`, which may contain the original submitted null IDs. Before
editing or reordering, pair each entry in the unchanged response's
`settings.steps` with the top-level `steps` entry at the same array index.
Copy the saved ID to the corresponding settings entry and keep it with
that step when moving it. Submitted `step_order` values can be stale
because the server assigns saved orders by array position.

- `POST campaigns/{id}/enroll/` accepts `{"lead_ids":["<lead-uuid>"]}`.
  The response has a `message` describing newly enrolled leads and
  `total_enrolled` for the whole campaign.
- `GET campaigns/{id}/leads/` accepts `status`, `limit` (default 50, range
  1–200) and `offset` (default 0). It returns `campaign_id`, `total_leads`,
  `offset`, `limit` and a `leads` array.

## Analytics

`GET campaigns/{id}/metrics/` returns flat counts and percentages. An empty
campaign returns:

```json
{
  "total_leads": 0, "active": 0, "replied": 0, "bounced": 0,
  "opened": 0, "clicked": 0, "engagement_rate": 0,
  "conversion_rate": 0, "click_through_rate": 0
}
```

Nonempty results also include `campaign_id` and `campaign_name`.
`GET analytics/dashboard/?days=30` returns organization totals and rates,
`time_series` (labels, sent, opened and replied arrays), `campaign_stats`
and `recent_activity`.
