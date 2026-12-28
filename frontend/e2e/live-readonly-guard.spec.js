import { test, expect } from '@playwright/test';
import { attachReadOnlyGuard, isAllowedLiveRequest } from './live/readonly-guard';
import { resolveLiveSession } from './live/session';

/**
 * Tests for the live smoke suite's helpers (issue #503). They live here, not in
 * `e2e/live/`, so normal CI runs them. None of them contact a live environment.
 */

const ORIGIN = 'https://live.example.test';

test.describe('Live smoke isAllowedLiveRequest @e2e', () => {
  const allowed = [
    ['GET', '/api/journal/positions'],
    ['get', '/api/dashboard'],
    ['HEAD', '/api/health'],
    ['OPTIONS', '/api/journal/trades'],
    ['POST', '/api/options/scan'],
    ['POST', '/api/options/scan?x=1'],
    ['POST', '/api/options/scan/relax'],
    ['POST', '/api/regression/linear'],
    ['POST', '/api/regression/multi-factor'],
    ['POST', '/api/positions/3f2a-91bc/recovery-plan'],
    ['POST', '/api/journal/import/csv/preview'],
  ];
  const blocked = [
    ['POST', '/api/journal/positions'],
    ['POST', '/api/journal/import/csv'],
    ['POST', '/api/journal/import'],
    ['POST', '/api/journal/reconcile'],
    ['POST', '/api/settings/cache/refresh-stale'],
    ['POST', '/api/options/scan/other'],
    ['POST', '/api/options/scanner'],
    ['POST', '/api/positions/a/b/recovery-plan'],
    ['POST', '/api/positions/recovery-plan'],
    ['POST', '/api/regression'],
    ['POST', '/api/regression/../settings/cache/refresh-all'],
    ['POST', '/api/regression/%2e%2e/settings/cache/refresh-all'],
    ['POST', '/api/regression/..%2Fsettings/cache/refresh-all'],
    ['POST', '/prefix/api/options/scan'],
    ['POST', '/mcp'],
    ['POST', '/api/auth/signout'],
    ['PUT', '/api/options/scan'],
    ['PATCH', '/api/regression/linear'],
    ['DELETE', '/api/journal/all'],
    ['PROPFIND', '/api/dashboard'],
  ];

  for (const [method, path] of allowed) {
    test(`allows ${method} ${path}`, () => {
      expect(isAllowedLiveRequest(method, ORIGIN + path)).toBe(true);
    });
  }
  for (const [method, path] of blocked) {
    test(`blocks ${method} ${path}`, () => {
      expect(isAllowedLiveRequest(method, ORIGIN + path)).toBe(false);
    });
  }

  test('blocks a POST to an unparseable URL', () => {
    expect(isAllowedLiveRequest('POST', 'not a url')).toBe(false);
  });

  test('allowAuth permits only NextAuth POSTs', () => {
    const options = { allowAuth: true };
    expect(isAllowedLiveRequest('POST', `${ORIGIN}/api/auth/signin/github`, options)).toBe(true);
    expect(isAllowedLiveRequest('DELETE', `${ORIGIN}/api/auth/session`, options)).toBe(false);
    expect(isAllowedLiveRequest('POST', `${ORIGIN}/api/journal/trades`, options)).toBe(false);
  });
});

test.describe('Live smoke attachReadOnlyGuard @e2e', () => {
  test('aborts and records a write, and lets reads and compute POSTs through', async ({
    context,
    page,
  }) => {
    const reached = [];
    await context.route(`${ORIGIN}/**`, (route) => {
      const request = route.request();
      reached.push(`${request.method()} ${new URL(request.url()).pathname}`);
      return route.fulfill({ status: 200, contentType: 'text/html', body: 'ok' });
    });
    // Attached last, so it runs first and `fallback()` reaches the stub above.
    const violations = await attachReadOnlyGuard(context);

    await page.goto(`${ORIGIN}/dashboard`);
    const outcomes = await page.evaluate(async () => {
      const send = (method, path) =>
        fetch(path, { method }).then(
          (response) => response.status,
          () => 'aborted',
        );
      return [
        await send('GET', '/api/dashboard'),
        await send('POST', '/api/options/scan'),
        await send('DELETE', '/api/journal/all?token=secret'),
      ];
    });

    expect(outcomes).toEqual([200, 200, 'aborted']);
    expect(violations).toEqual(['DELETE /api/journal/all']);
    expect(reached).toContain('POST /api/options/scan');
    expect(reached).not.toContain('DELETE /api/journal/all');
  });
});

test.describe('Live smoke resolveLiveSession @e2e', () => {
  const encode = (value) => Buffer.from(value).toString('base64');

  test('returns null when nothing is configured', () => {
    expect(resolveLiveSession({}, ORIGIN)).toBeNull();
    // An unset GitHub Actions secret arrives as an empty string.
    expect(
      resolveLiveSession({ LIVE_SESSION_COOKIE: '', LIVE_STORAGE_STATE_B64: ' ' }, ORIGIN),
    ).toBeNull();
  });

  test('scopes the cookie to the live host and picks the NextAuth name', () => {
    const env = { LIVE_SESSION_COOKIE: 'abc\n' };
    expect(resolveLiveSession(env, ORIGIN).cookies[0]).toMatchObject({
      name: '__Secure-authjs.session-token',
      value: 'abc',
      domain: 'live.example.test',
      secure: true,
    });
    expect(resolveLiveSession(env, 'http://localhost:3000').cookies[0]).toMatchObject({
      name: 'authjs.session-token',
      secure: false,
    });
  });

  test('honours LIVE_SESSION_COOKIE_NAME', () => {
    const env = { LIVE_SESSION_COOKIE: 'abc', LIVE_SESSION_COOKIE_NAME: 'custom' };
    expect(resolveLiveSession(env, ORIGIN).cookies[0].name).toBe('custom');
  });

  test('decodes a storageState', () => {
    const cookies = [{ name: 'a', value: 'b' }];
    const env = { LIVE_STORAGE_STATE_B64: encode(JSON.stringify({ cookies })) };
    expect(resolveLiveSession(env, ORIGIN)).toEqual({ cookies, origins: [] });
  });

  for (const [label, content] of [
    ['invalid JSON', 'secret-value'],
    ['JSON without cookies', '{"token":"secret-value"}'],
  ]) {
    test(`rejects ${label} without quoting it`, () => {
      const env = { LIVE_STORAGE_STATE_B64: encode(content) };
      expect(() => resolveLiveSession(env, ORIGIN)).toThrow(
        /^LIVE_STORAGE_STATE_B64 is not a base64-encoded Playwright storageState$/,
      );
    });
  }
});
