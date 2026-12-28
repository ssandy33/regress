import { test, expect } from '@playwright/test';
import { accessTokenExpiry, createAccessPolicy, isPastHardExpiry } from '../utils/accessPolicy';

/** Tests for the sign-in lists and minted-session expiry (issue #510). */

test.describe('Read-only access policy @e2e', () => {
  test('allows both lists, ignoring case and spaces', () => {
    const policy = createAccessPolicy({ ALLOWED_USERS: 'Owner', READONLY_USERS: ' Test-Bot ,' });
    expect(policy.isAllowed('OWNER')).toBe(true);
    expect(policy.isAllowed('test-bot')).toBe(true);
    expect(policy.isAllowed('stranger')).toBe(false);
    expect(policy.isAllowed(undefined)).toBe(false);
  });

  test('read-only wins when a login is in both lists', () => {
    const policy = createAccessPolicy({ ALLOWED_USERS: 'owner,bot', READONLY_USERS: 'BOT' });
    expect(policy.isReadOnly('bot')).toBe(true);
    expect(policy.isReadOnly('owner')).toBe(false);
  });

  test('unset READONLY_USERS changes nothing', () => {
    const open = createAccessPolicy({});
    expect(open.isAllowed('anyone')).toBe(true);
    expect(open.isReadOnly('anyone')).toBe(false);
    const closed = createAccessPolicy({ ALLOWED_USERS: 'owner', READONLY_USERS: '' });
    expect(closed.isAllowed('owner')).toBe(true);
    expect(closed.isAllowed('anyone')).toBe(false);
  });

  test('a minted session ends at its hard expiry; a normal one has none', () => {
    expect(isPastHardExpiry({ hardExp: 100 }, 99)).toBe(false);
    expect(isPastHardExpiry({ hardExp: 100 }, 100)).toBe(true);
    expect(isPastHardExpiry({}, 100)).toBe(false);
    expect(accessTokenExpiry({ hardExp: 100 }, 50)).toBe(100);
    expect(accessTokenExpiry({}, 50)).toBe(3650);
  });
});
