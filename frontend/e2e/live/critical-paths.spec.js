import { test as base, expect } from '@playwright/test';
import { attachReadOnlyGuard } from './readonly-guard';
import { resolveLiveSession } from './session';

/**
 * Live critical-path smoke tests (issue #503), run by `playwright.live.config.js`.
 *
 * Signed-in pages show real balances, so don't use locator `expect()`s on them: a
 * failure would print page content into CI logs. Use `waitForVisible` instead.
 *
 * Nothing here checks prices or how fresh they are. `last_session` prices and
 * closed-market badges are normal at nights, weekends and holidays.
 */

/** Open a guarded page, then fail the test on any violation, 5xx or page error. */
async function runWithGuardedPage(context, callback) {
  const violations = await attachReadOnlyGuard(context);
  const serverErrors = [];
  const pageErrors = [];

  context.on('response', (response) => {
    const { pathname } = new URL(response.url());
    if (response.status() >= 500 && pathname.startsWith('/api/')) {
      serverErrors.push(`${response.status()} ${pathname}`);
    }
  });

  const page = await context.newPage();
  // Type only: a message can quote the data that caused the error.
  page.on('pageerror', (error) => pageErrors.push(error.name));

  await callback(page);

  // Logged as well as asserted, so a retry that passes can't hide a violation.
  for (const violation of violations) {
    console.log(`::error::Live smoke read-only guard violation: ${violation}`);
  }
  expect.soft(violations, 'read-only guard violations').toEqual([]);
  expect.soft(serverErrors, '5xx API responses').toEqual([]);
  expect.soft(pageErrors, 'uncaught page errors').toEqual([]);
}

const test = base.extend({
  publicPage: async ({ context }, provide) => {
    await runWithGuardedPage(context, provide);
  },

  signedInPage: async ({ browser, baseURL }, provide) => {
    const storageState = resolveLiveSession(process.env, baseURL);
    let context;
    try {
      context = await browser.newContext({ storageState });
    } catch {
      // Playwright's own error could quote the cookie.
      throw new Error('The browser rejected the configured live session');
    }
    try {
      await runWithGuardedPage(context, provide);
    } finally {
      await context.close();
    }
  },
});

async function waitForVisible(locator, name) {
  try {
    await locator.waitFor({ state: 'visible', timeout: 10000 });
  } catch {
    throw new Error(`${name} did not become visible`);
  }
}

/**
 * Open a signed-in page and wait for the API call that fills it. Without that
 * wait, a page whose API call failed could pass by showing its empty state.
 */
async function openSignedIn(page, path, apiPath) {
  const apiResponse = page.waitForResponse(
    (response) => new URL(response.url()).pathname === apiPath,
  );
  // If a check below throws first, this must not become an unhandled rejection.
  apiResponse.catch(() => {});

  const document = await page.goto(path);
  expect(document.status(), `${path} HTTP status`).toBeLessThan(400);
  expect(
    new URL(page.url()).pathname,
    'redirected: the live session is probably expired or invalid',
  ).toBe(path);

  const response = await apiResponse;
  expect(response.status(), `${apiPath} HTTP status`).toBe(200);
  return response;
}

test.describe('Live public checks @smoke', () => {
  test('sign-in page renders', async ({ publicPage: page }) => {
    const response = await page.goto('/auth/signin');
    expect(response.status()).toBeLessThan(400);

    await expect(page.getByRole('heading', { name: 'Regression Tool' })).toBeVisible();
    // An environment without a GitHub OAuth app shows a notice instead (#335).
    await expect(
      page
        .getByRole('button', { name: /sign in with github/i })
        .or(page.getByTestId('github-not-configured')),
    ).toBeVisible();
    await page.waitForLoadState('networkidle');
  });

  test('API health endpoint returns 200', async ({ request }) => {
    const response = await request.get('/api/health');
    expect(response.status()).toBe(200);
    expect((await response.json()).status).toBe('ok');
  });
});

test.describe('Live signed-in critical paths @smoke', () => {
  test.beforeAll(({ baseURL }) => {
    if (resolveLiveSession(process.env, baseURL)) return;
    console.log(
      '::warning::Live signed-in smoke tests skipped: set LIVE_SESSION_COOKIE or LIVE_STORAGE_STATE_B64 to run them.',
    );
    test.skip(true, 'Live read-only session credentials not configured');
  });

  test('dashboard renders', async ({ signedInPage: page }) => {
    await openSignedIn(page, '/dashboard', '/api/dashboard');

    await waitForVisible(page.getByTestId('dashboard-page'), 'dashboard-page');
    await waitForVisible(page.getByTestId('dashboard-kpi-row'), 'dashboard-kpi-row');
    await waitForVisible(page.getByTestId('dashboard-status-strip'), 'dashboard-status-strip');
    expect(await page.getByTestId('dashboard-error').count(), 'dashboard-error count').toBe(0);
  });

  test('positions render', async ({ signedInPage: page }) => {
    const response = await openSignedIn(page, '/journal', '/api/journal/positions');
    const { positions } = await response.json();

    await waitForVisible(page.getByTestId('journal-page'), 'journal-page');
    // The loading and empty states share the `positions-table` test ID, so check
    // for what the API response says should be there.
    const table = page.getByTestId('positions-table');
    if (positions.length > 0) {
      await waitForVisible(table.locator('tbody tr').first(), 'first positions-table row');
    } else {
      await waitForVisible(table.filter({ hasText: 'No positions yet' }), 'empty positions-table');
    }
  });

  // Doesn't run a scan: each one can use up a limited Alpha Vantage lookup.
  test('scanner renders', async ({ signedInPage: page }) => {
    await openSignedIn(page, '/options', '/api/settings/health/schwab');

    await waitForVisible(page.getByTestId('schwab-status-banner'), 'schwab-status-banner');
    await waitForVisible(page.getByRole('button', { name: 'Scan Options' }), 'scan button');
    await waitForVisible(
      page.getByRole('heading', { name: 'Scan the option chain' }),
      'scanner start prompt',
    );
  });
});
