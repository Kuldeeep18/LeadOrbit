const { test, expect, signedIn } = require('./fixtures');

const user = { id: 'manager', email: 'manager@example.test', role: 'MANAGER', is_active: true, is_email_verified: true, organization: { id: 'org', name: 'Example Workspace' } };
const sender = { id: 'sender-account', email: 'sender@example.test', provider: 'CUSTOM' };
const step = { id: 'saved-step', step_order: 1, channel_type: 'EMAIL', template_subject: 'Hello {{firstName}}', template_body: 'Hello {{company}}', delay_minutes: 0 };
const campaign = {
    id: 'campaign-id', name: 'Preview campaign', status: 'DRAFT',
    connected_account: sender, enrolled_lead_ids: [],
    steps: [step],
    settings: { steps: [{ type: 'EMAIL', subject: step.template_subject, body: step.template_body }] },
};

async function mockBuilder(page, mockApi, profile = user) {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', profile);
    await mockApi('**/api/v1/connected-accounts/', [sender]);
    await mockApi('**/api/v1/campaigns/campaign-id/', campaign);
}

test('manager previews and test-sends a saved email step with edited sample values', async ({ page, mockApi }) => {
    await mockBuilder(page, mockApi);
    const requests = [];
    let testSends = 0;
    await page.route('**/api/v1/campaigns/campaign-id/preview-step/', route => {
        const payload = route.request().postDataJSON();
        requests.push(payload);
        return route.fulfill({ json: {
            step_id: step.id, subject: '[TEST] Hello ' + (payload.sample_lead.first_name || 'friend'),
            preview_html: '<p>Rendered sample body</p>', text: 'Rendered sample body',
            recipient: user.email, sender: sender.email, can_send: true, preview_digest: 'a'.repeat(64),
        } });
    });
    await page.route('**/api/v1/campaigns/campaign-id/test-send/', route => {
        testSends++;
        const payload = route.request().postDataJSON();
        expect(payload.step_id).toBe(step.id);
        expect(payload.sample_lead.first_name).toBe('');
        expect(payload.preview_digest).toBe('a'.repeat(64));
        expect(payload).not.toHaveProperty('recipient');
        return route.fulfill({ json: { detail: 'Test email sent to your verified email address.' } });
    });
    await page.goto('/campaign-builder.html?id=campaign-id');
    await page.locator('.flow-node[data-index="0"]').click();
    await page.getByRole('button', { name: 'Preview / Send Test' }).click();
    await expect(page.locator('#step-preview-subject')).toHaveText('[TEST] Hello Alex');
    expect(requests[0].step_id).toBe(step.id);
    await expect(page.locator('#step-preview-recipient')).toHaveText(user.email);
    await expect(page.locator('#step-preview-frame')).toHaveAttribute('sandbox', '');
    await page.locator('#preview-first-name').fill('');
    await expect(page.locator('#step-preview-send')).toBeDisabled();
    await page.getByRole('button', { name: 'Render preview' }).click();
    await expect(page.locator('#step-preview-subject')).toHaveText('[TEST] Hello friend');
    await page.getByRole('button', { name: 'Send test email' }).click();
    await expect(page.locator('#step-preview-status')).toHaveText('Test email sent to your verified email address.');
    expect(testSends).toBe(1);
});

test('unsaved subject edits do not preview, mutate or send an old saved step', async ({ page, mockApi }) => {
    await mockBuilder(page, mockApi);
    const writes = [];
    page.on('request', request => {
        if (request.url().includes('/api/v1/campaigns/') && request.method() !== 'GET') writes.push(request.url());
    });
    await page.goto('/campaign-builder.html?id=campaign-id');
    await page.locator('.flow-node[data-index="0"]').click();
    await page.locator('#ep-subject').fill('Unsaved change');
    await page.getByRole('button', { name: 'Preview / Send Test' }).click();
    await expect(page.locator('#step-preview-status')).toContainText('Save the sequence first');
    await expect(page.locator('#step-preview-send')).toBeDisabled();
    expect(writes).toEqual([]);
});

test('ordinary members cannot open the preview or send modal', async ({ page, mockApi }) => {
    await mockBuilder(page, mockApi, { ...user, role: 'MEMBER' });
    await page.goto('/campaign-builder.html?id=campaign-id');
    await page.locator('.flow-node[data-index="0"]').click();
    await expect(page.locator('#ep-subject')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Preview / Send Test' })).toHaveCount(0);
});
