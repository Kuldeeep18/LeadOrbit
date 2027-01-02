const { test, expect, signedOut } = require('./fixtures');

test.describe('Auth resilience, timeouts, and form attributes (#881)', () => {
  test.beforeEach(async ({ page }) => signedOut(page));

  test('a timed-out refresh reports the API base and allows another attempt', async ({ page }) => {
    await page.goto('/email-verification.html');
    await page.clock.install();
    const base = 'https://example.test/api/v1';
    await page.evaluate(url => {
      localStorage.setItem('api_base_url', url);
      localStorage.setItem('refresh_token', 'test-refresh');
    }, base);
    await page.route(base + '/token/refresh/', route => route.fulfill({ json: { access: 'new-access' } }));
    await page.route(base + '/token/refresh/', () => {}, { times: 1 });
    await page.route(base + '/protected/', route => route.fulfill({ status: 401 }));
    const pending = page.waitForRequest(base + '/token/refresh/');
    const result = page.evaluate(async () => {
      const api = await import('/api.js?refresh-test');
      window.retryRefresh = api.refreshAccessToken;
      return api.fetchWithAuth('/protected/').catch(error => error.message);
    });
    await pending;
    await page.clock.fastForward(20001);
    expect(await result).toBe(`Request timed out. Check if the backend is running at ${base}.`);
    await expect(page).toHaveURL('/email-verification.html');
    expect(await page.evaluate(() => localStorage.getItem('refresh_token'))).toBe('test-refresh');
    expect(await page.evaluate(() => window.retryRefresh())).toBe('new-access');
  });

  test('login and register password inputs use expected attributes and readable labels', async ({ page }) => {
    await page.goto('/login.html');
    await expect(page.locator('#floatingPassword')).toHaveAttribute('autocomplete', 'current-password');
    const loginLabel = page.locator('label[for="floatingPassword"]');
    await expect(loginLabel).toHaveClass(/text-white-50/);
    await expect(loginLabel).not.toHaveClass(/text-muted/);

    await page.goto('/register.html');
    await expect(page.locator('#password')).toHaveAttribute('autocomplete', 'new-password');
    await expect(page.locator('#password')).toHaveAttribute('minlength', '8');
    const registerLabel = page.locator('label[for="password"]');
    await expect(registerLabel).toHaveClass(/text-white-50/);
    await expect(registerLabel).not.toHaveClass(/text-muted/);
  });

  test('login and register surface friendly network and timeout errors via fetchWithTimeout', async ({ page }) => {
    await page.route('**/api/v1/token/', route => route.abort('failed'));
    await page.goto('/login.html');
    await page.locator('#floatingInput').fill('owner@example.test');
    await page.locator('#floatingPassword').fill('TestPassword123!');
    await page.getByRole('button', { name: /sign in/i }).click();

    await expect(page.locator('#loginError')).toBeVisible();
    await expect(page.locator('#loginError')).toContainText('Cannot reach backend API at');
    await expect(page.getByRole('button', { name: /sign in/i })).toBeEnabled();

    await page.route('**/api/v1/auth/register/', route => route.abort('failed'));
    await page.goto('/register.html');
    await page.locator('#firstName').fill('Taylor');
    await page.locator('#lastName').fill('Example');
    await page.locator('#emailAddress').fill('taylor@example.test');
    await page.locator('#password').fill('TestPassword123!');
    await page.getByRole('button', { name: /sign up/i }).click();

    await expect(page.locator('#registerError')).toBeVisible();
    await expect(page.locator('#registerError')).toContainText('Cannot reach backend API at');
    await expect(page.getByRole('button', { name: /sign up/i })).toBeEnabled();

    await page.route('**/api/v1/slow-endpoint/', async route => {
      await new Promise(resolve => setTimeout(resolve, 250));
      await route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    });

    const timeoutMessage = await page.evaluate(async () => {
      const { API_BASE, fetchWithTimeout } = await import('/api.js');
      try {
        await fetchWithTimeout(`${API_BASE}/slow-endpoint/`, { timeoutMs: 25 });
        return null;
      } catch (err) {
        return err.message;
      }
    });
    expect(timeoutMessage).toContain('Request timed out.');
  });

  test('email verification removes the token while preserving other URL state', async ({ page }) => {
    await page.goto('/email-verification.html');
    await expect(page.locator('#verify-status')).toHaveText('Missing verification token.');

    await page.route('**/auth/verify-email/expired/', route => route.fulfill({
      status: 400, json: { detail: 'Token expired.' },
    }));
    await page.goto('/email-verification.html?token=expired&lang=en#status');
    await expect(page.locator('#verify-status')).toHaveText('Token expired.');
    await expect(page).toHaveURL('/email-verification.html?lang=en#status');
    await expect(page.locator('meta[name="referrer"]')).toHaveAttribute('content', 'no-referrer');
  });

  test('email verification handles non-JSON 5xx responses, network failures, and success', async ({ page }) => {
    await page.route('**/api/v1/auth/verify-email/**', route => route.fulfill({
      status: 502,
      contentType: 'text/html',
      body: '<html><body>Bad Gateway</body></html>',
    }));
    await page.goto('/email-verification.html?token=abc-123');
    await expect(page.locator('#verify-status')).toHaveText('Verification failed.');
    await expect(page.locator('#login-link')).toBeHidden();

    await page.unroute('**/api/v1/auth/verify-email/**');
    await page.route('**/api/v1/auth/verify-email/**', route => route.abort('failed'));
    await page.getByRole('button', { name: 'Retry verification' }).click();
    await expect(page).toHaveURL('/email-verification.html');
    await expect(page.locator('#verify-status')).toContainText('Cannot reach backend API at');
    await expect(page.locator('#login-link')).toBeHidden();

    await page.unroute('**/api/v1/auth/verify-email/**');
    await page.route('**/api/v1/auth/verify-email/**', route => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'Email verified successfully!' }),
    }));
    await page.getByRole('button', { name: 'Retry verification' }).click();
    await expect(page).toHaveURL('/email-verification.html');
    await expect(page.locator('#verify-status')).toHaveText('Email verified successfully!');
    await expect(page.locator('#login-link')).toBeVisible();
  });
});
