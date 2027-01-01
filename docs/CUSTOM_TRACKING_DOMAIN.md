# Custom Tracking Domain (CNAME Integration)

Organizations can configure a branded subdomain (for example, `track.company.com`) for outgoing email click-tracking links.

## 1. Server Configuration

Set `TRACKING_CNAME_TARGET` in the backend environment to the public LeadOrbit tracking hostname (for example, `track.leadorbit.example.com`).

If `TRACKING_CNAME_TARGET` is not set, CNAME verification fails safely with an actionable configuration error.

Keep `ALLOWED_HOSTS` limited to your own domains (for example, `ALLOWED_HOSTS=api.leadorbit.com`). Customer tracking domains do not need to be added: `CustomDomainMiddleware` accepts a verified domain for the tracking endpoints only. It must stay first in `MIDDLEWARE`, before anything that checks the `Host` header.

## 2. DNS Configuration

1. In your DNS provider, create a **CNAME** record for your chosen subdomain:
   - **Host / Name**: `track` (or your subdomain)
   - **Type**: `CNAME`
   - **Target / Value**: the `TRACKING_CNAME_TARGET` shown in **Settings → Organization → Custom Tracking Domain**
2. An `A` or `AAAA` record cannot substitute for the required `CNAME` record.

## 3. Saving and Verifying in LeadOrbit

1. Go to **Settings → Organization → Custom Tracking Domain**, enter `track.company.com`, and click **Save Changes**.
2. Click **Verify CNAME** (admin-only). LeadOrbit queries DNS for the `CNAME` record and activates the domain only when it matches `TRACKING_CNAME_TARGET`.
3. Changing or clearing the domain automatically resets its verification status.

## 4. CNAME Chains

LeadOrbit queries the `CNAME` record directly for your custom tracking domain and requires it to point directly to `TRACKING_CNAME_TARGET`. Chained CNAMEs (e.g. `track.company.com -> alias.company.com -> target`) are not followed.

## 5. Endpoint Isolation

Verified custom tracking domains are strictly isolated to click-tracking and open-tracking endpoints only:

- Allowed paths: `/api/v1/clicks/track/`, `/api/v1/opens/track/`, and their rewritten aliases (`/track/click`, `/c`, `/track/open`, `/o`). The trailing slash is optional.
- All other paths (such as `/admin/`, `/api/v1/token/`, `/api/v1/auth/register/`, `/api/v1/webhooks/email/`, `/api/v1/unsubscribe/...`, and application API routes) return `404 Not Found` when accessed via a verified custom tracking domain.
- Primary application and API hosts (`request.custom_domain_org is None`) remain unaffected.
- Hosts that are neither in `ALLOWED_HOSTS` nor a verified custom tracking domain, including domains that are saved but not yet verified, receive `400 Bad Request`.

## 6. HTTPS / TLS Certificate Requirements

DNS CNAME verification does **not** provision TLS certificates. Your reverse proxy / edge infrastructure (such as Caddy with on-demand TLS) must be configured to terminate HTTPS for verified customer tracking domains and forward `X-Forwarded-Proto: https` and the original `Host` header.

## 7. Troubleshooting

- **`400 Bad Request` on a tracking link**: Check the domain's status in **Settings → Organization → Custom Tracking Domain** first. If it is not verified, click **Verify CNAME**; changing the domain resets its verification. If it is verified, read the response message: click links also return `400` when the token or destination is missing or invalid, or when the token belongs to another organization.
- **DNS propagation**: New or updated CNAME records may take several minutes to propagate.
- **Proxied DNS (e.g., Cloudflare orange cloud)**: Proxying may flatten the CNAME into an `A` record; set the record to **DNS only** during verification.
