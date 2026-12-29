import { test, expect } from '@playwright/test';

/** Realized P&L card: year picker, term split, per-ticker lots, wash-sale flags. */

const YEAR = Number(
  new Intl.DateTimeFormat('en-US', { timeZone: 'America/Phoenix', year: 'numeric' }).format(
    new Date()
  )
);

const DASHBOARD = {
  generated_at: '2026-05-12T13:42:00+00:00',
  status: {
    schwab: { configured: true, valid: true, expires_at: '2026-08-01T00:00:00+00:00' },
    fred: { configured: true, valid: true },
    cache: { fresh: 12, stale: 0, very_stale: 0, total: 12 },
    journal: { positions_count: 1 },
  },
  kpis: {
    open_positions: 0,
    open_positions_breakdown: { stock: 0, csp: 0, cc: 0, wheel: 0, holding: 0 },
    notional_value: 0,
    notional_change_pct: null,
    open_legs: 0,
    open_legs_breakdown: { puts: 0, calls: 0 },
    unrealized_pl: 0,
    unrealized_pl_pct: null,
  },
  positions: [],
  open_legs: [],
  recent_activity: [],
  data_meta: { is_stale: false, fetched_at: '2026-05-12T13:42:00+00:00', sources_unavailable: [] },
  next_actions: [],
};

const figures = (pnl, reason) => ({
  proceeds: pnl,
  cost_basis: pnl == null ? null : 0,
  realized_pnl: pnl,
  excluded_rows: 0,
  null_reasons: reason ? { realized_pnl: reason } : {},
});

const LOT = {
  underlying: 'SOFI',
  symbol: 'SOFI',
  instrument_type: 'stock',
  option: null,
  side: 'long',
  quantity: 100,
  proceeds: 1700,
  cost_basis: 1800.66,
  realized_pnl: -100.66,
  open_date: `${YEAR}-01-05`,
  close_date: `${YEAR}-02-03`,
  holding_days: 29,
  term: 'short_term',
  close_reason: 'sale',
  wash_sale: true,
  notes: ['premium_folded_into_basis: $199.34 of option premium was taken off the cost basis.'],
  null_reasons: { option: 'not_an_option: this row is stock.' },
};

function payload(year, shortStock = -100.66) {
  return {
    year,
    as_of: `${YEAR}-03-01T00:00:00+00:00`,
    source: 'Schwab transactions',
    estimated: true,
    method: "FIFO lot matching from Schwab transactions; may differ from Schwab's 1099-B",
    data_source: 'schwab_transactions',
    data_window: { start: `${year - 2}-01-01`, end: `${YEAR}-03-01` },
    short_term: {
      stock: { ...figures(shortStock), rows: [LOT] },
      options: { ...figures(40), rows: [] },
      total: figures(shortStock + 40),
    },
    long_term: {
      stock: { ...figures(250), rows: [] },
      options: { ...figures(0), rows: [] },
      total: figures(250),
    },
    unknown_term: [],
    complete: true,
    warnings: [],
    diagnostics: null,
    totals: {
      ...figures(shortStock + 290),
      excluded_rows: 1,
      gains: 290,
      losses: shortStock,
      complete: true,
    },
    by_ticker: [
      {
        underlying: 'SOFI',
        short_term_pnl: shortStock + 40,
        long_term_pnl: 250,
        total_pnl: shortStock + 290,
        wash_sale_flags: 1,
        excluded_rows: 1,
        complete: true,
        null_reasons: {},
      },
    ],
    notes: [],
    null_reasons: {},
  };
}

const NOT_CONNECTED = 'schwab_not_connected: connect Schwab in Regress settings.';

function disconnected(year) {
  const empty = { ...figures(null, NOT_CONNECTED), rows: [] };
  const term = { stock: empty, options: empty, total: figures(null, NOT_CONNECTED) };
  return {
    ...payload(year),
    data_window: null,
    complete: false,
    warnings: [NOT_CONNECTED],
    short_term: term,
    long_term: term,
    totals: { ...figures(null, NOT_CONNECTED), gains: null, losses: null, complete: false },
    by_ticker: [],
    null_reasons: { data_window: NOT_CONNECTED, complete: NOT_CONNECTED },
  };
}

/** Schwab left out closes the journal has: one ticker has no rows at all. */
function incomplete(year) {
  const full = payload(year);
  const missing = (ticker) =>
    `schwab_close_missing: ${ticker} put 15 exp ${year}-02-20: the journal has 1 closed ` +
    `(${year}-02-05), Schwab's transactions have 0. The difference is not in the totals.`;
  const reason = "closes_missing: Schwab's transactions have no close. See warnings.";
  return {
    ...full,
    complete: false,
    warnings: ['MARA', 'NOK', 'BB', 'AAL'].map(missing),
    totals: { ...full.totals, excluded_rows: 0, complete: false },
    by_ticker: [
      {
        underlying: 'MARA',
        short_term_pnl: null,
        long_term_pnl: null,
        total_pnl: null,
        wash_sale_flags: 0,
        excluded_rows: 0,
        complete: false,
        null_reasons: { short_term_pnl: reason, long_term_pnl: reason, total_pnl: reason },
      },
      ...full.by_ticker,
    ],
    null_reasons: { complete: 'incomplete: trades are missing. See warnings.' },
  };
}

async function open(page, build) {
  const json = (body) => ({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(body),
  });
  await page.route('**/api/dashboard', (route) => route.fulfill(json(DASHBOARD)));
  await page.route('**/api/pnl/realized*', (route) => {
    const year = Number(new URL(route.request().url()).searchParams.get('year'));
    return route.fulfill(json(build(year)));
  });
  await page.goto('/dashboard');
}

test.describe('Realized P&L card @e2e', () => {
  test('shows the split, wash sales, lots and the estimate label', async ({ page }) => {
    await open(page, (year) => payload(year));
    await expect(page.getByTestId('realized-pnl-total')).toHaveText('$189.34');
    await expect(page.getByTestId('realized-pnl-estimated')).toHaveText('Estimated');
    await expect(page.getByTestId('realized-pnl-method')).toContainText('FIFO');
    const shortTerm = page.getByTestId('realized-pnl-short-term');
    await expect(shortTerm).toContainText('Stock-$100.66');
    await expect(shortTerm).toContainText('Options$40.00');
    await expect(page.getByTestId('realized-pnl-long-term')).toContainText('$250.00');
    await expect(page.getByTestId('realized-pnl-warnings')).toContainText('1 closed lot is not counted');
    await expect(page.getByTestId('realized-pnl-incomplete')).toHaveCount(0);
    await expect(page.getByTestId('realized-pnl-wash-SOFI')).toBeVisible();

    await expect(page.getByTestId('realized-pnl-lot')).toHaveCount(0);
    await page.getByTestId('realized-pnl-ticker-SOFI').click();
    await expect(page.getByTestId('realized-pnl-lot')).toContainText('$199.34 of option premium');
  });

  test('warns that the totals are partial and lists what is missing', async ({ page }) => {
    await open(page, incomplete);
    const banner = page.getByTestId('realized-pnl-incomplete');
    await expect(banner).toContainText('Incomplete: these totals leave out some trades');
    await expect(banner).toContainText(`MARA put 15 exp ${YEAR}-02-20`);
    await expect(page.getByTestId('realized-pnl-estimated')).toBeVisible();
    await expect(page.getByTestId('realized-pnl-total')).toHaveText('$189.34');
    await expect(page.getByTestId('realized-pnl-incomplete-MARA')).toBeVisible();
    await expect(page.getByTestId('realized-pnl-incomplete-SOFI')).toHaveCount(0);

    await expect(banner.getByRole('listitem')).toHaveCount(3);
    await page.getByTestId('realized-pnl-warnings-toggle').click();
    await expect(banner.getByRole('listitem')).toHaveCount(4);
    await expect(banner).toContainText('AAL put 15');
  });

  test('tags lots from the journal and lots that were transferred in', async ({ page }) => {
    await open(page, (year) => {
      const full = payload(year);
      const stock = { ...LOT, wash_sale: false, notes: [], source: 'schwab', transferred_in: false };
      full.short_term.stock.rows = [
        stock,
        { ...stock, source: 'journal', basis_source: 'journal' },
        { ...stock, transferred_in: true, basis_source: 'schwab_position_average_price' },
      ];
      return full;
    });
    await page.getByTestId('realized-pnl-ticker-SOFI').click();
    const lots = page.getByTestId('realized-pnl-lot');
    await expect(lots).toHaveCount(3);
    await expect(lots.nth(0)).not.toContainText(/Journal|Transferred in/);
    await expect(lots.nth(1).getByTestId('realized-pnl-source-journal')).toHaveText('Journal');
    const moved = lots.nth(2).getByTestId('realized-pnl-transferred-in');
    await expect(moved).toHaveText('Transferred in');
    await expect(moved).toHaveAttribute('title', /Schwab's average price/);
    await expect(page.getByTestId('realized-pnl-incomplete')).toHaveCount(0);
  });

  test('the year picker loads another year', async ({ page }) => {
    await open(page, (year) => payload(year, year === YEAR ? -100.66 : 10));
    await expect(page.getByTestId('realized-pnl-year')).toHaveValue(String(YEAR));
    await page.getByTestId('realized-pnl-year').selectOption(String(YEAR - 1));
    await expect(page.getByTestId('realized-pnl-total')).toHaveText('$300.00');
  });

  test('says why there are no figures when Schwab is not connected', async ({ page }) => {
    await open(page, disconnected);
    await expect(page.getByTestId('realized-pnl-unavailable')).toContainText(
      'Connect Schwab in Regress settings.'
    );
    await expect(page.getByTestId('realized-pnl-total')).toHaveCount(0);
    await expect(page.getByTestId('realized-pnl-incomplete')).toHaveCount(0);
  });
});
