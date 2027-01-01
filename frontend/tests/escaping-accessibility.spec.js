const { test, expect, signedIn } = require('./fixtures');

const profile = {
    id: 'manager', email: 'manager@example.test', role: 'MANAGER',
    is_active: true, is_email_verified: true, organization: { id: 'org', name: 'Workspace' },
};
const markup = '<b data-probe>literal & "quotes" \'apostrophe\'</b>';
const quotedId = 'a" data-probe="bad';
const closeTextarea = '</textarea><b data-probe>literal</b>';
const lead = {
    id: quotedId, first_name: markup, last_name: '', email: 'test@example.test',
    phone: markup, company: markup, score: 0, global_unsubscribe: false,
    tags: [{ id: quotedId, name: markup, color: 'red;" data-probe="bad' }],
};

test.beforeEach(async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', profile);
});
async function mockLeads(mockApi, jobs = []) {
    await mockApi('**/api/v1/leads/**', [lead]);
    await mockApi('**/api/v1/tags/', lead.tags);
    await mockApi('**/api/v1/lead-import-jobs/', jobs);
}
async function expectNoInjectedMarkup(page) {
    await expect(page.locator('[data-probe]')).toHaveCount(0);
}

test('shared escape helper handles quotes, entities, null and zero; campaign cards safely render text and IDs', async ({ page, mockApi }) => {
    await mockApi('**/api/v1/campaigns/', [
        { id: quotedId, name: markup, status: 'DRAFT', steps: [{ type: '<b data-probe>' }] },
        { id: 'second', name: 'Other', status: 'ACTIVE', steps: [] },
    ]);
    await page.goto('/campaigns.html');
    await expect(page.locator('.campaign-title').first()).toHaveText(markup);
    await expect(page.locator('#campaign-results-status')).toHaveText('Showing 2 of 2 campaigns.');
    const escaped = await page.evaluate(async () => {
        const { escapeHtml } = await import('/main.js');
        return [escapeHtml('&<>"\''), escapeHtml(null), escapeHtml(undefined), escapeHtml(0), escapeHtml(false)];
    });
    expect(escaped).toEqual(['&amp;&lt;&gt;&quot;&#39;', '', '', '0', 'false']);
    await expect(page.locator('[data-delete-id]').first()).toHaveAttribute('data-delete-id', quotedId);
    await expect(page.locator('.campaign-card a').first()).toHaveAttribute('href', '/campaign-builder.html?id=' + encodeURIComponent(quotedId));
    await expectNoInjectedMarkup(page);
    await page.locator('[data-filter="DRAFT"]').click();
    await expect(page.locator('#campaign-results-status')).toHaveText('Showing 1 of 2 campaigns.');
    await expect(page.locator('[data-filter="DRAFT"]')).toHaveAttribute('aria-pressed', 'true');
    const opener = page.locator('[data-delete-id]');
    await opener.focus();
    await page.keyboard.press('Enter');
    const modal = page.getByRole('dialog', { name: 'Delete Campaign' });
    await expect(modal.getByRole('button', { name: 'Cancel' })).toBeFocused();
    await expect(modal.locator('#delete-campaign-name')).toHaveText(markup);
    await page.keyboard.press('Escape');
    await expect(modal).toBeHidden();
    await expect(opener).toBeFocused();
});

test('lead list and CSV validation errors preserve literal text; edit and error dialogs restore focus', async ({ page, mockApi }) => {
    await mockLeads(mockApi, [{ id: quotedId, filename: markup, total_rows: 1, failed_count: 1, imported_count: 0,
        error_log: [{ row: 2, email: markup, error: markup }] }]);
    await page.goto('/leads.html');
    await expect(page.locator('#leads-table-body')).toContainText(markup);
    await expect(page.locator('#import-history-body')).toContainText(markup);
    await expect(page.locator('[data-edit-lead]')).toHaveAttribute('data-edit-lead', quotedId);
    await expectNoInjectedMarkup(page);
    const edit = page.locator('[data-edit-lead]');
    await edit.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('#lead-email')).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(edit).toBeFocused();
    const errors = page.locator('.view-import-errors-btn');
    await errors.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('#import-errors-body')).toContainText(markup);
    await expectNoInjectedMarkup(page);
    await page.keyboard.press('Escape');
    await expect(errors).toBeFocused();
});

test('async lead filters announce loading, success and failure while preserving existing search', async ({ page, mockApi }) => {
    await mockLeads(mockApi);
    await page.goto('/leads.html');
    await expect(page.locator('#leads-results-status')).toHaveText('Showing 1 of 1 leads.');
    await page.locator('#filter-toggle-btn').click();
    await expect(page.locator('#filter-toggle-btn')).toHaveAttribute('aria-expanded', 'true');
    await page.locator('#status-active').check();
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    await page.route('**/api/v1/leads/?status=active', async route => {
        await pending;
        await route.fulfill({ json: [lead] });
    });
    await page.locator('#lead-search').fill('not present');
    await page.locator('#apply-filters-btn').click();
    await expect(page.locator('#leads-results-status')).toHaveText('Applying filters…');
    await expect(page.locator('#leads-table-body')).toHaveAttribute('aria-busy', 'true');
    release();
    await expect(page.locator('#leads-results-status')).toHaveText('Showing 0 of 1 leads.');
    await expect(page.locator('#leads-table-body')).toHaveAttribute('aria-busy', 'false');
    await mockApi('**/api/v1/leads/?status=unsubscribed', { detail: 'Unavailable' }, { status: 503 });
    await page.locator('#status-unsub').check();
    await page.locator('#apply-filters-btn').click();
    await expect(page.locator('#leads-results-status')).toContainText('Previous results are still shown');
});

test('CSV upload announces queued progress and terminal counts after the modal closes', async ({ page, mockApi }) => {
    await mockLeads(mockApi);
    await mockApi('**/api/v1/leads/preview_csv/', { headers: ['Email'], suggestions: ['email'], fields: ['email'] });
    await mockApi('**/api/v1/leads/import_csv/', { job_id: 'job-1' }, { status: 202 });
    let polls = 0;
    await page.route('**/api/v1/lead-import-jobs/job-1/', route => {
        polls++;
        return route.fulfill({ json: polls === 1
            ? { total_rows: 0, imported_count: 0, failed_count: 0 }
            : { total_rows: 2, imported_count: 1, failed_count: 1 } });
    });
    await page.goto('/leads.html');
    await page.getByRole('button', { name: 'Import CSV' }).click();
    await page.locator('#csv-file').setInputFiles({ name: 'leads.csv', mimeType: 'text/csv', buffer: Buffer.from('email\ntest@example.test\n') });
    await page.locator('#upload-btn').click();
    await expect(page.locator('#csv-mapping')).toBeVisible();
    await page.locator('#upload-btn').click();
    await expect(page.locator('#uploadModal')).toBeHidden();
    const status = page.locator('#import-job-status');
    await expect(status).toHaveAttribute('aria-live', 'polite');
    await expect(status).toContainText('processing');
    await expect(status).toHaveText('CSV import complete: 1 imported, 1 failed (of 2 rows).', { timeout: 10000 });
    expect(polls).toBe(2);
});

async function mockBuilder(mockApi) {
    const sender = { id: quotedId, email: markup, provider: 'CUSTOM' };
    const steps = [
        { type: 'EMAIL', subject: markup, body: closeTextarea },
        { type: 'MANUAL', description: closeTextarea },
        { type: 'LINKEDIN', description: closeTextarea, action: 'MESSAGE' },
        { type: 'SMS', body: closeTextarea },
        { type: 'CALL', description: closeTextarea },
        { type: 'CONDITION_OPEN', condition_time: markup },
        { type: 'WAIT', delay_value: 1, delay_unit: markup },
    ];
    await mockApi('**/api/v1/connected-accounts/', [sender]);
    await mockApi('**/api/v1/campaigns/campaign-id/', { id: 'campaign-id', name: markup, status: 'DRAFT', connected_account: sender, settings: { steps } });
    await mockApi('**/api/v1/leads/', [lead]);
    await mockApi('**/api/v1/email-templates/', [{ id: quotedId, name: markup, subject: markup, body: closeTextarea, usage_count: markup }]);
}
test('builder escapes all saved step text, sender options, template fields and launch summary', async ({ page, mockApi }) => {
    await mockBuilder(mockApi);
    await page.goto('/campaign-builder.html?id=campaign-id');
    for (const [i, id] of [[0, 'ep-body'], [1, 'ep-manual-desc'], [2, 'ep-linkedin-desc'], [3, 'ep-sms-body'], [4, 'ep-call-desc']]) {
        await page.locator(`.flow-node[data-index="${i}"]`).click();
        await expect(page.locator('#' + id)).toHaveValue(closeTextarea);
        await expectNoInjectedMarkup(page);
    }
    await page.locator('.flow-node[data-index="0"]').click();
    await expect(page.locator('#ep-subject')).toHaveValue(markup);
    await expect(page.locator('#sender-account-select')).toHaveValue(quotedId);
    await page.locator('#open-template-library-btn').click();
    await expect(page.locator('.template-item-name')).toHaveText(markup);
    await expect(page.locator('[data-delete-template]')).toHaveAttribute('data-delete-template', quotedId);
    await expectNoInjectedMarkup(page);
    await page.keyboard.press('Escape');
    await expect(page.locator('#open-template-library-btn')).toBeFocused();
    await page.locator('[data-tab="leads"]').click();
    await expect(page.locator('#canvas tbody')).toContainText(markup);
    await expect(page.locator('.lead-select')).toHaveAttribute('value', quotedId);
    await page.locator('[data-tab="launch"]').click();
    await expect(page.locator('#canvas')).toContainText(markup);
    await expectNoInjectedMarkup(page);
});

test('keyboard opens picker, selects an action, cancels template confirmation and provides save feedback', async ({ page, mockApi }) => {
    await mockBuilder(mockApi);
    await page.goto('/campaign-builder.html?id=campaign-id');
    const opener = page.locator('.add-btn[data-insert]').last();
    await opener.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('#close-picker')).toBeFocused();
    await page.keyboard.press('Shift+Tab');
    await expect(page.locator('.step-type[data-type="CALL"]')).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(page.locator('#close-picker')).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(opener).toBeFocused();
    await page.keyboard.press('Enter');
    const choice = page.locator('.step-type[data-type="EMAIL"]');
    await choice.focus();
    await page.keyboard.press('Space');
    await expect(page.locator('#step-picker')).toBeHidden();
    await expect(page.locator('#ep-subject')).toBeVisible();
    const library = page.locator('#open-template-library-btn');
    await library.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('#close-template-library')).toBeFocused();
    await page.locator('[data-delete-template]').focus();
    await page.keyboard.press('Enter');
    const confirmation = page.getByRole('dialog', { name: 'Delete Email Template' });
    await expect(confirmation.getByRole('button', { name: 'Cancel' })).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(page.locator('[data-delete-template]')).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(library).toBeFocused();
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    await page.route('**/api/v1/campaigns/campaign-id/', async route => {
        await pending;
        await route.fulfill({ json: { id: 'campaign-id', steps: [] } });
    });
    await page.keyboard.press('Control+s');
    await expect(page.locator('#campaign-save-status')).toHaveText('Saving campaign…');
    release();
    await expect(page.locator('#campaign-save-status')).toHaveText('Campaign saved.');
    const settings = page.locator('#settings-icon');
    await settings.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('#setting-stop-reply')).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(settings).toBeFocused();
});

test('older filter responses cannot replace a newer result or announcement', async ({ page, mockApi }) => {
    await mockLeads(mockApi);
    await page.goto('/leads.html');
    await page.locator('#filter-toggle-btn').click();
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    await page.route('**/api/v1/leads/?status=active', async route => {
        await pending;
        await route.fulfill({ json: [lead] });
    });
    await mockApi('**/api/v1/leads/?status=unsubscribed', []);
    await page.locator('#status-active').check();
    const request = page.waitForRequest('**/api/v1/leads/?status=active');
    await page.locator('#apply-filters-btn').click();
    await request;
    await page.locator('#status-unsub').check();
    await page.locator('#apply-filters-btn').click();
    await expect(page.locator('#leads-results-status')).toHaveText('Showing 0 of 0 leads.');
    const response = page.waitForResponse('**/api/v1/leads/?status=active');
    release();
    await response;
    await expect(page.locator('#leads-table-body')).toContainText('No matching leads found');
    await expect(page.locator('#leads-results-status')).toHaveText('Showing 0 of 0 leads.');
});

test('lead form announces save pending and validation failure without injecting returned error text', async ({ page, mockApi }) => {
    await mockLeads(mockApi);
    await page.goto('/leads.html');
    await page.locator('#add-lead-btn').click();
    await page.locator('#lead-email').fill('new@example.test');
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    await page.route('**/api/v1/leads/', async route => {
        if (route.request().method() !== 'POST') return route.fallback();
        await pending;
        await route.fulfill({ status: 400, json: { email: [markup] } });
    });
    await page.locator('#save-lead-btn').click();
    await expect(page.locator('#lead-save-status')).toHaveText('Saving lead…');
    release();
    await expect(page.locator('#lead-save-status')).toHaveText('Lead was not saved.');
    await expect(page.locator('#lead-form-error')).toContainText(markup);

    // Verify the invalid email field is accessible.
    const emailInput = page.locator('#lead-email');
    const emailError = page.locator('#lead-email-error');

    await expect(emailInput).toHaveAttribute('aria-invalid', 'true');
    await expect(emailInput).toHaveAttribute('aria-describedby', 'lead-email-error');
    await expect(emailError).toHaveText(markup);

    // Correct the email and verify the invalid state is cleared.
    await emailInput.fill('corrected@example.test');

    await expect(emailInput).toHaveAttribute('aria-invalid', 'false');
    await expect(emailInput).not.toHaveClass(/is-invalid/);
    await expect(emailError).toBeEmpty();
    await expect(page.locator('#lead-form-error')).toBeHidden();

    await expectNoInjectedMarkup(page);
});

test('deleting a sequence step asks for confirmation in an accessible dialog', async ({ page, mockApi }) => {
    await mockBuilder(mockApi);
    await page.goto('/campaign-builder.html?id=campaign-id');
    const stepNodes = page.locator('.flow-node[data-index]');
    await expect(stepNodes.first()).toBeVisible();
    const initialCount = await stepNodes.count();
    const deleteButton = stepNodes.first().locator('[data-delete]');
    await deleteButton.focus();
    await page.keyboard.press('Enter');
    const dialog = page.getByRole('dialog', { name: 'Confirm action' });
    await expect(dialog).toBeVisible();
    await expect(dialog.locator('#confirmActionMessage')).toHaveText('Delete this step?');
    await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(stepNodes).toHaveCount(initialCount);
    await deleteButton.click();
    await dialog.getByRole('button', { name: 'Delete' }).click();
    await expect(dialog).toBeHidden();
    await expect(stepNodes).toHaveCount(initialCount - 1);
});

test('builder top bar exposes a named back link and keyboard tabs', async ({ page, mockApi }) => {
    await mockBuilder(mockApi);
    await page.goto('/campaign-builder.html?id=campaign-id');
    await expect(page.getByRole('link', { name: 'Back to campaigns' })).toHaveAttribute('href', '/campaigns.html');
    const tabs = page.getByRole('tablist', { name: 'Campaign builder sections' });
    const sequence = tabs.getByRole('tab', { name: 'Sequence' });
    const leads = tabs.getByRole('tab', { name: 'Lead list' });
    const launch = tabs.getByRole('tab', { name: 'Launch' });
    await expect(page.locator('.flow-node[data-index]')).toHaveCount(7);
    await expect(sequence).toHaveAttribute('aria-selected', 'true');

    // Arrow keys move focus without opening a tab.
    await sequence.focus();
    await page.keyboard.press('ArrowLeft');
    await expect(launch).toBeFocused();
    await page.keyboard.press('Home');
    await page.keyboard.press('ArrowRight');
    await expect(leads).toBeFocused();
    await expect(sequence).toHaveAttribute('aria-selected', 'true');

    await page.keyboard.press('Enter');
    await expect(page.getByRole('tabpanel', { name: 'Lead list' })).toContainText('Select leads for this campaign');
    await expect(leads).toHaveAttribute('aria-selected', 'true');
    await expect(leads).toHaveAttribute('tabindex', '0');
    await expect(sequence).toHaveAttribute('aria-selected', 'false');
    await expect(sequence).toHaveAttribute('tabindex', '-1');

    await page.keyboard.press('End');
    await page.keyboard.press('Space');
    await expect(page.getByRole('tabpanel', { name: 'Launch' })).toContainText('Launch campaign');
    await expect(launch).toBeFocused();
});

test('builder steps open from the keyboard and their icon buttons are named', async ({ page, mockApi }) => {
    await mockBuilder(mockApi);
    await page.goto('/campaign-builder.html?id=campaign-id');
    const canvas = page.locator('#canvas');
    const email = canvas.getByRole('button', { name: /^Edit step 1: Email/ });
    const manual = canvas.getByRole('button', { name: /^Edit step 2:/ });
    await email.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('#ep-body')).toBeVisible();
    await expect(email).toHaveAttribute('aria-pressed', 'true');
    await expect(email).toBeFocused();
    await manual.focus();
    await page.keyboard.press('Space');
    await expect(page.locator('#ep-manual-desc')).toBeVisible();
    await expect(manual).toBeFocused();
    await expect(email).toHaveAttribute('aria-pressed', 'false');
    await canvas.getByRole('button', { name: /^Edit step 6: Opened email/ }).press('Enter');
    await expect(page.locator('#ep-cond-time')).toBeVisible();

    for (const name of ['Delete step 1', 'Delete step 6', 'Add step before step 1', 'Add step at the end',
        'Add step to Yes branch of step 6', 'Add step to No branch of step 6']) {
        await expect(canvas.getByRole('button', { name, exact: true })).toHaveAttribute('type', 'button');
    }
});

test('builder step fields have labels and merge tags work from the keyboard', async ({ page, mockApi }) => {
    await mockBuilder(mockApi);
    await page.goto('/campaign-builder.html?id=campaign-id');
    const fields = [
        [0, { 'Sender for email steps': 'sender-account-select', 'Insert Tag': 'merge-tag-select', Subject: 'ep-subject', Body: 'ep-body' }],
        [1, { 'Task description': 'ep-manual-desc' }],
        [2, { 'Action type': 'ep-linkedin-action', 'Action notes': 'ep-linkedin-desc' }],
        [3, { 'Message body': 'ep-sms-body' }],
        [4, { 'Call script / notes': 'ep-call-desc' }],
        [5, { 'Check within': 'ep-cond-time' }],
        [6, { 'Wait duration': 'ep-delay-val', 'Wait duration unit': 'ep-delay-unit' }],
    ];
    const panel = page.locator('#editor-content');
    for (const [index, labels] of fields) {
        await page.locator(`.flow-node[data-index="${index}"] .node-select`).press('Enter');
        for (const [label, id] of Object.entries(labels)) {
            await expect(panel.getByLabel(label, { exact: true })).toHaveAttribute('id', id);
        }
    }
    for (const [index, id] of [[0, 'ep-body'], [3, 'ep-sms-body']]) {
        await page.locator(`.flow-node[data-index="${index}"] .node-select`).press('Enter');
        const field = page.locator('#' + id);
        await field.fill('');
        await panel.getByRole('group', { name: 'Merge Tags' }).getByRole('button', { name: '{{firstName}}' }).press('Enter');
        await expect(field).toHaveValue('{{firstName}}');
        await expect(field).toBeFocused();
    }
});
