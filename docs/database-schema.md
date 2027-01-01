# Database Schema

Primary datastore is PostgreSQL in production; local development can use SQLite
(`backend/db.sqlite3`). UUID primary keys are generated with `uuid.uuid4`.

`TenantModel` is an abstract base model shared by tenant-scoped tables. It
provides `id` (UUID PK), `organization` (FK to `Organization`, `ON DELETE
CASCADE`), `created_at` (`auto_now_add`), and `updated_at` (`auto_now`). Its
`TenantManager` filters querysets to the current tenant inside tenant requests
and raises `ValueError` on `save()` if neither `organization` nor a tenant
context is available. Exceptions to tenant isolation are noted below.

The tables below reflect the live Django models in `tenants`, `users`, `leads`,
and `campaigns`.

## `tenants`

### `Organization` (`models.Model`)
- `id`: UUID (PK)
- `name`: VARCHAR(255)
- `billing_plan`: VARCHAR(50), default `'FREE'`
- `created_at`: TIMESTAMP (`auto_now_add`)
- `gemini_api_key`: encrypted text, nullable/blank
- `enable_ai_personalization`: BOOLEAN, default `True`
- `global_daily_send_limit`: PositiveInteger, default `1000` (max emails per day across all campaigns)
- `webhook_url`: URL, blank, default `''`
- `webhook_secret`: encrypted text, blank, default `''`
- `custom_tracking_domain`: VARCHAR(253), unique, nullable/blank; normalized on save (trimmed, trailing dot removed, lowercased)
- `custom_tracking_domain_verified`: BOOLEAN, default `False`
- `custom_tracking_domain_verified_at`: TIMESTAMP, nullable/blank

Changing or clearing `custom_tracking_domain` resets
`custom_tracking_domain_verified` to `False` and
`custom_tracking_domain_verified_at` to `None`.

## `users`

### `User` (`AbstractBaseUser`, `PermissionsMixin`, `TenantModel`)
- Inherits `id`, `organization` (FK), `created_at`, `updated_at`.
- `email`: EmailField (UNIQUE); `USERNAME_FIELD = 'email'`, `REQUIRED_FIELDS = ['organization']`.
- `role`: VARCHAR(20), choices `ADMIN`, `MANAGER`, `MEMBER` (default), plus legacy `USER` retained for existing rows.
- `is_active`: BOOLEAN, default `True`
- `is_staff`: BOOLEAN, default `False`
- `is_email_verified`: BOOLEAN, default `False`
- `deletion_scheduled_at`: TIMESTAMP, nullable/blank
- Inherits password hashing and permission fields from Django's auth mixins.

### `OrganizationInvite` (`TenantModel`)
- Single-use invitation; the signed link itself is never stored.
- `email`: EmailField
- `role`: VARCHAR(20), choices from `User.ROLE_CHOICES[:3]` (`ADMIN`, `MANAGER`, `MEMBER`)
- `created_by`: FK to `User`, `ON DELETE SET_NULL`, nullable, `related_name='sent_team_invites'`
- `expires_at`: TIMESTAMP
- `accepted_at`: TIMESTAMP, nullable/blank
- Uses plain `models.Manager()` (not `TenantManager`) because acceptance is unauthenticated and resolves both signed IDs explicitly.

## `leads`

### `Lead` (`TenantModel`)
- `id`: UUID (PK)
- `email`: EmailField
- `first_name`: VARCHAR(100), nullable/blank
- `last_name`: VARCHAR(100), nullable/blank
- `company`: VARCHAR(255), nullable/blank
- `phone`: VARCHAR(50), nullable/blank
- `linkedin_url`: URLField(max_length=255), nullable/blank
- `custom_data`: JSONB (PostgreSQL) / JSON (SQLite), default `dict`
- `custom_variables`: JSON, default `dict`
- `global_unsubscribe`: BOOLEAN, default `False`
- `score`: INTEGER, default `0`
- *Constraint:* `UNIQUE (organization, email)` (`unique_together`)
- On save, string fields are trimmed and all-lowercase first/last names are capitalized.

### `Tag` (`TenantModel`)
- `id`: UUID (PK)
- `name`: VARCHAR(50)
- `color`: VARCHAR(7), default `'#6366f1'` (hex badge color)
- *Constraint:* `UNIQUE (organization, name)` (`unique_together`)

### `LeadTag` (`TenantModel`)
- Explicit join model linking `Lead` and `Tag` (no auto-generated `Lead_LeadTag` M2M table).
- `id`: UUID (PK)
- `lead`: FK to `Lead`, `ON DELETE CASCADE`, `related_name='lead_tags'`
- `tag`: FK to `Tag`, `ON DELETE CASCADE`, `related_name='tagged_leads'`
- *Constraint:* `UNIQUE (lead, tag)` (`unique_together`)

### `BlockedDomain` (`TenantModel`)
- `domain`: VARCHAR(255), normalized/validated on save (scheme, path, port, credentials stripped, lowercased)
- *Constraint:* `UNIQUE (organization, domain)` (`unique_together`)
- *Ordering:* `['domain']`

### `LeadImportJob` (`TenantModel`)
- `filename`: VARCHAR(255)
- `total_rows`: INTEGER, default `0`
- `imported_count`: INTEGER, default `0`
- `failed_count`: INTEGER, default `0`
- `error_log`: JSON, default `list`
- *Ordering:* `['-created_at']`

### `LeadScrapeJob` (`TenantModel`)
- `id`: UUID (PK)
- `query`: VARCHAR(255)
- `limit`: INTEGER, default `50`
- `sources`: JSON, default `list`
- `status`: VARCHAR(20), choices `PENDING` (default), `RUNNING`, `COMPLETED`, `FAILED`
- `leads_found`: INTEGER, default `0`
- `progress_message`: VARCHAR(255), blank, default `''`
- `error_message`: TEXT, nullable/blank
- `started_at`, `completed_at`: TIMESTAMP, nullable/blank
- *Ordering:* `['-created_at']`

## `campaigns`

### `ConnectedEmailAccount` (`TenantModel`)
- `id`: UUID (PK)
- `email_address`: EmailField
- `provider`: VARCHAR(20), choices `GOOGLE` (default), `MICROSOFT`, `CUSTOM`
- `connected_by`: FK to `User`, `ON DELETE SET_NULL`, nullable/blank, `related_name='connected_email_accounts'`
- `access_token`: encrypted text, blank, default `''`
- `refresh_token`: encrypted text, nullable/blank
- `token_expiry`: TIMESTAMP, nullable/blank
- `oauth_health_status`: VARCHAR(20), default `'UNKNOWN'`
- `oauth_health_notified_at`: TIMESTAMP, nullable/blank
- `smtp_host`: VARCHAR(255), nullable/blank; `smtp_port`: PositiveInteger, nullable/blank
- `smtp_username`: VARCHAR(255), nullable/blank; `smtp_password`: encrypted text, nullable/blank
- `smtp_use_tls`: BOOLEAN, default `True`; `smtp_use_ssl`: BOOLEAN, default `False`
- `imap_host`: VARCHAR(255), nullable/blank; `imap_port`: PositiveInteger, nullable/blank
- `imap_username`: VARCHAR(255), nullable/blank; `imap_password`: encrypted text, nullable/blank
- `imap_use_ssl`: BOOLEAN, default `True`
- `warmup_enabled`: BOOLEAN, default `False`
- `warmup_start_date`: DATE, nullable/blank
- `warmup_day`: PositiveSmallInteger, default `0`
- `daily_send_limit`: PositiveInteger, nullable/blank
- *Constraint:* partial unique constraint `uniq_custom_connected_account_per_user_email` on `(Lower('email_address'), 'organization', 'connected_by', 'provider')` where `provider = 'CUSTOM'`.

### `Campaign` (`TenantModel`)
- `id`: UUID (PK)
- `name`: VARCHAR(255)
- `status`: VARCHAR(20), choices `DRAFT` (default), `ACTIVE`, `PAUSED`, `COMPLETED`
- `settings`: JSON, default `dict` (e.g., sending window schedule)
- `connected_account`: FK to `ConnectedEmailAccount`, `ON DELETE SET_NULL`, nullable/blank, `related_name='campaigns'`
- `last_sent_at`: TIMESTAMP, nullable/blank
- Cached counters (INTEGER, default `0`): `leads_count`, `sent_count`, `open_count`, `reply_count`, `clicked_count`, `bounced_count`

### `SequenceStep` (`TenantModel`)
- `id`: UUID (PK)
- `campaign`: FK to `Campaign`, `ON DELETE CASCADE`, `related_name='steps'`
- `step_order`: INTEGER
- `channel_type`: VARCHAR(20), choices:
  `EMAIL`, `SMS`, `CALL`, `WHATSAPP`, `LINKEDIN`, `WAIT`, `MANUAL`,
  `CONDITION_OPEN`, `CONDITION_CLICK`, `CONDITION_REPLY`
- `delay_minutes`: INTEGER, default `0` (delay from previous step)
- `template_subject`: TEXT, nullable/blank
- `template_body`: TEXT, nullable/blank
- *Ordering:* `['step_order']`

### `EmailTemplate` (`TenantModel`)
- `name`: VARCHAR(255)
- `subject`: TEXT
- `body`: TEXT
- `category`: VARCHAR(50), blank, default `'general'`
- `usage_count`: INTEGER, default `0`

### `CampaignLead` (`TenantModel`, state machine)
- `id`: UUID (PK)
- `campaign`: FK to `Campaign`, `ON DELETE CASCADE`, `related_name='enrolled_leads'`
- `lead`: FK to `Lead`, `ON DELETE CASCADE`, `related_name='campaigns'`
- `current_step`: FK to `SequenceStep`, `ON DELETE SET_NULL`, nullable/blank
- `status`: VARCHAR(20), choices `ENROLLED` (default), `ACTIVE`, `PAUSED`, `REPLIED`, `BOUNCED`, `SKIPPED`, `FINISHED`
- `next_execution_time`: TIMESTAMP, nullable/blank; indexed with `status` for scheduler scans
- `sending_claimed_at`: TIMESTAMP, nullable/blank; `sending_claim_token`: VARCHAR(64), nullable/blank
- `last_sent_message_id`: VARCHAR(255), nullable/blank; `sent_message_ids`: JSON, default `list`
- `processed_reply_ids`: JSON, default `list`; `reply_processing_claim`: JSON, default `dict`
- `pending_reply_queue`: JSON, default `list`
- `gmail_thread_id`: VARCHAR(255), blank, default `''`; `gmail_references`: JSON, default `list`
- `gmail_thread_subject`: TEXT, blank, default `''`
- `last_opened_at`, `last_clicked_at`, `last_replied_at`, `ooo_resume_at`: TIMESTAMP, nullable/blank
- `bounce_type`: VARCHAR(32), nullable/blank; `bounce_code`: VARCHAR(64), nullable/blank
- `bounce_reason`: TEXT, nullable/blank
- `reply_classification`: VARCHAR(20), nullable/blank, choices `INTERESTED`, `NOT_INTERESTED`, `UNSUBSCRIBE`, `MEETING_BOOKED`, `OTHER`
- *Constraint:* `UNIQUE (campaign, lead)` (`unique_together`)
- *Index:* `(status, next_execution_time)`

### `DailySendCount` (`TenantModel`)
- Organization-wide daily email count (all campaigns combined).
- `date`: DATE
- `count`: PositiveInteger, default `0`
- *Constraint:* `UNIQUE (organization, date)` (`unique_daily_send_count_per_organization`)

### `MailboxDailySendCount` (`models.Model`, no tenant FK)
- Per-mailbox daily email count, scoped through `mailbox.organization`.
- `mailbox`: FK to `ConnectedEmailAccount`, `ON DELETE CASCADE`
- `date`: DATE
- `count`: PositiveInteger, default `0`
- *Constraint:* `UNIQUE (mailbox, date)` (`unique_daily_send_count_per_mailbox`)

### `CampaignDailySendCount` (`models.Model`, no tenant FK)
- Per-campaign daily email count, scoped through `campaign.organization`.
- `campaign`: FK to `Campaign`, `ON DELETE CASCADE`
- `date`: DATE
- `count`: PositiveInteger, default `0`
- *Constraint:* `UNIQUE (campaign, date)` (`unique_daily_send_count_per_campaign`)

## Removed / never-existing tables

The previous version of this document described `LeadNote`, `Message`, and
`MessageEvent`, which do not exist in the Django models. Per-lead and per-step
state is tracked by `CampaignLead` (including `sent_message_ids`,
`processed_reply_ids`, `last_opened_at`, `last_clicked_at`, `last_replied_at`,
and bounce fields), while sending counters live in `DailySendCount`,
`MailboxDailySendCount`, and `CampaignDailySendCount`.
