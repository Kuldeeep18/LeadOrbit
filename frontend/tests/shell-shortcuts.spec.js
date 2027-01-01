const { test, expect, DASHBOARD, signedIn } = require('./fixtures');

const profile = {
    id: 'owner', email: 'owner@example.test', role: 'ADMIN',
    is_active: true, is_email_verified: true,
    organization: { id: 'org', name: 'Example Workspace' },
};

const rolelessProfile = {
    id: 'member', email: 'member@example.test',
    is_active: true, is_email_verified: true,
    organization: { id: 'org', name: 'Example Workspace' },
};

async function mockDashboard(mockApi, me = profile) {
    await mockApi('**/api/v1/auth/me/', me);
    await mockApi('**/api/v1/analytics/dashboard/', DASHBOARD);
}

test('Ctrl/Cmd+T is left to the browser while Alt+T toggles the theme', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockDashboard(mockApi);
    await page.goto('/dashboard.html');

    await expect(page.locator('#shortcutsHelpModal')).toBeAttached();
    const help = page.locator('#shortcutsHelpModal');
    await expect(help).toContainText('Alt + T');
    await expect(help).not.toContainText('Ctrl/Cmd + T');

    const initialTheme = await page.evaluate(() =>
        document.documentElement.getAttribute('data-theme'));
    const dispatchKey = (init) => page.evaluate(({ key, code, ctrlKey = false, metaKey = false, altKey = false }) => {
        const event = new KeyboardEvent('keydown', {
            key, code, ctrlKey, metaKey, altKey, bubbles: true, cancelable: true,
        });
        document.dispatchEvent(event);
        return {
            defaultPrevented: event.defaultPrevented,
            theme: document.documentElement.getAttribute('data-theme'),
        };
    }, init);

    const ctrlT = await dispatchKey({ key: 't', code: 'KeyT', ctrlKey: true });
    expect(ctrlT.defaultPrevented).toBe(false);
    expect(ctrlT.theme).toBe(initialTheme);

    const metaT = await dispatchKey({ key: 't', code: 'KeyT', metaKey: true });
    expect(metaT.defaultPrevented).toBe(false);
    expect(metaT.theme).toBe(initialTheme);

    const altT = await dispatchKey({ key: 't', code: 'KeyT', altKey: true });
    const toggledTheme = initialTheme === 'dark' ? 'light' : 'dark';
    expect(altT.defaultPrevented).toBe(true);
    expect(altT.theme).toBe(toggledTheme);
    await expect.poll(() => page.evaluate(() => localStorage.getItem('theme'))).toBe(toggledTheme);

    // macOS U.S. layout: Option+T reports key '†' for the same physical key.
    const optionT = await dispatchKey({ key: '†', code: 'KeyT', altKey: true });
    expect(optionT.defaultPrevented).toBe(true);
    expect(optionT.theme).toBe(initialTheme);
});

test('missing user role falls back to MEMBER in settings', async ({ page, mockApi }) => {
    let meRequests = 0;
    await page.route('**/api/v1/auth/me/', route => {
        meRequests += 1;
        return route.fulfill({
            status: 200, contentType: 'application/json', body: JSON.stringify(rolelessProfile),
        });
    });
    await signedIn(page);
    await mockApi('**/api/v1/connected-accounts/', []);
    await page.goto('/settings.html');

    await expect(page.locator('#profile-role')).toHaveValue('MEMBER');
    // Both writers ask for the profile: the shell on module evaluation and the
    // settings handler on DOMContentLoaded. If only one ran, the other could
    // regress to ADMIN without this test noticing.
    await expect.poll(() => meRequests).toBeGreaterThanOrEqual(2);
});

test('shell role fallback is checked without the settings handler', async ({ page, mockApi }) => {
    let meRequests = 0;
    let releaseSettingsRequest;
    await page.route('**/api/v1/auth/me/', async route => {
        meRequests += 1;
        if (meRequests === 1) {
            return route.fulfill({
                status: 200, contentType: 'application/json', body: JSON.stringify(rolelessProfile),
            });
        }
        // Hold the settings handler's request so the value can only come from
        // the shell writer, then answer it with a distinct role.
        await new Promise(resolve => { releaseSettingsRequest = resolve; });
        return route.fulfill({
            status: 200, contentType: 'application/json',
            body: JSON.stringify({ ...rolelessProfile, role: 'ANALYST' }),
        });
    });
    await signedIn(page);
    await mockApi('**/api/v1/connected-accounts/', []);
    await page.goto('/settings.html');

    await expect(page.locator('#profile-role')).toHaveValue('MEMBER');
    await expect.poll(() => meRequests).toBeGreaterThanOrEqual(2);
    releaseSettingsRequest();
    await expect(page.locator('#profile-role')).toHaveValue('ANALYST');
});

test('shortcuts modal retry loop stops on pages without a sidebar', async ({ page, mockApi }) => {
    await page.addInitScript(() => {
        window.__shortcutRetryTimers = 0;
        const originalSetTimeout = window.setTimeout;
        window.setTimeout = function (callback, delay, ...args) {
            if (typeof callback === 'function' && callback.name === 'injectShortcutsModal') {
                window.__shortcutRetryTimers += 1;
            }
            return originalSetTimeout.call(this, callback, delay, ...args);
        };
    });
    await signedIn(page);
    await mockApi('**/api/v1/auth/me/', profile);
    await page.goto('/campaign-builder.html');
    await page.waitForTimeout(750);

    const retryTimers = await page.evaluate(() => window.__shortcutRetryTimers);
    expect(retryTimers).toBeGreaterThan(0);
    expect(retryTimers).toBeLessThanOrEqual(5);
});

test('Escape inside the shortcuts modal leaves the sidebar open', async ({ page, mockApi }) => {
    await page.setViewportSize({ width: 500, height: 800 });
    await signedIn(page);
    await mockDashboard(mockApi);
    await page.goto('/dashboard.html');

    const sidebar = page.locator('aside.sidebar');
    await page.locator('#hamburger-btn').click();
    await expect(sidebar).toHaveClass(/sidebar-open/);

    await page.locator('#shortcut-trigger-btn').click();
    const help = page.locator('#shortcutsHelpModal');
    // The close button is focused once the modal has finished opening, which is
    // also when Bootstrap starts honouring Escape.
    await expect(page.locator('#shortcutsHelpModal .btn-close')).toBeFocused();
    await page.keyboard.press('Escape');

    await expect(help).toBeHidden();
    await expect(sidebar).toHaveClass(/sidebar-open/);
});

test('mobile sidebar toggle keeps aria-expanded in sync and closes on Escape', async ({ page, mockApi }) => {
    await page.setViewportSize({ width: 500, height: 800 });
    await signedIn(page);
    await mockDashboard(mockApi);
    await page.goto('/dashboard.html');

    const hamburger = page.locator('#hamburger-btn');
    const sidebar = page.locator('aside.sidebar');
    const overlay = page.locator('#sidebar-overlay');

    await expect(hamburger).toHaveAttribute('aria-expanded', 'false');
    await hamburger.click();
    await expect(hamburger).toHaveAttribute('aria-expanded', 'true');
    await expect(sidebar).toHaveClass(/sidebar-open/);
    await expect(overlay).toHaveClass(/active/);

    await page.keyboard.press('Escape');
    await expect(hamburger).toHaveAttribute('aria-expanded', 'false');
    await expect(sidebar).not.toHaveClass(/sidebar-open/);
    await expect(overlay).not.toHaveClass(/active/);
    await expect(hamburger).toBeFocused();

    await hamburger.click();
    await expect(hamburger).toHaveAttribute('aria-expanded', 'true');
    await overlay.click({ position: { x: 450, y: 400 } });
    await expect(hamburger).toHaveAttribute('aria-expanded', 'false');
});

test('Alt navigation shortcuts match event.code for non-ASCII Option keys and ignore Ctrl/Meta', async ({ page, mockApi }) => {
    await signedIn(page);
    await mockDashboard(mockApi);
    await page.goto('/dashboard.html');
    await expect(page.locator('#shortcutsHelpModal')).toBeAttached();

    const dispatchKey = (init) => page.evaluate(({ key, code, ctrlKey = false, metaKey = false, altKey = false }) => {
        const event = new KeyboardEvent('keydown', {
            key, code, ctrlKey, metaKey, altKey, bubbles: true, cancelable: true,
        });
        document.dispatchEvent(event);
        return event.defaultPrevented;
    }, init);

    // Ctrl+Alt and Meta+Alt should be ignored.
    expect(await dispatchKey({ key: '¬', code: 'KeyL', altKey: true, ctrlKey: true })).toBe(false);
    expect(await dispatchKey({ key: '¬', code: 'KeyL', altKey: true, metaKey: true })).toBe(false);
    await expect(page).toHaveURL(/\/dashboard\.html$/);

    // Stub target pages so navigation assertions don't depend on extra API mocks.
    await page.route(/\/(dashboard|leads|campaigns|analytics|settings|campaign-builder)\.html$/, route =>
        route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><title>Page</title>' }),
    );

    // macOS Option+L reports '¬' for physical KeyL.
    const navigation = page.waitForURL('**/leads.html');
    expect(await dispatchKey({ key: '¬', code: 'KeyL', altKey: true })).toBe(true);
    await navigation;
});
