# Database Schema

Primary datastore is PostgreSQL. Models live in `backend/tenants/models.py`, `backend/users/models.py`, `backend/leads/models.py` and `backend/campaigns/models.py`. This page describes the models as they exist in the code; the last check was against commit `1f00a4b`.

## Base classes

### `TenantModel`

The abstract base for everything that belongs to one organization:

- `id`: UUID (PK, generated in Python)
- `organization`: FK to `Organization` (`CASCADE`)
- `created_at`: TIMESTAMP (set on insert)
- `updated_at`: TIMESTAMP (set on save)
- default manager: `TenantManager`

`Organization` itself and the two per-mailbox/per-campaign send counters are the exceptions; they are marked below.

`TenantManager` scopes queries to the active organization, with a deliberate fallback: inside a tenant request with no resolved tenant it returns no rows, but outside a tenant request, as in background workers and management commands, it returns rows for every organization unless you filter explicitly. Two models opt out of it entirely: `User` uses `UserManager` (a `BaseUserManager`) and `OrganizationInvite` uses a plain `models.Manager`, so neither is filtered for you and any query on them must filter by `organization` explicitly.

## Tenancy

### `Organization` (not tenant-scoped)

- `id`: UUID (PK)
- `name`: VARCHAR(255)
- `billing_plan`: VARCHAR(50), default `FREE`
- `created_at`: TIMESTAMP
- `gemini_api_key`: encrypted text, optional
- `enable_ai_personalization`: BOOLEAN, default true
- `global_daily_send_limit`: positive integer, default 1000, required
- `webhook_url`: URL, default empty
- `webhook_secret`: encrypted text, default empty
- `custom_tracking_domain`: VARCHAR(253), nullable, UNIQUE; `save()` strips it, drops a trailing dot, lowercases it and stores an empty value as NULL. Any change to a different value, including clearing it, sets `custom_tracking_domain_verified` to false and `custom_tracking_domain_verified_at` to NULL, and that happens even on a partial save, because `save()` adds both fields to `update_fields` when it clears them
- `custom_tracking_domain_verified`: BOOLEAN, default false
- `custom_tracking_domain_verified_at`: TIMESTAMP, nullable

## Users

### `User` (`AbstractBaseUser` + `PermissionsMixin` + `TenantModel`)

- `email`: VARCHAR(254) (`EmailField`), UNIQUE
- `role`: VARCHAR(20), default `MEMBER`
- `is_active`, `is_staff`: BOOLEAN
- `is_email_verified`: BOOLEAN, default false
- `deletion_scheduled_at`: TIMESTAMP, nullable
- plus the password and last-login fields inherited from `AbstractBaseUser`

`role` accepts `ADMIN`, `MANAGER`, `MEMBER` and the legacy `USER`. New accounts default to `MEMBER`; `USER` exists only so rows written before the rename still read back.

### `OrganizationInvite`

- `email`: VARCHAR(254) (`EmailField`)
- `role`: VARCHAR(20), one of the first three roles above (`ADMIN`, `MANAGER`, `MEMBER`)
- `created_by`: FK to `User`, nullable
- `expires_at`: TIMESTAMP
- `accepted_at`: TIMESTAMP, nullable

## Leads

### `Lead`

- `email`: VARCHAR(254) (`EmailField`)
- `first_name`, `last_name`: VARCHAR(100), nullable
- `company`: VARCHAR(255), nullable
- `phone`: VARCHAR(50), nullable
- `linkedin_url`: VARCHAR(255), nullable
- `custom_data`: JSONB, default `{}`
- `custom_variables`: JSONB, default `{}`
- `global_unsubscribe`: BOOLEAN, default false
- `score`: INTEGER, default 0
- *Constraint: UNIQUE (`organization`, `email`)*

`clean()` and `save()` trim the string fields and capitalise names that are entirely lowercase, so merge tags read `Hi John` while `McDonald` keeps its casing.

### `Tag`

- `name`: VARCHAR(50)
- `color`: VARCHAR(7) hex, default `#6366f1`
- *Constraint: UNIQUE (`organization`, `name`)*

### `LeadTag`

- `lead`: FK to `Lead` (`CASCADE`)
- `tag`: FK to `Tag` (`CASCADE`)
- *Constraint: UNIQUE (`lead`, `tag`)*

A lead's tags are the `LeadTag` rows pointing at it; there is no tag name on `Lead` itself.

### `LeadImportJob`

- `filename`: VARCHAR(255)
- `total_rows`, `imported_count`, `failed_count`: INTEGER, default 0
- `error_log`: JSONB, default `[]`
- ordered newest first

### `LeadScrapeJob`

- `query`: VARCHAR(255)
- `limit`: INTEGER, default 50
- `sources`: JSONB, default `[]`
- `status`: VARCHAR(20), default `PENDING`
- `leads_found`: INTEGER, default 0
- `progress_message`: VARCHAR(255), default empty
- `error_message`: TEXT, nullable
- `started_at`, `completed_at`: TIMESTAMP, nullable

### `BlockedDomain`

- `domain`: VARCHAR(255)
- *Constraint: UNIQUE (`organization`, `domain`)*, ordered by domain

The domain is normalised and validated in `clean()` and `save()`.

## Sending accounts and campaigns

### `ConnectedEmailAccount`

- `email_address`: VARCHAR(254) (`EmailField`)
- `provider`: VARCHAR(20), default `GOOGLE`
- `connected_by`: FK to `User`, nullable
- `access_token`: encrypted text
- `refresh_token`: encrypted text, nullable
- `token_expiry`: TIMESTAMP, nullable
- `oauth_health_status`: VARCHAR(20), default `UNKNOWN`
- `oauth_health_notified_at`: TIMESTAMP, nullable
- SMTP: `smtp_host`, `smtp_port`, `smtp_username`, `smtp_password` (encrypted), `smtp_use_tls` (default true), `smtp_use_ssl` (default false)
- IMAP: `imap_host`, `imap_port`, `imap_username`, `imap_password` (encrypted), `imap_use_ssl` (default true)
- warm-up: `warmup_enabled` (default false), `warmup_start_date`, `warmup_day` (default 0)
- `daily_send_limit`: positive integer, nullable
- *Constraint: UNIQUE on `lower(email_address)` + `organization` + `connected_by` + `provider`, applied only to rows with `provider = 'CUSTOM'`*, so the same user cannot attach the same custom SMTP/IMAP mailbox twice

### `Campaign`

- `name`: VARCHAR(255)
- `status`: VARCHAR(20), default `DRAFT` (`DRAFT`, `ACTIVE`, `PAUSED`, `COMPLETED`)
- `settings`: JSONB, default `{}`
- `connected_account`: FK to `ConnectedEmailAccount` (`SET_NULL`), nullable
- `sender_disconnected`: BOOLEAN, not editable, so a disconnected sender is distinguishable from an optional one
- `last_sent_at`: TIMESTAMP, nullable
- counters: `leads_count`, `sent_count`, `open_count`, `reply_count`, `clicked_count`, `bounced_count`

### `SequenceStep`

- `campaign`: FK to `Campaign` (`CASCADE`)
- `step_order`: INTEGER
- `channel_type`: VARCHAR(20), one of `EMAIL`, `SMS`, `CALL`, `WHATSAPP`, `LINKEDIN`, `WAIT`, `MANUAL`, `CONDITION_OPEN`, `CONDITION_REPLY`, `CONDITION_CLICK`
- `delay_minutes`: INTEGER, default 0
- `template_subject`, `template_body`: TEXT, nullable

The `CONDITION_*` steps branch on lead behaviour rather than sending anything: `CONDITION_OPEN` and `CONDITION_CLICK` advance only while the campaign and lead are active and subscribed.

### `EmailTemplate`

- `name`: VARCHAR(255)
- `subject`, `body`: TEXT
- `category`: VARCHAR(50), default `general`
- `usage_count`: INTEGER, default 0

### `CampaignLead`

- `campaign`: FK to `Campaign` (`CASCADE`)
- `lead`: FK to `Lead` (`CASCADE`)
- `current_step`: FK to `SequenceStep` (`SET_NULL`), nullable
- `status`: VARCHAR(20), default `ENROLLED` (`ENROLLED`, `ACTIVE`, `PAUSED`, `REPLIED`, `BOUNCED`, `SKIPPED`, `FINISHED`)
- `next_execution_time`: TIMESTAMP, nullable
- sending claim: `sending_claimed_at`, `sending_claim_token`
- messages: `last_sent_message_id`, `sent_message_ids` (JSONB), `processed_reply_ids` (JSONB), `reply_processing_claim` (JSONB), `pending_reply_queue` (JSONB)
- thread: `gmail_thread_id`, `gmail_references` (JSONB), `gmail_thread_subject`
- activity: `last_opened_at`, `last_clicked_at`, `last_replied_at`, `last_human_reply_at`
- out-of-office: `ooo_resume_at`: TIMESTAMP, nullable
- bounce: `bounce_type` VARCHAR(32), `bounce_code` VARCHAR(64), `bounce_reason` TEXT, all nullable
- `reply_classification`: VARCHAR(20), nullable (`INTERESTED`, `NOT_INTERESTED`, `UNSUBSCRIBE`, `MEETING_BOOKED`, `OTHER`)
- *Constraint: UNIQUE (`campaign`, `lead`)*, plus an index on (`status`, `next_execution_time`) for the sending worker

`last_human_reply_at` is set only for human replies, so reply counts survive an out-of-office resume.

## Send-limit counters

### `DailySendCount` (tenant-scoped)

- `date`: DATE
- `count`: positive integer, default 0
- *Constraint: UNIQUE (`organization`, `date`)*

Total emails sent by an organization on a day, across all campaigns.

### `MailboxDailySendCount` (not tenant-scoped)

- `mailbox`: FK to `ConnectedEmailAccount` (`CASCADE`)
- `date`: DATE
- `count`: positive integer, default 0
- *Constraint: UNIQUE (`mailbox`, `date`)*

### `CampaignDailySendCount` (not tenant-scoped)

- `campaign`: FK to `Campaign` (`CASCADE`)
- `date`: DATE
- `count`: positive integer, default 0
- *Constraint: UNIQUE (`campaign`, `date`)*

## Not in the schema

`LeadNote`, `Message` and `MessageEvent` are not models in this codebase and are not created by any migration. There is also no `TeamInvitation` model: organization invites live in `OrganizationInvite`. Message history is tracked through the `CampaignLead` message and thread fields plus the send counters above, not through a separate message table.
