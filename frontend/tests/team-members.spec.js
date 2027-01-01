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

const adminOnlyControls = [
    '#org-name', '#gemini-api-key', '#clear-gemini-key-btn', '#enable-ai-personalization',
    '#webhook-url', '#webhook-secret', '#clear-webhook-secret-btn',
    '#custom-tracking-domain', '#verify-tracking-domain-btn', '#clear-tracking-domain-btn',
];

/** Mock the profile API with the server's rule: only admins may send organization settings. */
async function mockProfile(page, mockApi, user, { failSettingsLoad = false } = {}) {
    const patches = [];
    let current = { organization, ...user };
    let loads = 0;
    await signedIn(page);
    await mockApi('**/api/v1/connected-accounts/', []);
    await mockApi('**/api/v1/auth/team-members/', []);
    await page.route('**/api/v1/auth/me/', async route => {
        const request = route.request();
        if (request.method() !== 'PATCH') {
            // The shell (main.js) loads the profile first, the settings page second.
            loads += 1;
            if (failSettingsLoad && loads === 2) return route.fulfill({ status: 500, json: {} });
            return route.fulfill({ json: current });
        }
        const { new_password, current_password, ...orgSettings } = request.postDataJSON();
        patches.push(request.postDataJSON());
        if (user.role !== 'ADMIN' && Object.keys(orgSettings).length) {
            return route.fulfill({ status: 403, json: { detail: 'Only organization admins can update organization settings.' } });
        }
        if (orgSettings.organization_name) {
            current = { ...current, organization: { ...organization, name: orgSettings.organization_name } };
        }
        return route.fulfill({ json: current });
    });
    await page.goto('/settings.html');
    // Both the shell and the settings page fill the form; wait for both before typing.
    await expect(page.locator('.user-display-name').first()).toHaveText(user.email);
    await expect(page.locator('#custom-mailbox-section:visible, #custom-mailbox-restricted-notice:visible')).toHaveCount(1);
    await expect(page.locator('#org-name')).toHaveValue(organization.name);
    return patches;
}

async function changePassword(page) {
    await page.locator('#current-password').fill('OldPassword!721');
    await page.locator('#new-password').fill('NewPassword!721');
    await page.locator('#save-profile-btn').click();
    await expect(page.locator('#profile-save-status')).toHaveText('Settings saved.');
}

const passwordOnly = { new_password: 'NewPassword!721', current_password: 'OldPassword!721' };

for (const role of ['MEMBER', 'MANAGER']) {
    test(`${role} can change their password but not organization settings`, async ({ page, mockApi }) => {
        const patches = await mockProfile(page, mockApi, { ...member, role });
        await changePassword(page);
        expect(patches).toEqual([passwordOnly]);
        for (const selector of adminOnlyControls) await expect(page.locator(selector)).toBeDisabled();
        await expect(page.locator('#org-settings-restricted-notice')).toBeVisible();
        await expect(page.locator('#copy-org-id-btn')).toBeEnabled();
    });
}

test('a failed profile load keeps organization settings locked and out of a password change', async ({ page, mockApi }) => {
    const user = { ...member, organization: { ...organization, enable_ai_personalization: false } };
    const patches = await mockProfile(page, mockApi, user, { failSettingsLoad: true });
    // The shell shows AI as off, while the settings page still assumes its default of on.
    await expect(page.locator('#enable-ai-personalization')).not.toBeChecked();
    await changePassword(page);
    expect(patches).toEqual([passwordOnly]);
    for (const selector of adminOnlyControls) await expect(page.locator(selector)).toBeDisabled();
});

test('text typed before the settings lock stays out of a password change', async ({ page, mockApi }) => {
    const patches = await mockProfile(page, mockApi, member);
    // Same state as typing into these fields while the profile is still loading.
    await page.evaluate(() => {
        const typed = {
            'org-name': 'Typed name', 'gemini-api-key': 'typed-key', 'webhook-url': 'https://example.com/hook',
            'webhook-secret': 'typed-secret', 'custom-tracking-domain': 'track.example.com',
        };
        for (const [id, value] of Object.entries(typed)) document.getElementById(id).value = value;
    });
    await changePassword(page);
    expect(patches).toEqual([passwordOnly]);
});

test('ADMIN sends a changed organization name once', async ({ page, mockApi }) => {
    const patches = await mockProfile(page, mockApi, admin);
    for (const selector of adminOnlyControls) await expect(page.locator(selector)).toBeEnabled();
    await expect(page.locator('#org-settings-restricted-notice')).toBeHidden();
    await page.locator('#org-name').fill('Renamed organization');
    await page.locator('#save-profile-btn').click();
    await expect(page.locator('#profile-save-status')).toHaveText('Settings saved.');
    expect(patches).toEqual([{ organization_name: 'Renamed organization' }]);
    // The new name is now the remembered one, so a later save leaves it out.
    await changePassword(page);
    await expect.poll(() => patches.length).toBe(2);
    expect(patches[1]).toEqual(passwordOnly);
});
