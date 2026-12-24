const { test, expect, signedIn } = require('./fixtures');

test.beforeEach(async ({ page, mockApi }) => {
  await signedIn(page);
  await mockApi('**/api/v1/leads/**', []);
  await mockApi('**/api/v1/tags/', []);
  await mockApi('**/api/v1/lead-import-jobs/', []);
});

test('lead ordering survives filtering, CSV export and clearing filters', async ({ page }) => {
  await page.goto('/leads.html');
  await expect(page.locator('#import-history-body')).toContainText('No CSV imports');
  const sort = page.getByLabel('Sort leads by');
  async function checkRequest(action, path, status) {
    const request = page.waitForRequest(req => new URL(req.url()).pathname === '/api/v1/' + path);
    await action();
    const params = new URL((await request).url()).searchParams;
    expect(params.get('ordering')).toBe('-score');
    expect(params.get('status')).toBe(status);
    await expect(page.locator('#leads-table-body')).not.toHaveAttribute('aria-busy', 'true');
  }
  await checkRequest(() => sort.selectOption('-score'), 'leads/', null);
  await page.locator('#filter-toggle-btn').click();
  await page.locator('#status-active').check();
  await checkRequest(() => page.locator('#apply-filters-btn').click(), 'leads/', 'active');
  await checkRequest(() => page.locator('#export-csv-btn').click(), 'leads/export-csv/', 'active');
  await checkRequest(() => page.locator('#clear-filters-btn').click(), 'leads/', null);
});

test('import history recovers from server and network failures', async ({ page }) => {
  let attempts = 0;
  await page.route('**/api/v1/lead-import-jobs/', route => {
    attempts++;
    if (attempts === 1) return route.fulfill({ status: 503 });
    if (attempts === 2) return route.abort();
    return route.fulfill({ json: [] });
  });
  await page.goto('/leads.html');
  const history = page.locator('#import-history-body');
  await expect(history.getByRole('alert')).toContainText('Could not load import history');
  await history.getByRole('button', { name: 'Retry' }).click();
  await history.getByRole('button', { name: 'Retry' }).click();
  await expect(history).toContainText('No CSV imports');
});

test('re-run replaces default sources with only the saved choices', async ({ page, mockApi }) => {
  await mockApi('**/api/v1/leads/scrape/history/', [{
    id: 7, query: 'Bookshops', limit: 25, status: 'COMPLETED',
    sources: ['google_maps', '<img src=x>'],
  }]);
  await page.goto('/leads.html');
  await page.getByRole('button', { name: /generate leads with ai/i }).click();
  await page.locator('#scrape-history-tab').click();
  await page.getByRole('button', { name: 'Re-run' }).click();
  await expect(page.locator('#src-gmaps')).toBeChecked();
  await expect(page.locator('#src-yp')).not.toBeChecked();
  await expect(page.locator('#src-web')).not.toBeChecked();
  await expect(page.locator('#scrape-history-list img')).toHaveCount(0);
});
