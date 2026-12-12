const { test: base, expect } = require('@playwright/test');
const TOKENS = { access: 'e2e-access-token', refresh: 'e2e-refresh-token' };
const DASHBOARD = {
  total_leads: 12, active_campaigns: 2, emails_sent: 80, opened: 40, replied: 8,
  clicked: 5, bounced: 1, open_rate: 50, reply_rate: 10, click_rate: 6.25, bounce_rate: 1.25,
  time_series: { labels: ['2026-01-01'], sent: [10], opened: [5], replied: [2] },
  campaign_stats: [],
  recent_activity: [{ type: 'lead_active', description: 'alice@example.test joined Spring Outreach', time: '2026-01-01T10:00:00Z' }],
};
/** Seed mock auth tokens in an isolated browser context. */
async function signedIn(page) {
  await page.addInitScript(tokens => {
    // Keep mocked API requests on the test origin so browser CORS behavior
    // cannot interfere with deterministic Playwright route interception.
    localStorage.setItem('api_base_url', `${window.location.origin}/api/v1`);
    localStorage.setItem('access_token', tokens.access);
    localStorage.setItem('refresh_token', tokens.refresh);
  }, TOKENS);
}
/** Clear auth state before login and registration tests. */
async function signedOut(page) {
  await page.addInitScript(() => {
    // addInitScript runs on every navigation. Clear auth only on the first
    // document in this test tab, otherwise dashboard.html immediately loses
    // the tokens saved by login/register before theme-boot.js checks them.
    const initializedKey = '__leadorbit_e2e_auth_initialized';
    if (sessionStorage.getItem(initializedKey) === '1') return;

    localStorage.clear();
    localStorage.setItem('api_base_url', `${window.location.origin}/api/v1`);
    sessionStorage.setItem(initializedKey, '1');
  });
}
const test = base.extend({
  mockApi: async ({ page }, use) => {
    await page.route('**/api/v1/**', route => route.fulfill({
      status: 501, contentType: 'application/json',
      body: JSON.stringify({ detail: 'Unmocked API request in E2E test' }),
    }));
    /** Register a deterministic response; more specific test routes can override it. */
    const mockApi = async (pattern, body, { method, status = 200 } = {}) => {
      await page.route(pattern, route => {
        if (method && route.request().method() !== method) return route.fallback();
        return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
      });
    };
    await use(mockApi);
  },
});
module.exports = { test, expect, DASHBOARD, signedIn, signedOut };
