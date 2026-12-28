const { test, expect, DASHBOARD, signedIn } = require('./fixtures');

const CAMPAIGNS = [{ id: 21, name: 'Spring Outreach', status: 'ACTIVE', steps: [] }];
const analyticsEndpoint = '**/api/v1/analytics/dashboard/**';

test.beforeEach(async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', { id: 'tester', email: 'tester@example.test' });
    await mockApi(analyticsEndpoint, DASHBOARD);
    await mockApi('**/api/v1/campaigns/', CAMPAIGNS);
});

test('KPI info tooltips are accessible on keyboard focus and remain available on hover', async ({ page }) => {
    await page.goto('/dashboard.html');

    const tooltips = [
        ['total leads', 'The total number of lead contacts imported into your workspace.'],
        ['active campaigns', 'Campaigns currently sending emails or processing sequence steps.'],
        ['leads emailed', 'Leads that have received at least one campaign email.'],
        ['reply rate', 'Percentage of contacted leads who replied to your outreach.'],
    ];

    await page.locator('#logout-btn').focus();
    await page.keyboard.press('Tab');

    for (const [label, text] of tooltips) {
        const trigger = page.getByRole('button', { name: `More information about ${label}` });
        await expect(trigger).toHaveAttribute('type', 'button');
        await expect(trigger).toBeFocused();
        const tooltip = page.getByRole('tooltip', { name: text });
        await expect(tooltip).toBeVisible();
        await expect(tooltip).toHaveText(text);
        if (label !== 'reply rate') await page.keyboard.press('Tab');
    }

    const firstTrigger = page.getByRole('button', { name: 'More information about total leads' });
    await page.evaluate(() => document.activeElement.blur());
    await page.mouse.move(0, 0);
    await firstTrigger.hover();
    const hoverTooltip = page.getByRole('tooltip', { name: tooltips[0][1] });
    await expect(hoverTooltip).toBeVisible();
    await expect(hoverTooltip).toHaveText(tooltips[0][1]);
});

test('dashboard renders all activity events in order as safe text', async ({ page, mockApi }) => {
    const malicious = '<img src=x onerror="window.activityXss=true">';
    const time = '2026-01-01T10:00:00Z';
    await mockApi(analyticsEndpoint, {
        ...DASHBOARD,
        recent_activity: [
            { type: 'lead_replied', description: malicious, time },
            { type: 'lead_active', description: 'Second lead joined Spring', time: 'not a date' },
        ],
    });
    await page.goto('/dashboard.html');

    const items = page.locator('#activity-list li');
    await expect(items).toHaveCount(2);
    await expect(items.nth(0)).toContainText('Lead replied');
    await expect(items.nth(0)).toContainText(malicious);
    await expect(items.nth(0).locator('time')).toHaveAttribute('datetime', new Date(time).toISOString());
    await expect(items.nth(1)).toContainText('Second lead joined Spring');
    await expect(items.nth(1)).toContainText('Time unavailable');
    await expect(page.locator('#activity-list img')).toHaveCount(0);
    await expect(page.locator('#activity-list')).not.toContainText('Workspace active');
    expect(await page.evaluate(() => window.activityXss)).toBeUndefined();
});

for (const hasData of [true, false]) {
    test(`dashboard shows the appropriate fallback for an empty activity feed (hasData=${hasData})`, async ({ page, mockApi }) => {
        await mockApi(analyticsEndpoint, {
            ...DASHBOARD,
            ...(hasData ? {} : { total_leads: 0, active_campaigns: 0, emails_sent: 0 }),
            recent_activity: [],
        });
        await page.goto('/dashboard.html');
        await expect(page.locator('#activity-list li')).toHaveCount(1);
        await expect(page.locator('#activity-list')).toContainText(hasData ? 'Workspace active' : 'Workspace ready');
        await expect(page.locator('#activity-list')).toBeVisible();
    });
}

test('dashboard retry replaces a chart created before a render failure', async ({ page }) => {
    await page.addInitScript(() => {
        // Induce a one-time failure after Chart.js has drawn the first chart.
        const replaceChildren = Element.prototype.replaceChildren;
        Element.prototype.replaceChildren = function (...args) {
            if (this.id === 'activity-list' && !window.failedActivityRender) {
                window.failedActivityRender = true;
                throw new Error('Simulated activity render failure');
            }
            return replaceChildren.apply(this, args);
        };
    });
    await page.goto('/dashboard.html');
    await expect(page.locator('#dashboard-error')).toBeVisible();
    const firstChartId = await page.evaluate(() => Chart.getChart('dashboard-chart').id);
    await page.getByRole('button', { name: 'Retry' }).click();

    await expect(page.locator('#dashboard-error')).toBeHidden();
    await expect(page.locator('#activity-list')).toContainText(DASHBOARD.recent_activity[0].description);
    const chartState = await page.evaluate(id => ({
        current: Chart.getChart('dashboard-chart').id,
        oldRegistered: Object.hasOwn(Chart.instances, id),
        count: Object.keys(Chart.instances).length,
    }), firstChartId);
    expect(chartState.current).not.toBe(firstChartId);
    expect(chartState.oldRegistered).toBe(false);
    expect(chartState.count).toBe(1);
});

for (const failure of ['analytics HTTP error', 'campaigns network error']) {
    test(`analytics shows a retryable alert for ${failure} and recovers`, async ({ page }) => {
        const endpoint = failure.startsWith('analytics') ? analyticsEndpoint : '**/api/v1/campaigns/';
        let attempts = 0;
        await page.route(endpoint, async route => {
            if (++attempts === 1) {
                if (failure.startsWith('analytics')) return route.fulfill({ status: 503, body: '{}' });
                return route.abort('failed');
            }
            return route.fulfill({
                json: failure.startsWith('analytics') ? DASHBOARD : CAMPAIGNS,
            });
        });
        await page.goto('/analytics.html');
        await expect(page.getByRole('alert')).toContainText('Unable to load analytics or campaigns');
        await expect(page.locator('#analytics-content')).toBeHidden();
        await page.getByRole('button', { name: 'Retry' }).click();

        await expect(page.locator('#analytics-error')).toBeHidden();
        await expect(page.locator('#kpi-sent')).toBeVisible();
        await expect(page.locator('#kpi-sent')).toHaveText('80');
        await expect(page.locator('#campaign-select option')).toHaveText(['Select a campaign', 'Spring Outreach']);
        await expect(page.locator('#analyze-campaign-btn')).toBeEnabled();
        expect(attempts).toBe(2);
    });
}

test('analytics retry retains time range and campaign selection after a refresh fails', async ({ page }) => {
    const requestedDays = [];
    await page.route(analyticsEndpoint, route => {
        const days = new URL(route.request().url()).searchParams.get('days');
        requestedDays.push(days);
        if (requestedDays.length === 2) return route.fulfill({ status: 500, body: '{}' });
        return route.fulfill({ json: { ...DASHBOARD, emails_sent: days === '7' ? 10 : 80 } });
    });
    await page.goto('/analytics.html');
    await expect(page.locator('#kpi-sent')).toHaveText('80');
    await page.locator('#campaign-select').selectOption('21');
    await page.locator('#time-range').selectOption('7');
    await expect(page.getByRole('alert')).toBeVisible();
    await page.getByRole('button', { name: 'Retry' }).click();
    await expect(page.locator('#kpi-sent')).toBeVisible();
    await expect(page.locator('#kpi-sent')).toHaveText('10');
    await expect(page.locator('#campaign-select')).toHaveValue('21');
    expect(requestedDays).toEqual(['30', '7', '7']);
});

test('a successful empty campaign response is not an error', async ({ page, mockApi }) => {
    await mockApi('**/api/v1/campaigns/', []);
    await page.goto('/analytics.html');
    await expect(page.locator('#analytics-empty-state')).toBeVisible();
    await expect(page.locator('#analytics-error')).toBeHidden();
    await expect(page.locator('#analyze-campaign-btn')).toBeDisabled();
});
