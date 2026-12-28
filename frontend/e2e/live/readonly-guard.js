/**
 * Fail-closed read-only network guard for the live smoke suite (issue #503).
 *
 * A request passes only if its method is read-only or it is a POST to one of the
 * compute endpoints below. Everything else is aborted before it leaves the
 * browser, on any path or origin, not just the live `/api/*`.
 */

const READ_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

// POST endpoints that compute a result without changing user data. The patterns
// exclude dots and percent signs, so an encoded `../` can't reach another route.
const COMPUTE_POST_PATHS = [
  /^\/api\/options\/scan$/,
  /^\/api\/options\/scan\/relax$/,
  /^\/api\/regression\/[\w/-]*$/,
  /^\/api\/positions\/[\w-]+\/recovery-plan$/,
  /^\/api\/journal\/import\/csv\/preview$/,
];

const AUTH_PATH = /^\/api\/auth\/[\w/-]+$/;

/**
 * @param {string} method - HTTP method, any case.
 * @param {string} urlString - Absolute request URL.
 * @param {{ allowAuth?: boolean }} [options] - `allowAuth` permits POSTs to
 *   NextAuth. Enable it only while signing in: it also permits sign-out.
 * @returns {boolean} Whether the request may be sent.
 */
export function isAllowedLiveRequest(method, urlString, { allowAuth = false } = {}) {
  const verb = String(method).toUpperCase();
  if (READ_METHODS.has(verb)) return true;
  if (verb !== 'POST' || !URL.canParse(urlString)) return false;

  const { pathname } = new URL(urlString);
  if (allowAuth && AUTH_PATH.test(pathname)) return true;
  return COMPUTE_POST_PATHS.some((pattern) => pattern.test(pathname));
}

/**
 * Attach the guard to a browser context, before any page navigates.
 *
 * @param {import('@playwright/test').BrowserContext} context
 * @param {{ allowAuth?: boolean }} [options]
 * @returns {Promise<string[]>} Live list of violations as `METHOD /path`. The
 *   caller must assert that it is empty.
 */
export async function attachReadOnlyGuard(context, options) {
  const violations = [];
  const isAllowed = (request) =>
    isAllowedLiveRequest(request.method(), request.url(), options);
  // No query string or body: this ends up in CI logs.
  const record = (request) =>
    violations.push(`${request.method()} ${new URL(request.url()).pathname}`);

  await context.route('**/*', async (route) => {
    if (isAllowed(route.request())) {
      await route.fallback();
      return;
    }
    record(route.request());
    await route.abort('blockedbyclient');
  });

  // Playwright doesn't route redirected requests, so these can't be aborted.
  // Recording them still fails the test.
  context.on('request', (request) => {
    if (request.redirectedFrom() && !isAllowed(request)) record(request);
  });

  return violations;
}
