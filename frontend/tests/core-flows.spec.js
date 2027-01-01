
const { test, expect, DASHBOARD, signedIn, signedOut } = require('./fixtures');

const CAMPAIGNS = [
  { id: 11, name: 'Spring Outreach', status: 'ACTIVE', enrolled_count: 5, steps: [{ type: 'EMAIL' }] },
  { id: 12, name: 'Winter Follow-up', status: 'DRAFT', enrolled_count: 2, steps: [{ type: 'WAIT' }] },
  { id: 13, name: 'Paused Renewal', status: 'PAUSED', enrolled_count: 1, steps: [] },
];

const LEADS = [
  { id: 1, first_name: 'Alice', last_name: 'Smith', email: 'alice@example.test', phone: '5550001', company: 'Acme', score: 85, global_unsubscribe: false, tags: [] },
  { id: 2, first_name: 'Bob', last_name: 'Jones', email: 'bob@example.test', phone: '5550002', company: 'Beta', score: 60, global_unsubscribe: true, tags: [] },
];

const PROFILE = {
  id: 7,
  email: 'owner@example.test',
  role: 'ADMIN',
  organization: {
    id: 3,
    name: 'Example Workspace',
    enable_ai_personalization: true,
    has_gemini_api_key: false,
  },
};

test.describe('1. Login', () => {
  test.beforeEach(async ({ page }) => signedOut(page));

  test('valid credentials store tokens and redirect to dashboard', async ({ page }) => {
    // Use one explicit API router for the complete login -> dashboard transition.
    // This avoids overlapping route handlers masking an auth response with the
    // fixture's catch-all 501 response.
    await page.route('**/api/v1/**', async route => {
      const { pathname } = new URL(route.request().url());
      const method = route.request().method();

      if (pathname.endsWith('/token/') && method === 'POST') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ access: 'signed-in', refresh: 'refresh-token' }),
        });
      }

      if (pathname.endsWith('/auth/me/')) {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(PROFILE),
        });
      }

      if (pathname.endsWith('/token/refresh/') && method === 'POST') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ access: 'signed-in-refreshed', refresh: 'refresh-token' }),
        });
      }

      if (pathname.endsWith('/analytics/dashboard/')) {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(DASHBOARD),
        });
      }

      return route.fulfill({
        status: 501,
        contentType: 'application/json',
        body: JSON.stringify({ detail: `Unexpected E2E API request: ${method} ${pathname}` }),
      });
    });

    await page.goto('/login.html');
    await page.locator('#floatingInput').fill('owner@example.test');
    await page.locator('#floatingPassword').fill('TestPassword123!');
    await page.getByRole('button', { name: /sign in/i }).click();

    await expect(page).toHaveURL(/dashboard\.html$/);
    await expect.poll(() => page.evaluate(() => localStorage.getItem('access_token'))).toBe('signed-in');
    await expect(page.locator('#total-leads-count')).toHaveText('12');
  });

  test('invalid credentials show an error without redirect', async ({ page, mockApi }) => {
    await mockApi('**/api/v1/token/', { detail: 'Invalid credentials' }, {
      method: 'POST',
      status: 401,
    });

    await page.goto('/login.html');
    await page.locator('#floatingInput').fill('wrong@example.test');
    await page.locator('#floatingPassword').fill('wrong-password');
    await page.getByRole('button', { name: /sign in/i }).click();

    const errorBox = page.locator('#loginError');

    await expect(errorBox).toBeVisible();
    await expect(errorBox).toContainText('Invalid credentials');
    await expect(page).toHaveURL(/login\.html$/);
    await expect(page.locator('#floatingInput')).toHaveValue('wrong@example.test');
    await expect(page.getByRole('button', { name: /sign in/i })).toBeEnabled();
  });
});

test.describe('2. Registration', () => {
  test.beforeEach(async ({ page }) => signedOut(page));

  test('registration sends account details and redirects on success', async ({ page, mockApi }) => {
    let payload;

    await page.route('**/api/v1/auth/register/', async route => {
      payload = route.request().postDataJSON();
      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({ access: 'registered', refresh: 'refresh' }),
      });
    });

    await mockApi('**/api/v1/analytics/dashboard/', DASHBOARD);
    await mockApi('**/api/v1/auth/me/', PROFILE);

    await page.goto('/register.html');
    await page.locator('#firstName').fill('Taylor');
    await page.locator('#lastName').fill('Example');
    await page.locator('#emailAddress').fill('taylor@example.test');
    await page.locator('#password').fill('TestPassword123!');
    await page.getByRole('button', { name: /create account|sign up|register/i }).click();

    await expect(page).toHaveURL(/dashboard\.html$/);

    expect(payload).toMatchObject({
      first_name: 'Taylor',
      last_name: 'Example',
      email: 'taylor@example.test',
      organization_name: "Taylor's Organization",
    });
  });

  test('registration fields are present and required', async ({ page }) => {
    await page.goto('/register.html');

    for (const id of ['#firstName', '#lastName', '#emailAddress', '#password']) {
      await expect(page.locator(id)).toBeVisible();
      await expect(page.locator(id)).toHaveAttribute('required', '');
    }
  });
});

test.describe('3. Dashboard', () => {
  test.beforeEach(async ({ page }) => signedIn(page));

  test.beforeEach(async ({ page, mockApi }) => {
    await mockApi('**/api/v1/analytics/dashboard/', DASHBOARD);
    await mockApi('**/api/v1/auth/me/', PROFILE);
  });

  test('KPI cards and recent activity render', async ({ page }) => {
    await page.goto('/dashboard.html');
    await expect(page.locator('#total-leads-count')).toHaveText('12');
    await expect(page.locator('#active-campaigns-count')).toHaveText('2');
    await expect(page.locator('#emails-sent-count')).toHaveText('80');
    await expect(page.locator('#reply-rate')).toContainText('10');
    await expect(page.locator('#activity-list')).toContainText(DASHBOARD.recent_activity[0].description);
    await expect(page.locator('#activity-list')).not.toContainText('Workspace active');
  });

  test('performance chart canvas is present', async ({ page }) => {
    await page.goto('/dashboard.html');
    await expect(page.locator('#dashboard-chart')).toBeAttached();
  });
});

test.describe('4. Campaigns list', () => {
  test.beforeEach(async ({ page }) => signedIn(page));
  test.beforeEach(async ({ mockApi }) => mockApi('**/api/v1/campaigns/', CAMPAIGNS));

  test('campaign cards and KPI counts render', async ({ page }) => {
    await page.goto('/campaigns.html');
    await expect(page.locator('#campaigns-grid')).toContainText('Spring Outreach');
    await expect(page.locator('#stat-total')).toHaveText('3');
    await expect(page.locator('#stat-active')).toHaveText('1');
  });

  test('search and status filter narrow the campaign list', async ({ page }) => {
    await page.goto('/campaigns.html');
    await page.locator('#campaign-search').fill('Winter');
    await expect(page.locator('#campaigns-grid')).toContainText('Winter Follow-up');
    await expect(page.locator('#campaigns-grid')).not.toContainText('Spring Outreach');

    await page.locator('#campaign-search').fill('');
    await page.locator('.filter-chip[data-filter="PAUSED"]').click();
    await expect(page.locator('#campaigns-grid')).toContainText('Paused Renewal');
    await expect(page.locator('#campaigns-grid')).not.toContainText('Spring Outreach');
  });
  test('CALL step preview displays Phone Call label', async ({ page }) => {
    await page.route('**/api/v1/campaigns/', route => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify([
        {
          id: 14,
          name: 'Call Campaign',
          status: 'ACTIVE',
          enrolled_count: 1,
          steps: [{ type: 'CALL' }],
        },
      ]),
    }));

    await page.goto('/campaigns.html');
    await expect(page.locator('#campaigns-grid')).toContainText('Phone Call');
    await expect(page.locator('#campaigns-grid')).not.toContainText('CALL');
  });
  test('filtered empty state can clear search and filters', async ({ page }) => {
    await page.goto('/campaigns.html');

    await page.locator('.filter-chip[data-filter="PAUSED"]').click();

    await page.locator('#campaign-search').fill('Nonexistent Campaign');

    await expect(page.locator('#campaigns-grid')).toContainText('No matching campaigns');
    await expect(page.locator('#clear-campaign-filters')).toBeVisible();

    await page.locator('#clear-campaign-filters').click();

    await expect(page.locator('#campaign-search')).toHaveValue('');
    await expect(page.locator('#campaigns-grid')).toContainText('Spring Outreach');
    await expect(page.locator('#campaigns-grid')).toContainText('Winter Follow-up');
    await expect(page.locator('#campaigns-grid')).toContainText('Paused Renewal');
  });
  test('campaign load error can be retried successfully', async ({ page }) => {
    let attempts = 0;

    await page.route('**/api/v1/campaigns/', async route => {
      attempts += 1;

      if (attempts === 1) {
        return route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'Temporary failure' }),
        });
      }

      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(CAMPAIGNS),
      });
    });

    await page.goto('/campaigns.html');

    await expect(page.locator('#retry-load-campaigns')).toBeVisible();
    await page.locator('#retry-load-campaigns').click();

    await expect(page.locator('#campaigns-grid')).toContainText('Spring Outreach');
    expect(attempts).toBe(2);
  });
  test('search and filters do not hide retry after campaign load failure', async ({ page }) => {
    await page.route('**/api/v1/campaigns/', route =>
        route.fulfill({
            status: 500,
            contentType: 'application/json',
            body: JSON.stringify({ detail: 'Temporary failure' }),
        })
    );

    await page.goto('/campaigns.html');

    await expect(page.locator('#retry-load-campaigns')).toBeVisible();

    await page.locator('#campaign-search').fill('Spring');
    await expect(page.locator('#retry-load-campaigns')).toBeVisible();

    await page.locator('.filter-chip[data-filter="PAUSED"]').click();
    await expect(page.locator('#retry-load-campaigns')).toBeVisible();
});
});

test.describe('5. Campaign builder', () => {
  test.beforeEach(async ({ page }) => signedIn(page));

  test('creates a campaign with an email step and saves its sequence', async ({ page, mockApi }) => {
    await mockApi('**/api/v1/leads/', []);
    await mockApi('**/api/v1/connected-accounts/', []);
    await mockApi('**/api/v1/email-templates/', []);

    let payload;

    await page.route('**/api/v1/campaigns/', async route => {
      if (route.request().method() !== 'POST') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: '[]',
        });
      }

      payload = route.request().postDataJSON();

      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({ id: 321, ...payload }),
      });
    });

    await page.goto('/campaign-builder.html');
    await page.locator('#campaign-name').fill('E2E Sequence');
    await page.locator('.add-btn[data-insert]').first().click();
    await expect(page.locator('#step-picker')).toBeVisible();
    await page.locator('.step-type[data-type="EMAIL"]').click();
    await page.locator('#ep-subject').fill('Hello from E2E');
    await page.locator('#ep-body').fill('A deterministic test email body.');
    await page.locator('#next-step-btn').click();

    await expect.poll(() => payload).toBeTruthy();

    expect(payload).toMatchObject({
      name: 'E2E Sequence',
      status: 'DRAFT',
      steps: [
        expect.objectContaining({
          type: 'EMAIL',
          subject: 'Hello from E2E',
          body: 'A deterministic test email body.',
        }),
      ],
    });

    await expect(page.locator('[data-tab="leads"]')).toHaveClass(/active/);
  });

  test('renders Yes/No branch steps in branch columns, preserves Yes-then-No order across multi-branch edits, and saves aligned condition_parent_index', async ({ page, mockApi }) => {
    await mockApi('**/api/v1/leads/', []);
    await mockApi('**/api/v1/connected-accounts/', []);
    await mockApi('**/api/v1/email-templates/', []);

    let payload;
    await page.route('**/api/v1/campaigns/', async route => {
      if (route.request().method() !== 'POST') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: '[]',
        });
      }
      payload = route.request().postDataJSON();
      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({ id: 322, ...payload }),
      });
    });

    const pickStep = async (type, { condition = false } = {}) => {
      await expect(page.locator('#step-picker')).toBeVisible();
      if (condition) {
        await page.locator('.picker-tabs .ptab[data-picker="conditions"]').click();
      }
      await page.locator(`.step-type[data-type="${type}"]`).click();
    };

    await page.goto('/campaign-builder.html');
    await page.locator('#campaign-name').fill('Multi-branch E2E');

    // Trunk Email (index 0)
    await page.locator('.add-btn[data-insert="0"]').click();
    await pickStep('EMAIL');
    await page.locator('#ep-subject').fill('Intro email');
    await page.locator('#ep-body').fill('Intro body.');

    // Condition 1: CONDITION_OPEN (index 1)
    await page.locator('.add-btn[data-insert="1"]').click();
    await pickStep('CONDITION_OPEN', { condition: true });

    // Cond1 Yes step 1 (Email)
    await page.locator('.add-btn[data-branch-parent="1"][data-branch="yes"]').click();
    await pickStep('EMAIL');
    await page.locator('#ep-subject').fill('Yes follow-up 1');
    await page.locator('#ep-body').fill('Yes body 1.');

    // Cond1 No step 1 (SMS)
    await page.locator('.add-btn[data-branch-parent="1"][data-branch="no"]').click();
    await pickStep('SMS');
    await page.locator('#ep-sms-body').fill('No nudge 1');

    // Chain Cond1 Yes step 2 (WAIT)
    await page.locator('.add-btn[data-branch-parent="1"][data-branch="yes"]').click();
    await pickStep('WAIT');

    // Chain Cond1 No step 2 (MANUAL)
    await page.locator('.add-btn[data-branch-parent="1"][data-branch="no"]').click();
    await pickStep('MANUAL');
    await page.locator('#ep-manual-desc').fill('No task 2');

    // Verify branch steps render inside their .branch-column containers and not on the trunk.
    const cond1YesNodes = page.locator('.branch-column[data-parent-index="1"][data-branch-column="yes"] .flow-node');
    const cond1NoNodes = page.locator('.branch-column[data-parent-index="1"][data-branch-column="no"] .flow-node');
    await expect(cond1YesNodes).toHaveCount(2);
    await expect(cond1NoNodes).toHaveCount(2);
    await expect(cond1YesNodes.nth(0)).toContainText('Email');
    await expect(cond1YesNodes.nth(1)).toContainText('Wait 1 days');
    await expect(cond1NoNodes.nth(0)).toContainText('No nudge 1');
    await expect(cond1NoNodes.nth(1)).toContainText('No task 2');

    const trunkNodes = page.locator('#flow-wrapper > .flow-node');
    await expect(trunkNodes).toHaveCount(3); // start + Intro email + Condition 1
    await expect(trunkNodes.nth(0)).toContainText('Sequence start');
    await expect(trunkNodes.nth(1)).toContainText('Intro email');
    await expect(trunkNodes.nth(2)).toContainText('Opened email');

    // Select a branch child node and edit its content in the editor panel.
    await cond1YesNodes.nth(0).click();
    await expect(cond1YesNodes.nth(0)).toHaveClass(/selected/);
    await page.locator('#ep-subject').fill('Yes follow-up 1 edited');

    // Toggle vertical layout and confirm branch nodes stay inside their branch columns.
    await page.locator('#toggle-vertical').click();
    await expect(page.locator('#flow-wrapper')).toHaveClass(/vertical/);
    await expect(cond1YesNodes).toHaveCount(2);
    await expect(cond1NoNodes).toHaveCount(2);
    await page.locator('#toggle-horizontal').click();
    await expect(page.locator('#flow-wrapper')).toHaveClass(/horizontal/);

    // Add second condition (CONDITION_REPLY) at the end of the trunk (index 6).
    await page.locator('.add-btn[data-insert="6"]').click();
    await pickStep('CONDITION_REPLY', { condition: true });

    // Add Cond2 No step FIRST, then Yes step — Yes must render in Yes column and precede No.
    await page.locator('.add-btn[data-branch-parent="6"][data-branch="no"]').click();
    await pickStep('CALL');
    await page.locator('#ep-call-desc').fill('Cond2 No call');

    await page.locator('.add-btn[data-branch-parent="6"][data-branch="yes"]').click();
    await pickStep('EMAIL');
    await page.locator('#ep-subject').fill('Cond2 Yes email');
    await page.locator('#ep-body').fill('Cond2 yes body.');

    await expect(page.locator('.branch-column[data-parent-index="6"][data-branch-column="yes"] .flow-node')).toHaveCount(1);
    await expect(page.locator('.branch-column[data-parent-index="6"][data-branch-column="no"] .flow-node')).toHaveCount(1);

    // Insert a trunk WAIT step at the start (index 0) — all condition_parent_index shift by +1.
    await page.locator('.add-btn[data-insert="0"]').click();
    await pickStep('WAIT');

    // Verify Cond1 shifted to index 2 and Cond2 shifted to index 7.
    await expect(page.locator('.branch-column[data-parent-index="2"][data-branch-column="yes"] .flow-node')).toHaveCount(2);
    await expect(page.locator('.branch-column[data-parent-index="2"][data-branch-column="no"] .flow-node')).toHaveCount(2);
    await expect(page.locator('.branch-column[data-parent-index="7"][data-branch-column="yes"] .flow-node')).toContainText('Cond2 Yes email');
    await expect(page.locator('.branch-column[data-parent-index="7"][data-branch-column="no"] .flow-node')).toContainText('Cond2 No call');

    // Delete "Yes follow-up 1 edited" (index 3) and confirm.
    await page.locator('.branch-column[data-parent-index="2"][data-branch-column="yes"] .flow-node').nth(0).locator('[data-delete]').click();
    await expect(page.locator('#confirmActionDialog')).toBeVisible();
    await page.locator('#confirm-action-btn').click();

    await expect(page.locator('.branch-column[data-parent-index="2"][data-branch-column="yes"] .flow-node')).toHaveCount(1);
    await expect(page.locator('.branch-column[data-parent-index="6"][data-branch-column="yes"] .flow-node')).toContainText('Cond2 Yes email');
    await expect(page.locator('.branch-column[data-parent-index="6"][data-branch-column="no"] .flow-node')).toContainText('Cond2 No call');

    // Save and verify exact canonical step_order and condition_parent_index alignment.
    await page.locator('#next-step-btn').click();
    await expect.poll(() => payload).toBeTruthy();

    expect(payload.steps).toHaveLength(9);
    expect(payload.settings.steps).toEqual(payload.steps);
    expect(payload.steps.map((s) => ({
      step_order: s.step_order,
      type: s.type,
      condition_branch: s.condition_branch,
      condition_parent_index: s.condition_parent_index,
      subject: s.subject,
      body: s.body,
      description: s.description,
    }))).toEqual([
      expect.objectContaining({ step_order: 1, type: 'WAIT', condition_branch: undefined, condition_parent_index: undefined }),
      expect.objectContaining({ step_order: 2, type: 'EMAIL', subject: 'Intro email', condition_branch: undefined, condition_parent_index: undefined }),
      expect.objectContaining({ step_order: 3, type: 'CONDITION_OPEN', condition_branch: undefined, condition_parent_index: undefined }),
      expect.objectContaining({ step_order: 4, type: 'WAIT', condition_branch: 'yes', condition_parent_index: 2 }),
      expect.objectContaining({ step_order: 5, type: 'SMS', body: 'No nudge 1', condition_branch: 'no', condition_parent_index: 2 }),
      expect.objectContaining({ step_order: 6, type: 'MANUAL', description: 'No task 2', condition_branch: 'no', condition_parent_index: 2 }),
      expect.objectContaining({ step_order: 7, type: 'CONDITION_REPLY', condition_branch: undefined, condition_parent_index: undefined }),
      expect.objectContaining({ step_order: 8, type: 'EMAIL', subject: 'Cond2 Yes email', condition_branch: 'yes', condition_parent_index: 6 }),
      expect.objectContaining({ step_order: 9, type: 'CALL', description: 'Cond2 No call', condition_branch: 'no', condition_parent_index: 6 }),
    ]);
  });

  test('normalizes loaded branch order and keeps downstream condition_parent_index valid when deleting a condition', async ({ page, mockApi }) => {
    await mockApi('**/api/v1/leads/', []);
    await mockApi('**/api/v1/connected-accounts/', []);
    await mockApi('**/api/v1/email-templates/', []);

    const existing = {
      id: 444,
      name: 'Legacy Branch Order',
      status: 'DRAFT',
      connected_account: null,
      enrolled_lead_ids: [],
      steps: [],
      settings: {
        stop_on_reply: true,
        track_opens: true,
        track_clicks: true,
        daily_limit: 100,
        steps: [
          { type: 'CONDITION_OPEN', condition_time: '1 day' },
          { type: 'SMS', body: 'No A', condition_branch: 'no', condition_parent_index: 0 },
          { type: 'EMAIL', subject: 'Yes A', body: 'Yes A body', condition_branch: 'yes', condition_parent_index: 0 },
          { type: 'CONDITION_REPLY', condition_time: '2 days' },
          { type: 'CALL', description: 'No B', condition_branch: 'no', condition_parent_index: 3 },
          { type: 'EMAIL', subject: 'Yes B', body: 'Yes B body', condition_branch: 'yes', condition_parent_index: 3 },
        ],
      },
    };

    let patchPayload;
    await page.route('**/api/v1/campaigns/444/', async route => {
      if (route.request().method() === 'PATCH') {
        patchPayload = route.request().postDataJSON();
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ ...existing, ...patchPayload }),
        });
      }
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(existing),
      });
    });

    await page.goto('/campaign-builder.html?id=444');

    // Verify loaded branches render inside their respective columns even with legacy No-before-Yes order.
    await expect(page.locator('.branch-column[data-parent-index="0"][data-branch-column="yes"] .flow-node')).toContainText('Yes A');
    await expect(page.locator('.branch-column[data-parent-index="0"][data-branch-column="no"] .flow-node')).toContainText('No A');
    await expect(page.locator('.branch-column[data-parent-index="3"][data-branch-column="yes"] .flow-node')).toContainText('Yes B');
    await expect(page.locator('.branch-column[data-parent-index="3"][data-branch-column="no"] .flow-node')).toContainText('No B');

    // Delete CondA (index 0): YesA and NoA promote to trunk; CondB shifts to index 2.
    await page.locator('.flow-node[data-index="0"] [data-delete="0"]').click();
    await expect(page.locator('#confirmActionDialog')).toBeVisible();
    await page.locator('#confirm-action-btn').click();

    await expect(page.locator('#flow-wrapper > .flow-node')).toHaveCount(4); // start + YesA + NoA + CondB
    await expect(page.locator('.branch-column[data-parent-index="2"][data-branch-column="yes"] .flow-node')).toContainText('Yes B');
    await expect(page.locator('.branch-column[data-parent-index="2"][data-branch-column="no"] .flow-node')).toContainText('No B');

    await page.locator('#next-step-btn').click();
    await expect.poll(() => patchPayload).toBeTruthy();

    expect(patchPayload.steps.map((s) => ({
      step_order: s.step_order,
      type: s.type,
      condition_branch: s.condition_branch,
      condition_parent_index: s.condition_parent_index,
      subject: s.subject,
      body: s.body,
      description: s.description,
    }))).toEqual([
      expect.objectContaining({ step_order: 1, type: 'EMAIL', subject: 'Yes A', condition_branch: undefined, condition_parent_index: undefined }),
      expect.objectContaining({ step_order: 2, type: 'SMS', body: 'No A', condition_branch: undefined, condition_parent_index: undefined }),
      expect.objectContaining({ step_order: 3, type: 'CONDITION_REPLY', condition_branch: undefined, condition_parent_index: undefined }),
      expect.objectContaining({ step_order: 4, type: 'EMAIL', subject: 'Yes B', condition_branch: 'yes', condition_parent_index: 2 }),
      expect.objectContaining({ step_order: 5, type: 'CALL', description: 'No B', condition_branch: 'no', condition_parent_index: 2 }),
    ]);
  });

  test('saving an edit on a paused campaign keeps its PAUSED status', async ({ page, mockApi }) => {
    await mockApi('**/api/v1/leads/', []);
    await mockApi('**/api/v1/connected-accounts/', []);
    await mockApi('**/api/v1/email-templates/', []);

    const existing = {
      id: 1006,
      name: 'Paused Renewal',
      status: 'PAUSED',
      connected_account: null,
      enrolled_lead_ids: [],
      steps: [],
      settings: {
        stop_on_reply: true,
        track_opens: true,
        track_clicks: true,
        daily_limit: 100,
        steps: [
          { type: 'EMAIL', subject: 'Still here', body: 'Paused body.' },
        ],
      },
    };

    let patchPayload;
    await page.route('**/api/v1/campaigns/1006/', async route => {
      if (route.request().method() === 'PATCH') {
        patchPayload = route.request().postDataJSON();
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ ...existing, ...patchPayload }),
        });
      }
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(existing),
      });
    });

    await page.goto('/campaign-builder.html?id=1006');
    await expect(page.locator('#campaign-name')).toHaveValue('Paused Renewal');

    const statusToggle = page.locator('#status-toggle');
    await expect(statusToggle).toHaveClass(/off/);
    await expect(statusToggle).toHaveAttribute('data-status', 'PAUSED');
    await expect(statusToggle).toHaveAttribute(
      'data-bs-title',
      'Campaign is paused and is not sending emails.',
    );

    await page.locator('#campaign-name').fill('Paused Renewal edited');
    await page.locator('#next-step-btn').click();

    await expect.poll(() => patchPayload).toBeTruthy();
    expect(patchPayload).toMatchObject({
      name: 'Paused Renewal edited',
      status: 'PAUSED',
    });
  });
});

test.describe('6. Leads and CSV import', () => {
  test.beforeEach(async ({ page }) => signedIn(page));

  async function mockLeadApis(mockApi) {
    await mockApi('**/api/v1/leads/**', LEADS);
    await mockApi('**/api/v1/lead-import-jobs/**', []);
    await mockApi('**/api/v1/tags/**', []);
  }

  test('lead rows, counts, and search render', async ({ page, mockApi }) => {
    await mockLeadApis(mockApi);
    await page.goto('/leads.html');

    await expect(page.locator('#leads-table-body')).toContainText('Alice');
    await expect(page.locator('#leads-count')).toHaveText('2');

    await page.locator('#lead-search').fill('bob');
    await expect(page.locator('#leads-table-body')).toContainText('bob@example.test');
    await expect(page.locator('#leads-table-body')).not.toContainText('Alice');
  });

  test('CSV preview and import submit the selected file and mapping', async ({ page, mockApi }) => {
    await mockLeadApis(mockApi);

    let previewed = false;
    let importBody;

    await page.route('**/api/v1/leads/preview_csv/', async route => {
      previewed = true;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          headers: ['Email', 'First Name'],
          suggestions: ['email', 'first_name'],
          fields: ['email', 'first_name', 'last_name', 'company', 'linkedin_url', 'phone'],
        }),
      });
    });

    await page.route('**/api/v1/leads/import_csv/', async route => {
      importBody = route.request().postData();
      await route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({ job_id: 91 }),
      });
    });

    await page.goto('/leads.html');
    await page.getByRole('button', { name: /import csv/i }).click();

    await page.locator('#csv-file').setInputFiles({
      name: 'leads-e2e.csv',
      mimeType: 'text/csv',
      buffer: Buffer.from('email,first_name\ncasey@example.test,Casey\n'),
    });

    await page.locator('#upload-btn').click();
    await expect.poll(() => previewed).toBe(true);
    await expect(page.locator('#csv-mapping')).toBeVisible();

    await page.locator('#upload-btn').click();
    await expect.poll(() => importBody).toBeTruthy();

    expect(importBody).toContain('casey@example.test');
    expect(importBody).toContain('mapping');
  });
});

test.describe('7. Settings', () => {
  test.beforeEach(async ({ page }) => signedIn(page));

  test.beforeEach(async ({ mockApi }) => {
    await mockApi('**/api/v1/auth/me/', PROFILE);
    await mockApi('**/api/v1/connected-accounts/', []);
  });

  test('profile settings load and can be saved', async ({ page, mockApi }) => {
    let update;

    await page.route('**/api/v1/auth/me/', async route => {
      if (route.request().method() === 'PATCH') {
        update = route.request().postDataJSON();
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(PROFILE),
        });
      }

      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(PROFILE),
      });
    });

    await page.goto('/settings.html');
    await expect(page.locator('#profile-email')).toHaveValue('owner@example.test');
    await expect(page.locator('#org-name')).toHaveValue('Example Workspace');

    await page.locator('#org-name').fill('Updated Workspace');
    await page.locator('#save-profile-btn').click();

    await expect.poll(() => update).toMatchObject({
      organization_name: 'Updated Workspace',
    });
  });

  test('Google connect posts authorization in a header and navigates only to Google', async ({ page }) => {
    const consentUrl = 'https://accounts.google.com/o/oauth2/v2/auth?state=test-state';
    let releaseRequest;
    const responseGate = new Promise(resolve => { releaseRequest = resolve; });
    const startRequests = [];
    let legacyRequest = false;

    await page.route('**/auth/google/login?*', route => {
      legacyRequest = true;
      return route.abort();
    });
    await page.route('**/api/v1/auth/google/start/', async route => {
      startRequests.push({
        method: route.request().method(),
        url: route.request().url(),
        authorization: route.request().headers().authorization,
        body: route.request().postDataJSON(),
      });
      await responseGate;
      return route.fulfill({ json: { url: consentUrl } });
    });
    await page.route('https://accounts.google.com/**', route =>
      route.fulfill({ status: 200, contentType: 'text/html', body: '<title>Mock OAuth</title>' })
    );

    await page.goto('/settings.html');
    const origin = new URL(page.url()).origin;
    const googleButton = page.locator('#google-connect-btn');
    try {
      await googleButton.click();
      await expect.poll(() => startRequests.length).toBe(1);
      await expect(googleButton).toBeDisabled();
      await expect(googleButton).toHaveAttribute('aria-busy', 'true');
      await expect(googleButton).toContainText('Connecting...');
      expect(startRequests).toEqual([{
        method: 'POST',
        url: origin + '/api/v1/auth/google/start/',
        authorization: 'Bearer e2e-access-token',
        body: { frontend_origin: origin },
      }]);
      await googleButton.evaluate(button => button.click());
    } finally {
      releaseRequest();
    }

    await expect(page).toHaveURL(consentUrl);
    await expect(page).toHaveTitle('Mock OAuth');
    expect(startRequests).toHaveLength(1);
    expect(legacyRequest).toBe(false);
  });

  test('Google connect displays a server error and supports retry', async ({ page }) => {
    const consentUrl = 'https://accounts.google.com/o/oauth2/v2/auth?state=test-state';
    let attempts = 0;
    await page.route('**/api/v1/auth/google/start/', route => {
      if (++attempts === 1) {
        return route.fulfill({ status: 400, json: { detail: 'Google sign-in is not configured on this server.' } });
      }
      return route.fulfill({ json: { url: consentUrl } });
    });
    await page.route('https://accounts.google.com/**', route =>
      route.fulfill({ status: 200, contentType: 'text/html', body: '<title>Mock OAuth</title>' })
    );

    await page.goto('/settings.html');
    const googleButton = page.locator('#google-connect-btn');
    const error = page.locator('#google-connect-error');
    await googleButton.click();
    await expect(error).toBeVisible();
    await expect(error).toHaveText('Google sign-in is not configured on this server.');
    await expect(googleButton).toBeEnabled();
    await expect(googleButton).toHaveText('Connect with Google');
    await expect(page).toHaveURL(/settings\.html$/);
    await googleButton.click();
    await expect(page).toHaveURL(consentUrl);
    expect(attempts).toBe(2);
  });

  test('Google connect displays a network failure and restores the button', async ({ page }) => {
    await page.route('**/api/v1/auth/google/start/', route => route.abort('failed'));
    await page.goto('/settings.html');
    const googleButton = page.locator('#google-connect-btn');
    await googleButton.click();
    await expect(page.locator('#google-connect-error')).toHaveText('Could not connect Google account. Please try again.');
    await expect(page.locator('#google-connect-error')).toBeVisible();
    await expect(googleButton).toBeEnabled();
    await expect(page).toHaveURL(/settings\.html$/);
  });

  for (const [name, url] of [
    ['untrusted host', 'https://accounts.google.com.example.test/oauth'],
    ['userinfo', 'https://accounts.google.com@example.test/oauth'],
    ['insecure protocol', 'http://accounts.google.com/oauth'],
    ['missing URL', undefined],
  ]) {
    test(`Google connect rejects ${name}`, async ({ page, mockApi }) => {
      await mockApi('**/api/v1/auth/google/start/', { url }, { method: 'POST' });
      await page.goto('/settings.html');
      const googleButton = page.locator('#google-connect-btn');
      await googleButton.click();
      await expect(page.locator('#google-connect-error')).toHaveText('The server returned an invalid Google authorization URL. Please try again.');
      await expect(page.locator('#google-connect-error')).toHaveAttribute('role', 'alert');
      await expect(googleButton).toBeEnabled();
      await expect(page).toHaveURL(/settings\.html$/);
    });
  }

  test('theme toggle changes its checked state', async ({ page }) => {
    await page.goto('/settings.html');

    const toggle = page.locator('#theme-toggle');
    const initial = await toggle.isChecked();

    await toggle.click();
    await expect(toggle).toBeChecked({ checked: !initial });
  });
});

test('back-to-top button has type button', async ({ page }) => {
  await signedIn(page);

  await page.route('**/api/v1/analytics/dashboard/', route =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(DASHBOARD),
    })
  );

  await page.route('**/api/v1/auth/me/', route =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        id: 7,
        email: 'owner@example.test',
        role: 'ADMIN',
        organization: {
          id: 3,
          name: 'Example Workspace',
          enable_ai_personalization: true,
          has_gemini_api_key: false,
        },
      }),
    })
  );

  await page.goto('/dashboard.html');

  const button = page.locator('#back-to-top');

  await expect(button).toBeAttached();
  await expect(button).toHaveAttribute('type', 'button');
});

test.describe('8. Analytics channel breakdown', () => {
  test.beforeEach(async ({ page }) => signedIn(page));

  test('includes Phone Call (CALL) steps alongside existing channels', async ({ page, mockApi }) => {
    await mockApi('**/api/v1/analytics/dashboard/**', DASHBOARD);
    await mockApi('**/api/v1/auth/me/', PROFILE);

    await mockApi('**/api/v1/campaigns/', [
      {
        id: 21,
        name: 'Outbound Calls',
        status: 'ACTIVE',
        enrolled_count: 4,
        steps: [
          { channel_type: 'EMAIL' },
          { channel_type: 'CALL' },
          { channel_type: 'CALL' },
          { channel_type: 'SMS' },
        ],
      },
    ]);

    await page.goto('/analytics.html');

    await expect.poll(() =>
      page.evaluate(() => {
        const chart = window.Chart?.getChart(document.getElementById('channelChart'));

        if (!chart) return null;

        return {
          labels: chart.data.labels,
          data: chart.data.datasets[0].data,
          colors: chart.data.datasets[0].backgroundColor,
        };
      })
    ).toEqual({
      labels: ['Email', 'LinkedIn', 'SMS', 'Phone Call', 'WhatsApp', 'Wait', 'Manual', 'Open', 'Reply', 'Click'],
      data: [1, 0, 1, 2, 0, 0, 0, 0, 0, 0],
      colors: [
        '#0d6efd', '#0a66c2', '#16a34a', '#f97316', '#25d366',
        '#94a3b8', '#64748b', '#14b8a6', '#f59e0b', '#ef4444',
      ],
    });
  });
  test('inspector encodes campaign IDs once and maps colors by channel', async ({ page, mockApi }) => {
    const id = 'campaign /?&%#';
    const channels = ['CALL', 'CONDITION_CLICK', 'EMAIL', 'WAIT', 'SMS', 'LINKEDIN',
      'CONDITION_REPLY', 'MANUAL', 'WHATSAPP', 'CONDITION_OPEN'];
    const campaign = {
      id, name: 'Mixed channels', status: 'ACTIVE', enrolled_count: 1,
      steps: channels.map(channel_type => ({ channel_type })),
    };
    await mockApi('**/api/v1/analytics/dashboard/**', DASHBOARD);
    await mockApi('**/api/v1/auth/me/', PROFILE);
    await mockApi('**/api/v1/campaigns/', [campaign]);
    await mockApi('**/api/v1/campaigns/' + encodeURIComponent(id) + '/', campaign);
    await page.goto('/analytics.html');
    await expect(page.getByText('Campaign Status Distribution', { exact: true })).toBeVisible();
    await expect(page.locator('#campaign-select')).toBeEnabled();
    await page.locator('#campaign-select').selectOption(id);
    await page.locator('#analyze-campaign-btn').click();
    const link = page.getByRole('link', { name: 'Open in Builder' });
    await expect(link).toHaveAttribute('href', '/campaign-builder.html?id=' + encodeURIComponent(id));
    expect(new URL(await link.getAttribute('href'), page.url()).searchParams.get('id')).toBe(id);
    await expect.poll(() => page.evaluate(() => {
      const chart = window.Chart?.getChart(document.getElementById('campaignStepChart'));
      if (!chart) return null;
      return { labels: chart.data.labels, colors: chart.data.datasets[0].backgroundColor };
    })).toEqual({
      labels: channels,
      colors: ['#f97316', '#ef4444', '#0d6efd', '#94a3b8', '#16a34a',
        '#0a66c2', '#f59e0b', '#64748b', '#25d366', '#14b8a6'],
    });
  });
});

test.describe('9. Base64URL JWT decoding and session warning', () => {
  test('decodes unpadded base64url UTF-8 JWT payloads with - and _ and schedules session warning', async ({ page, mockApi }) => {
    const toBase64Url = (obj) =>
      Buffer.from(JSON.stringify(obj), 'utf8')
        .toString('base64')
        .replace(/\+/g, '-')
        .replace(/\//g, '_')
        .replace(/=+$/, '');

    const exp = Math.floor(Date.now() / 1000) + 60;
    const header = toBase64Url({ alg: 'HS256', typ: 'JWT' });
    const payload = toBase64Url({ sub: 'user-1', marker: '>>>???', label: 'café', exp });

    expect(payload).toContain('-');
    expect(payload).toContain('_');
    expect(payload).not.toContain('=');
    expect(payload.length % 4).not.toBe(0);

    const token = `${header}.${payload}.sig`;

    await page.addInitScript((accessToken) => {
      localStorage.setItem('api_base_url', `${window.location.origin}/api/v1`);
      localStorage.setItem('access_token', accessToken);
      localStorage.setItem('refresh_token', 'e2e-refresh-token');
    }, token);

    await mockApi('**/api/v1/analytics/dashboard/', DASHBOARD);
    await mockApi('**/api/v1/auth/me/', PROFILE);

    await page.goto('/dashboard.html');

    const results = await page.evaluate(async (jwt) => {
      const { decodeJwt, getTokenExpiryTime } = await import('/main.js');

      return {
        decoded: decodeJwt(jwt),
        expiry: getTokenExpiryTime(),
        missingSegments: decodeJwt('only-one-part'),
        twoSegments: decodeJwt('a.b'),
        emptyPayload: decodeJwt('a..c'),
        nonString: decodeJwt(null),
      };
    }, token);

    expect(results.decoded).toEqual({
      sub: 'user-1',
      marker: '>>>???',
      label: 'café',
      exp,
    });

    expect(results.expiry).toBe(exp * 1000);
    expect(results.missingSegments).toBeNull();
    expect(results.twoSegments).toBeNull();
    expect(results.emptyPayload).toBeNull();
    expect(results.nonString).toBeNull();

    // Token expires in 60s (< 2m warning window), so the modal should appear immediately.
    await expect(page.locator('#sessionTimeoutModal')).toBeVisible();
  });
});
