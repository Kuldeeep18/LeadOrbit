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
    await expect(rerun).not.toHaveAttribute('onclick', /.+/);
    await rerun.click();
    await expect(page.locator('#scrape-query')).toHaveValue(attack);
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

  test('blocks submission and shows inline validation when no source is selected', async ({ page }) => {
    await prepareLeadsPage(page);
    let scrapeRequests = 0;
    await page.route('**/api/v1/leads/scrape/', async route => {
      scrapeRequests += 1;
      await route.fulfill({ status: 202, contentType: 'application/json', body: JSON.stringify({ id: 99 }) });
    });

    await page.locator('#src-yp').uncheck();
    await page.locator('#src-web').uncheck();
    await page.locator('#scrape-query').fill('Dentists in Austin');
    await page.locator('#start-scrape-btn').click();

    await expect(page.locator('#scrape-source-error')).toBeVisible();
    await expect(page.locator('#scrape-source-error')).toContainText('Please select at least one source.');
    expect(scrapeRequests).toBe(0);

    await page.locator('#src-gmaps').check();
    await expect(page.locator('#scrape-source-error')).toBeHidden();
  });

  test('clears active polling and ignores stale responses when modal is closed', async ({ page }) => {
    await prepareLeadsPage(page);
    let statusPolls = 0;
    let releaseFirstPoll;
    const firstPollDeferred = new Promise(resolve => {
      releaseFirstPoll = resolve;
    });

    await page.route('**/api/v1/leads/scrape/', route =>
      route.fulfill({ status: 202, contentType: 'application/json', body: JSON.stringify({ id: 123 }) })
    );
    await page.route('**/api/v1/leads/scrape/123/status/', async route => {
      statusPolls += 1;
      if (statusPolls === 1) {
        await firstPollDeferred;
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ status: 'COMPLETED', leads_found: 99, progress_message: 'Stale done' }),
      });
    });

    await page.locator('#scrape-query').fill('Lawyers in NYC');
    await page.locator('#start-scrape-btn').click();
    await expect.poll(() => statusPolls).toBe(1);

    await page.locator('#aiScrapeModal .btn-close').click();
    await expect(page.locator('#aiScrapeModal')).toBeHidden();

    // Release the in-flight response after the modal has already closed.
    releaseFirstPoll();
    await page.waitForTimeout(300);

    await expect(page.locator('#scrape-status-text')).not.toContainText('99 new leads added');
    expect(statusPolls).toBe(1);
    await expect(page.locator('#start-scrape-btn')).toBeEnabled();
  });
});
