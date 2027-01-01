const { test, expect, signedIn } = require('./fixtures');

const FAILED_HEADER_JOB = {
  id: 996,
  filename: 'missing-email.csv',
  total_rows: 0,
  imported_count: 0,
  failed_count: 1,
  error_log: [
    { row: 1, email: '', error: 'Missing required column: email' },
  ],
  created_at: '2026-12-31T18:00:00Z',
};

const PENDING_JOB = {
  id: 997,
  filename: 'queued.csv',
  total_rows: 0,
  imported_count: 0,
  failed_count: 0,
  error_log: [],
  created_at: '2026-12-31T18:05:00Z',
};

const COMPLETED_JOB = {
  id: 997,
  filename: 'queued.csv',
  total_rows: 2,
  imported_count: 2,
  failed_count: 0,
  error_log: [],
  created_at: '2026-12-31T18:05:00Z',
};

async function startCsvImport(page, { jobId = 996, filename = 'missing-email.csv' } = {}) {
  await page.route('**/api/v1/leads/preview_csv/', route =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        headers: ['name'],
        suggestions: [null],
        fields: ['email', 'first_name', 'last_name', 'company', 'linkedin_url', 'phone'],
      }),
    })
  );

  await page.route('**/api/v1/leads/import_csv/', route =>
    route.fulfill({
      status: 202,
      contentType: 'application/json',
      body: JSON.stringify({ job_id: jobId }),
    })
  );

  await page.getByRole('button', { name: /import csv/i }).click();
  await page.locator('#csv-file').setInputFiles({
    name: filename,
    mimeType: 'text/csv',
    buffer: Buffer.from('name\nAlice\n'),
  });
  await page.locator('#upload-btn').click();
  await expect(page.locator('#csv-mapping')).toBeVisible();
  await page.locator('#csv-mapping-rows select').first().selectOption('email');
  await page.locator('#upload-btn').click();
}

test.describe('CSV import job polling', () => {
  test.beforeEach(async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/leads/**', []);
    await mockApi('**/api/v1/tags/**', []);
  });

  test('stops polling immediately when total_rows is 0 and failed_count > 0', async ({ page }) => {
    let statusPolls = 0;
    let historyCalls = 0;

    await page.route('**/api/v1/lead-import-jobs/', route => {
      historyCalls += 1;
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(historyCalls >= 2 ? [FAILED_HEADER_JOB] : []),
      });
    });

    await page.route('**/api/v1/lead-import-jobs/996/', route => {
      statusPolls += 1;
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(FAILED_HEADER_JOB),
      });
    });

    await page.clock.install();
    await page.goto('/leads.html');
    await expect(page.locator('#import-history-body')).toContainText('No CSV imports');
    const historyBeforeImport = historyCalls;

    await startCsvImport(page, { jobId: 996, filename: 'missing-email.csv' });

    const status = page.locator('#import-job-status');
    await expect(status).toContainText('CSV import failed');
    await expect(status).toContainText('Missing required column: email');
    await expect(status).toContainText('0 imported, 1 failed.');
    await expect(status).toHaveClass(/text-danger/);
    await expect(page.locator('#import-history-body')).toContainText('missing-email.csv');
    expect(statusPolls).toBe(1);
    expect(historyCalls).toBeGreaterThan(historyBeforeImport);

    // Advance past multiple poll intervals to verify no repeated polling occurs.
    await page.clock.runFor(9000);
    expect(statusPolls).toBe(1);
  });

  test('safely renders error text as plain text and handles empty error_log', async ({ page }) => {
    await page.route('**/api/v1/lead-import-jobs/', route =>
      route.fulfill({ status: 200, contentType: 'application/json', body: '[]' })
    );

    const xssPayload = '<img src=x onerror="window.__xss=1">';
    await page.route('**/api/v1/lead-import-jobs/996/', route =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          ...FAILED_HEADER_JOB,
          error_log: [{ row: 1, email: '', error: xssPayload }],
        }),
      })
    );

    await page.goto('/leads.html');
    await startCsvImport(page, { jobId: 996, filename: 'missing-email.csv' });

    const status = page.locator('#import-job-status');
    await expect(status).toContainText(xssPayload);
    await expect(status.locator('img')).toHaveCount(0);
    expect(await page.evaluate(() => window.__xss)).toBeUndefined();
  });

  test('continues polling when all counters are zero and completes normally', async ({ page }) => {
    let statusPolls = 0;

    await page.route('**/api/v1/lead-import-jobs/', route =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(statusPolls >= 2 ? [COMPLETED_JOB] : [PENDING_JOB]),
      })
    );

    await page.route('**/api/v1/lead-import-jobs/997/', route => {
      statusPolls += 1;
      const payload = statusPolls === 1 ? PENDING_JOB : COMPLETED_JOB;
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(payload),
      });
    });

    await page.clock.install();
    await page.goto('/leads.html');
    await startCsvImport(page, { jobId: 997, filename: 'queued.csv' });

    const status = page.locator('#import-job-status');
    await expect(status).toContainText('CSV import processing: 0 imported, 0 failed.');
    expect(statusPolls).toBe(1);

    await page.clock.runFor(3000);
    await expect(status).toContainText('CSV import complete: 2 imported, 0 failed (of 2 rows).');
    await expect(status).not.toHaveClass(/text-danger/);
    expect(statusPolls).toBe(2);

    await page.clock.runFor(6000);
    expect(statusPolls).toBe(2);
  });

  test('refreshes import history after immediate failure without extra status polls', async ({ page }) => {
    let statusPolls = 0;
    let historyCalls = 0;
    const failedNoLog = { ...FAILED_HEADER_JOB, error_log: [] };

    await page.route('**/api/v1/lead-import-jobs/', route => {
      historyCalls += 1;
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(statusPolls >= 1 ? [failedNoLog] : []),
      });
    });

    await page.route('**/api/v1/lead-import-jobs/996/', route => {
      statusPolls += 1;
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(failedNoLog),
      });
    });

    await page.clock.install();
    await page.goto('/leads.html');
    await expect(page.locator('#import-history-body')).toContainText('No CSV imports');
    const initialHistoryCalls = historyCalls;

    await startCsvImport(page, { jobId: 996, filename: 'missing-email.csv' });

    const status = page.locator('#import-job-status');
    await expect(status).toHaveText('CSV import failed: 0 imported, 1 failed.');
    await expect(page.locator('#import-history-body')).toContainText('missing-email.csv');
    expect(statusPolls).toBe(1);
    expect(historyCalls).toBeGreaterThanOrEqual(initialHistoryCalls + 2);

    await page.clock.runFor(9000);
    expect(statusPolls).toBe(1);
  });
});
