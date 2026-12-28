import { defineConfig } from '@playwright/test';

/**
 * Live-environment smoke config (issue #503): real QA/prod, no `/api/*` mocks.
 *
 * Run: `npm run test:e2e:live` (QA), or set `LIVE_BASE_URL` for another
 * environment. See `e2e/live/session.js` for the sign-in variables.
 *
 * Pages show real balances, so a failure must not save or print page content.
 * Trace, screenshot and video are off, and only the `list` reporter is used.
 */

// Playwright also writes the failing page's text to `error-context.md`. There is
// no config option for that; this environment variable turns it off.
process.env.PLAYWRIGHT_NO_COPY_PROMPT = '1';

export default defineConfig({
  testDir: './e2e/live',
  timeout: 30000,
  retries: 1,
  workers: 1,
  forbidOnly: !!process.env.CI,
  reporter: [['list']],
  use: {
    baseURL: process.env.LIVE_BASE_URL || 'https://qa.regression.shawnjsandy.com',
    headless: true,
    trace: 'off',
    screenshot: 'off',
    video: 'off',
    // Requests made by a service worker would bypass the read-only guard.
    serviceWorkers: 'block',
  },
  projects: [{ name: 'chromium', use: { browserName: 'chromium' } }],
});
