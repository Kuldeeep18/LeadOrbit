const { test, expect, signedIn } = require('./fixtures');

const user = {
    id: 'manager',
    email: 'manager@example.test',
    role: 'MANAGER',
    is_active: true,
    is_email_verified: true,
    organization: { id: 'org', name: 'Example Workspace' },
};
const sender = { id: 'sender-account', email: 'sender@example.test', provider: 'CUSTOM' };
const campaign = {
    id: 'campaign-id',
    name: 'Template Test Campaign',
    status: 'DRAFT',
    connected_account: sender,
    enrolled_lead_ids: [],
    steps: [{ id: 'step-1', step_order: 1, channel_type: 'EMAIL', template_subject: 'Intro Email', template_body: 'Hi {{firstName}}', delay_minutes: 0 }],
    settings: { steps: [{ type: 'EMAIL', subject: 'Intro Email', body: 'Hi {{firstName}}' }] },
};

async function openBuilder(page, mockApi) {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', user);
    await mockApi('**/api/v1/connected-accounts/', [sender]);
    await mockApi('**/api/v1/campaigns/campaign-id/', campaign);
    await page.goto('/campaign-builder.html?id=campaign-id');
    await page.locator('.flow-node[data-index="0"]').click();
}

test('save-as-template opens accessible modal, validates blank names, and saves template', async ({ page, mockApi }) => {
    await openBuilder(page, mockApi);

    let postCount = 0;
    let savedPayload = null;
    await page.route('**/api/v1/email-templates/', async route => {
        if (route.request().method() !== 'POST') return route.fallback();
        postCount += 1;
        savedPayload = route.request().postDataJSON();
        return route.fulfill({
            status: 201,
            contentType: 'application/json',
            body: JSON.stringify({ id: 'tpl-1', ...savedPayload }),
        });
    });

    const saveBtn = page.locator('#save-template-btn');
    await saveBtn.focus();
    await page.keyboard.press('Enter');

    const modal = page.getByRole('dialog', { name: 'Save Email Template' });
    const nameInput = modal.locator('#template-name-input');
    await expect(modal).toBeVisible();
    await expect(nameInput).toBeFocused();
    await expect(nameInput).toHaveValue('Intro Email');

    // Escape closes modal and restores focus to opener
    await page.keyboard.press('Escape');
    await expect(modal).toBeHidden();
    await expect(saveBtn).toBeFocused();

    // Reopen and test whitespace-only validation
    await saveBtn.click();
    await expect(nameInput).toBeFocused();
    await nameInput.fill('   ');
    await modal.getByRole('button', { name: 'Save Template' }).click();

    await expect(modal).toBeVisible();
    await expect(nameInput).toHaveAttribute('aria-invalid', 'true');
    await expect(modal.locator('#template-name-error')).toHaveText('Please enter a template name.');
    expect(postCount).toBe(0);

    // Valid name submits and closes modal
    await nameInput.fill('  Warm Intro Template  ');
    await expect(nameInput).not.toHaveAttribute('aria-invalid', 'true');
    await modal.getByRole('button', { name: 'Save Template' }).click();

    await expect(modal).toBeHidden();
    await expect(saveBtn).toBeFocused();
    expect(postCount).toBe(1);
    expect(savedPayload).toEqual({
        name: 'Warm Intro Template',
        subject: 'Intro Email',
        body: 'Hi {{firstName}}',
        category: 'general',
    });
    await expect(page.locator('#campaign-save-status')).toHaveText('Template saved.');
});

test('saveCurrentStepAsTemplate and persistCampaign surface DRF field validation errors', async ({ page, mockApi }) => {
    await openBuilder(page, mockApi);

    await page.route('**/api/v1/email-templates/', async route => {
        if (route.request().method() !== 'POST') return route.fallback();
        return route.fulfill({
            status: 400,
            contentType: 'application/json',
            body: JSON.stringify({ name: ['Template with this name already exists.'] }),
        });
    });

    await page.locator('#save-template-btn').click();
    const modal = page.getByRole('dialog', { name: 'Save Email Template' });
    await modal.locator('#template-name-input').fill('Duplicate Name');
    await modal.getByRole('button', { name: 'Save Template' }).click();
    await expect(page.locator('#campaign-save-status')).toContainText('name: Template with this name already exists.');

    await page.route('**/api/v1/campaigns/campaign-id/', async route => {
        if (route.request().method() !== 'PATCH') return route.fallback();
        return route.fulfill({
            status: 400,
            contentType: 'application/json',
            body: JSON.stringify({ name: ['Campaign name cannot be blank.'] }),
        });
    });

    await page.locator('#next-step-btn').click();
    await expect(page.locator('#campaign-save-status')).toContainText('name: Campaign name cannot be blank.');
});
