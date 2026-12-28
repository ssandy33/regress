/**
 * Sign-in session for the live smoke suite (issue #503). Set one of:
 *
 * - `LIVE_SESSION_COOKIE`: the NextAuth session cookie's value. The name defaults
 *   to NextAuth's own; override it with `LIVE_SESSION_COOKIE_NAME`.
 * - `LIVE_STORAGE_STATE_B64`: a base64-encoded Playwright storageState JSON.
 *
 * `LIVE_SESSION_COOKIE` wins if both are set. Errors never include the values.
 *
 * @param {Record<string, string | undefined>} env
 * @param {string} baseURL - Live origin that the cookie is scoped to.
 * @returns {{ cookies: object[], origins: object[] } | null} A Playwright
 *   storageState, or null when nothing is configured.
 */
export function resolveLiveSession(env, baseURL) {
  const cookieValue = env.LIVE_SESSION_COOKIE?.trim();
  if (cookieValue) {
    const { hostname, protocol } = new URL(baseURL);
    const secure = protocol === 'https:';
    const defaultName = `${secure ? '__Secure-' : ''}authjs.session-token`;
    return {
      cookies: [
        {
          name: env.LIVE_SESSION_COOKIE_NAME?.trim() || defaultName,
          value: cookieValue,
          domain: hostname,
          path: '/',
          expires: -1,
          httpOnly: true,
          secure,
          sameSite: 'Lax',
        },
      ],
      origins: [],
    };
  }

  const encodedState = env.LIVE_STORAGE_STATE_B64?.trim();
  if (!encodedState) return null;

  let state;
  try {
    state = JSON.parse(Buffer.from(encodedState, 'base64').toString('utf8'));
  } catch {
    // Handled below. The parse error itself would quote the secret.
  }
  if (!Array.isArray(state?.cookies)) {
    throw new Error('LIVE_STORAGE_STATE_B64 is not a base64-encoded Playwright storageState');
  }
  return { cookies: state.cookies, origins: state.origins ?? [] };
}
