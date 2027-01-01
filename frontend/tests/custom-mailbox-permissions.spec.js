const { test, expect, signedIn } = require('./fixtures');

const organization = { id: 'org-1', name: 'Test Organization' };
const admin = { id: 'admin-1', email: 'admin@example.test', role: 'ADMIN', is_active: true, is_email_verified: true };
const manager = { id: 'manager-1', email: 'manager@example.test', role: 'MANAGER', is_active: true, is_email_verified: true };
const member = { id: 'member-1', email: 'member@example.test', role: 'MEMBER', is_active: true, is_email_verified: true };

const memberOwnedAccount = {
    id: 'acc-1',
    email: 'member@example.test',
    provider: 'GOOGLE',
    provider_display: 'Google',
    connected: true,
    supports_smtp: false,
    supports_imap: false,
};

test('ADMIN sees custom mailbox creation and test controls', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', { ...admin, organization });
    await mockApi('**/api/v1/connected-accounts/', []);
    await mockApi('**/api/v1/auth/team-members/', [admin, manager, member]);

    await page.goto('/settings.html');

    await expect(page.locator('#custom-mailbox-section')).toBeVisible();
    await expect(page.locator('#test-custom-mailbox-btn')).toBeVisible();
    await expect(page.locator('#save-custom-mailbox-btn')).toBeVisible();
    await expect(page.locator('#custom-mailbox-restricted-notice')).toBeHidden();
    await expect(page.locator('#google-connect-btn')).toBeVisible();
});

test('MANAGER sees custom mailbox creation and test controls', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', { ...manager, organization });
    await mockApi('**/api/v1/connected-accounts/', []);

    await page.goto('/settings.html');

    await expect(page.locator('#custom-mailbox-section')).toBeVisible();
    await expect(page.locator('#test-custom-mailbox-btn')).toBeVisible();
    await expect(page.locator('#save-custom-mailbox-btn')).toBeVisible();
    await expect(page.locator('#custom-mailbox-restricted-notice')).toBeHidden();
    await expect(page.locator('#google-connect-btn')).toBeVisible();
});

test('MEMBER cannot see custom mailbox controls but can still view permitted accounts and Google OAuth', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', { ...member, organization });
    await mockApi('**/api/v1/connected-accounts/', [memberOwnedAccount]);

    await page.goto('/settings.html');

    await expect(page.locator('#custom-mailbox-section')).toBeHidden();
    await expect(page.locator('#test-custom-mailbox-btn')).toBeHidden();
    await expect(page.locator('#save-custom-mailbox-btn')).toBeHidden();
    await expect(page.locator('#custom-mailbox-restricted-notice')).toBeVisible();
    await expect(page.locator('#custom-mailbox-restricted-notice')).toHaveText(
        'Custom mailbox setup requires an organization Manager or Admin.'
    );
    await expect(page.locator('#connected-accounts-list')).toContainText(memberOwnedAccount.email);
    await expect(page.locator('#google-connect-btn')).toBeVisible();
});

test('missing role in /auth/me/ does not expose custom mailbox controls', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', { id: 'user-no-role', email: 'norole@example.test', organization });
    await mockApi('**/api/v1/connected-accounts/', []);

    await page.goto('/settings.html');

    await expect(page.locator('#custom-mailbox-section')).toBeHidden();
    await expect(page.locator('#custom-mailbox-restricted-notice')).toBeVisible();
});

test('failed /auth/me/ request does not expose custom mailbox controls', async ({ page, mockApi }) => {
    await signedIn(page);
    await page.route('**/api/v1/auth/me/', route =>
        route.fulfill({ status: 500, json: { detail: 'Server error' } })
    );
    await mockApi('**/api/v1/connected-accounts/', []);

    await page.goto('/settings.html');

    await expect(page.locator('#custom-mailbox-section')).toBeHidden();
    await expect(page.locator('#custom-mailbox-restricted-notice')).toBeVisible();
});

test('disconnected Google accounts show a reconnect warning instead of Active', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', { ...member, organization });
    await mockApi('**/api/v1/connected-accounts/', [
        {
            ...memberOwnedAccount,
            id: 'acc-disconnected',
            email: 'disconnected@example.test',
            oauth_health_status: 'DISCONNECTED',
        },
        {
            ...memberOwnedAccount,
            id: 'acc-pending',
            email: 'pending@example.test',
            oauth_health_status: 'DISCONNECTED_PENDING',
        },
        {
            ...memberOwnedAccount,
            id: 'acc-healthy',
            email: 'healthy@example.test',
            oauth_health_status: 'HEALTHY',
        },
    ]);

    await page.goto('/settings.html');

    const accountList = page.locator('#connected-accounts-list');
    await expect(accountList).toContainText('disconnected@example.test');
    await expect(accountList.getByText('Reconnect needed')).toHaveCount(2);
    await expect(accountList.getByText('Reconnect required')).toHaveCount(2);
    await expect(accountList.getByText('Active')).toHaveCount(1);
});
