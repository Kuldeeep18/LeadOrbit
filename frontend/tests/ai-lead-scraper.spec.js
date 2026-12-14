const { test, expect, signedIn } = require('./fixtures');

const LEADS = [
  { id: 1, first_name: 'Alice', last_name: 'Smith', email: 'alice@example.test', phone: '5550001', company: 'Acme', score: 85, global_unsubscribe: false, tags: [] },
];

async function prepareLeadsPage(page) {
  await signedIn(page);
  let leadLoads = 0;
  await page.route('**/api/v1/leads/', async route => {
    if (route.request().method() === 'GET') leadLoads += 1;
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(LEADS) });
  });
  await page.route('**/api/v1/lead-import-jobs/', route =>
    route.fulfill({ status: 200, contentType: 'application/json', body: '[]' })
  );
  await page.route('**/api/v1/tags/', route =>
    route.fulfill({ status: 200, contentType: 'application/json', body: '[]' })
  );
  await page.goto('/leads.html');
  await page.getByRole('button', { name: /generate leads with ai/i }).click();
  await expect(page.locator('#aiScrapeModal')).toBeVisible();
  return () => leadLoads;
}

test.describe('AI Lead Scraper', () => {
  test('starts and polls a scrape with authenticated API requests, then reloads leads on completion', async ({ page }) => {
    const getLeadLoads = await prepareLeadsPage(page);
    let scrapePayload;
    let statusPolls = 0;

    await page.route('**/api/v1/leads/scrape/', async route => {
      expect(route.request().method()).toBe('POST');
      scrapePayload = route.request().postDataJSON();
      await route.fulfill({ status: 202, contentType: 'application/json', body: JSON.stringify({ id: 77 }) });
    });
    await page.route('**/api/v1/leads/scrape/77/status/', async route => {
      statusPolls += 1;
      const job = statusPolls === 1
        ? { status: 'RUNNING', leads_found: 2, progress_message: 'Searching sources...' }
        : { status: 'COMPLETED', leads_found: 3, progress_message: 'Done' };
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(job) });
    });

    await page.locator('#scrape-query').fill('Real estate agents in Delhi');
    await page.locator('#scrape-limit').fill('25');
    await page.locator('#start-scrape-btn').click();

    await expect(page.locator('#scrape-status-text')).toContainText('Completed! 3 new leads added.', { timeout: 7000 });
    expect(scrapePayload).toMatchObject({
      query: 'Real estate agents in Delhi',
      limit: 25,
      sources: ['yellowpages', 'web_search'],
    });
    expect(statusPolls).toBeGreaterThanOrEqual(2);
    await expect.poll(getLeadLoads).toBe(2);
    expect(await page.evaluate(() => localStorage.getItem('access_token'))).toBe('e2e-access-token');
  });

  test('renders untrusted history fields as text and keeps rerun values out of HTML', async ({ page }) => {
    await prepareLeadsPage(page);
    const attack = '<img src=x onerror="window.xssExecuted=true">';
    await page.route('**/api/v1/leads/scrape/history/', route =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify([{
          id: 9, query: attack, status: '<svg onload="window.xssExecuted=true">',
          limit: '50" onclick="window.xssExecuted=true', leads_found: 1,
          created_at: '2026-12-01T10:00:00Z',
        }]),
      })
    );

    await page.locator('#scrape-history-tab').click();
    await expect(page.locator('#scrape-history-list')).toContainText(attack);
    await expect(page.locator('#scrape-history-list img, #scrape-history-list svg')).toHaveCount(0);
    expect(await page.evaluate(() => window.xssExecuted)).toBeUndefined();

    const rerun = page.locator('.rerun-scrape-btn');
    await expect(rerun).toHaveAttribute('data-query', attack);
    await expect(rerun).toHaveAttribute('data-limit', '50" onclick="window.xssExecuted=true');
    await rerun.click();
    await expect(page.locator('#scrape-query')).toHaveValue(attack);
    await expect(page.locator('#scrape-limit')).toHaveValue('50" onclick="window.xssExecuted=true');
    expect(await page.evaluate(() => window.xssExecuted)).toBeUndefined();
  });

  test('shows failed scrape errors as text instead of interpreting HTML', async ({ page }) => {
    await prepareLeadsPage(page);
    const attack = '<img src=x onerror="window.xssExecuted=true">';
    await page.route('**/api/v1/leads/scrape/', route =>
      route.fulfill({ status: 202, contentType: 'application/json', body: JSON.stringify({ id: 88 }) })
    );
    await page.route('**/api/v1/leads/scrape/88/status/', route =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ status: 'FAILED', error_message: attack }),
      })
    );

    await page.locator('#scrape-query').fill('Test query');
    await page.locator('#start-scrape-btn').click();
    await expect(page.locator('#scrape-status-text')).toContainText(`Failed: ${attack}`);
    await expect(page.locator('#scrape-status-text img')).toHaveCount(0);
    expect(await page.evaluate(() => window.xssExecuted)).toBeUndefined();
  });

  test('displays non-OK API errors cleanly', async ({ page }) => {
    await prepareLeadsPage(page);
    const attack = '<img src=x onerror="window.xssExecuted=true">';
    await page.route('**/api/v1/leads/scrape/', route =>
      route.fulfill({
        status: 400,
        contentType: 'application/json',
        body: JSON.stringify({ detail: attack }),
      })
    );

    await page.locator('#scrape-query').fill('Invalid query');
    await page.locator('#start-scrape-btn').click();
    await expect(page.locator('#scrape-status-text')).toHaveText(attack);
    await expect(page.locator('#scrape-status-text img')).toHaveCount(0);
    expect(await page.evaluate(() => window.xssExecuted)).toBeUndefined();
  });
});
