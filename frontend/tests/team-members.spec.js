const { test, expect, signedIn, signedOut } = require('./fixtures');

const admin = { id: 'admin', email: 'admin@example.test', role: 'ADMIN', is_active: true, is_email_verified: true };
const member = { id: 'member', email: 'member@example.test', role: 'MEMBER', is_active: true, is_email_verified: true };
const organization = { id: 'org', name: 'Test organization' };

test('organization administrators can invite, change roles and deactivate', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', { ...admin, organization });
    await mockApi('**/api/v1/connected-accounts/', []);
    let members = [admin, member];
    await page.route('**/api/v1/auth/team-members/**', async route => {
        const request = route.request();
        const path = new URL(request.url()).pathname;
        if (path.endsWith('/invite/')) {
            expect(request.postDataJSON()).toEqual({ email: 'new@example.test', role: 'MEMBER' });
            return route.fulfill({ status: 202, json: { detail: 'If the email is eligible, an invitation has been sent.' } });
        }
        if (request.method() === 'PATCH') {
            expect(request.postDataJSON()).toEqual({ role: 'MANAGER' });
            members = [admin, { ...member, role: 'MANAGER' }];
            return route.fulfill({ json: members[1] });
        }
        if (path.endsWith('/deactivate/')) {
            members = [admin, { ...members[1], is_active: false }];
            return route.fulfill({ json: members[1] });
        }
        return route.fulfill({ json: members });
    });
    await page.goto('/settings.html');
    const section = page.locator('#team-members-section');
    await expect(section).toBeVisible();
    const adminRow = section.getByRole('row').filter({ hasText: admin.email });
    await expect(adminRow.getByRole('button', { name: 'Deactivate' })).toBeDisabled();
    const memberRow = section.getByRole('row').filter({ hasText: member.email });
    await memberRow.getByRole('combobox').selectOption('MANAGER');
    await memberRow.getByRole('button', { name: 'Save role' }).click();
    await expect(page.locator('#team-status')).toHaveText('Member role updated.');
    await page.locator('#team-invite-email').fill('new@example.test');
    await section.getByRole('button', { name: 'Send invitation' }).click();
    await expect(page.locator('#team-status')).toContainText('invitation has been sent');
    // The native confirmation is a fallback when the Bootstrap CDN is unreachable.
    page.once('dialog', dialog => dialog.accept());
    await memberRow.getByRole('button', { name: 'Deactivate' }).click();
    if (await page.locator('#dynamicConfirmBtn').count()) {
        await page.locator('#dynamicConfirmBtn').click();
    }
    await expect(memberRow).toContainText('Inactive');
});

test('organization members cannot see team management or fetch the team list', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', { ...member, organization });
    await mockApi('**/api/v1/connected-accounts/', []);
    let requestedTeam = false;
    page.on('request', request => {
        if (request.url().includes('/auth/team-members/')) requestedTeam = true;
    });
    await page.goto('/settings.html');
    await expect(page.locator('#profile-email')).toHaveValue(member.email);
    await expect(page.locator('#team-members-section')).toBeHidden();
    expect(requestedTeam).toBe(false);
});

test('invite acceptance uses a fragment token and requires matching passwords', async ({ page }) => {
    await signedOut(page);
    await page.route('**/api/v1/auth/accept-invite/', async route => {
        expect(route.request().postDataJSON()).toEqual({ token: 'signed-test-token', password: 'ExamplePassword!721' });
        return route.fulfill({ status: 201, json: { detail: 'Invitation accepted. You can now sign in.' } });
    });
    await page.goto('/accept-invite.html#token=signed-test-token');
    await expect(page.locator('#accept-invite-form')).toBeVisible();
    await expect(page).toHaveURL(/accept-invite\.html$/);
    await page.locator('#invite-password').fill('ExamplePassword!721');
    await page.locator('#invite-password-confirm').fill('DifferentPassword!');
    await page.getByRole('button', { name: 'Accept invitation' }).click();
    await expect(page.locator('#invite-status')).toHaveText('Passwords do not match.');
    await page.locator('#invite-password-confirm').fill('ExamplePassword!721');
    await page.getByRole('button', { name: 'Accept invitation' }).click();
    await expect(page.locator('#invite-status')).toHaveText('Invitation accepted. You can now sign in.');
    await expect(page.locator('#accept-invite-form')).toBeHidden();
});

test('a stalled invitation request lets the invitee retry after timeout', async ({ page }) => {
    await signedOut(page);
    await page.clock.install();
    await page.route('**/api/v1/auth/accept-invite/', () => {
        // Leave the request pending until the client aborts it.
    });
    await page.goto('/accept-invite.html#token=signed-test-token');
    await page.locator('#invite-password').fill('ExamplePassword!721');
    await page.locator('#invite-password-confirm').fill('ExamplePassword!721');
    const button = page.locator('#accept-button');
    await button.click();
    await expect(button).toBeDisabled();

    await page.clock.fastForward(20000);
    await expect(page.locator('#invite-status')).toContainText('Request timed out');
    await expect(button).toBeEnabled();
});
