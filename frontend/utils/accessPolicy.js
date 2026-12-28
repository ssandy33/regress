/**
 * Who may sign in, and who is read-only (issue #510). Mirrors `backend/app/auth.py`,
 * which is what actually blocks writes.
 */

/** @param {string | undefined} value - Comma-separated GitHub logins. */
function parseUsers(value) {
  return (value || '')
    .split(',')
    .map((user) => user.trim().toLowerCase())
    .filter(Boolean);
}

/**
 * @param {Record<string, string | undefined>} env
 * @returns {{ isAllowed: (login?: string) => boolean, isReadOnly: (login?: string) => boolean }}
 */
export function createAccessPolicy(env) {
  const readOnly = parseUsers(env.READONLY_USERS);
  const allowed = [...parseUsers(env.ALLOWED_USERS), ...readOnly];
  const normalize = (login) => (login || '').trim().toLowerCase();
  return {
    // Two empty lists allow every GitHub account.
    isAllowed: (login) => allowed.length === 0 || allowed.includes(normalize(login)),
    // Read-only wins when a login is in both lists.
    isReadOnly: (login) => readOnly.includes(normalize(login)),
  };
}

/**
 * True once a minted test session has reached its fixed end. NextAuth renews the
 * cookie for 30 days on every use, so the end is kept in its own claim, set by
 * `backend/scripts/mint_readonly_test_tokens.py`. Normal sessions never have it.
 *
 * @param {{ hardExp?: number }} token
 * @param {number} nowSeconds
 */
export function isPastHardExpiry(token, nowSeconds) {
  return token.hardExp !== undefined && !(nowSeconds < token.hardExp);
}

/**
 * Expiry for the backend access token: one hour, or sooner for a minted session.
 *
 * @param {{ hardExp?: number }} token
 * @param {number} nowSeconds
 */
export function accessTokenExpiry(token, nowSeconds) {
  return Math.min(nowSeconds + 60 * 60, token.hardExp ?? Infinity);
}
