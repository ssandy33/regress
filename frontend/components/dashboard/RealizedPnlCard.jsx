import { Fragment, useState } from 'react';
import Card from '../common/Card';
import { useRealizedPnl } from '../../hooks/useRealizedPnl';
import { formatCurrency } from '../../utils/formatters';

/**
 * RealizedPnlCard — estimated realized gains for one tax year. Read-only.
 *
 * It fetches its own data, apart from the dashboard payload: the first read of a
 * year is slow, and must not hold up the rest of the page.
 */

const PRIOR_YEARS = 3;

/** The tax year in Arizona, the calendar the backend uses. */
function currentTaxYear() {
  return Number(
    new Intl.DateTimeFormat('en-US', { timeZone: 'America/Phoenix', year: 'numeric' }).format(
      new Date()
    )
  );
}

/** Drops the machine-readable code in front of a reason or note. */
function plainText(reason) {
  const text = (reason || '').replace(/^[a-z_0-9]+: /, '');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function rowsOf(data) {
  return [
    ...data.short_term.stock.rows,
    ...data.short_term.options.rows,
    ...data.long_term.stock.rows,
    ...data.long_term.options.rows,
    ...data.unknown_term,
  ].sort((a, b) => a.close_date.localeCompare(b.close_date));
}

function Money({ value, reason, className = '' }) {
  const color =
    value == null || value === 0
      ? 'text-slate-700 dark:text-slate-200'
      : value > 0
        ? 'text-green-600 dark:text-green-400'
        : 'text-red-600 dark:text-red-400';
  return (
    <span className={`tabular-nums ${color} ${className}`} title={plainText(reason) || undefined}>
      {formatCurrency(value)}
    </span>
  );
}

function Badge({ tone, title, children, testid }) {
  const tones = {
    amber: 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300',
    slate: 'bg-slate-100 text-slate-700 dark:bg-slate-700 dark:text-slate-200',
  };
  return (
    <span
      title={title}
      data-testid={testid}
      className={`inline-block px-2 py-0.5 rounded-full text-xs font-medium whitespace-nowrap ${tones[tone]}`}
    >
      {children}
    </span>
  );
}

function TermPanel({ title, term, testid }) {
  const line = (label, group) => (
    <div className="flex justify-between text-sm text-slate-600 dark:text-slate-300">
      <span>{label}</span>
      <Money value={group.realized_pnl} reason={group.null_reasons?.realized_pnl} />
    </div>
  );
  return (
    <div
      data-testid={testid}
      className="rounded-lg border border-slate-200 dark:border-slate-700 p-3 space-y-1"
    >
      <div className="flex justify-between font-medium text-slate-900 dark:text-white">
        <span>{title}</span>
        <Money value={term.total.realized_pnl} reason={term.total.null_reasons?.realized_pnl} />
      </div>
      {line('Stock', term.stock)}
      {line('Options', term.options)}
    </div>
  );
}

const CLOSE_LABELS = {
  sale: 'Sold',
  buy_to_close: 'Bought to close',
  expired: 'Expired',
  assigned: 'Assigned',
  exercised: 'Exercised',
};

function WashSale({ row }) {
  if (row.wash_sale) return <Badge tone="amber">Wash sale</Badge>;
  const reason = row.null_reasons?.wash_sale;
  if (row.wash_sale === false || row.realized_pnl == null) return null;
  return (
    <Badge tone="slate" title={plainText(reason)}>
      {reason?.startsWith('possible') ? 'Possible wash sale' : 'Wash sale not yet known'}
    </Badge>
  );
}

const BASIS_LABELS = {
  schwab_position_average_price: "Schwab's average price",
  schwab_transfer_cost: 'the transfer record',
  journal: 'the journal',
};

/** Where a lot comes from, when that is not simply Schwab's own trades. */
function Origin({ row }) {
  const basis = BASIS_LABELS[row.basis_source];
  return (
    <>
      {row.source === 'journal' && (
        <Badge
          tone="slate"
          testid="realized-pnl-source-journal"
          title="Schwab's transactions do not have this close. It comes from the Regress journal."
        >
          Journal
        </Badge>
      )}
      {row.transferred_in && (
        <Badge
          tone="slate"
          testid="realized-pnl-transferred-in"
          title={`Moved into this account, not opened in it.${basis ? ` Basis from ${basis}.` : ''}`}
        >
          Transferred in
        </Badge>
      )}
    </>
  );
}

function LotDetails({ rows }) {
  return (
    <ul className="space-y-2 py-2">
      {rows.map((row, i) => (
        <li key={i} data-testid="realized-pnl-lot" className="text-xs">
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-slate-700 dark:text-slate-200">
            <span className="font-medium">
              {row.quantity} {row.symbol}
            </span>
            <span>
              {row.open_date ?? 'Unknown'} → {row.close_date}
            </span>
            <span>{CLOSE_LABELS[row.close_reason] ?? 'Unknown'}</span>
            {row.side === 'short' && <span>Short</span>}
            <span className="tabular-nums">
              Proceeds {formatCurrency(row.proceeds)}, cost {formatCurrency(row.cost_basis)}
            </span>
            <Money value={row.realized_pnl} className="font-medium" />
            <WashSale row={row} />
            <Origin row={row} />
          </div>
          {[row.null_reasons?.realized_pnl, ...row.notes].filter(Boolean).map((note) => (
            <p key={note} className="text-slate-500 dark:text-slate-400">
              {plainText(note)}
            </p>
          ))}
        </li>
      ))}
    </ul>
  );
}

function TickerTable({ data }) {
  const [open, setOpen] = useState(null);
  const rows = rowsOf(data);
  const cell = 'py-2 px-2 text-right';
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm" data-testid="realized-pnl-tickers">
        <thead>
          <tr className="text-xs text-slate-500 dark:text-slate-400 border-b border-slate-200 dark:border-slate-700">
            <th scope="col" className="py-2 px-2 text-left font-medium">Ticker</th>
            <th scope="col" className={`${cell} font-medium`}>Short-term</th>
            <th scope="col" className={`${cell} font-medium`}>Long-term</th>
            <th scope="col" className={`${cell} font-medium`}>Total</th>
          </tr>
        </thead>
        <tbody>
          {data.by_ticker.map((ticker) => {
            const name = ticker.underlying;
            const expanded = open === name;
            const reasons = ticker.null_reasons ?? {};
            return (
              <Fragment key={name}>
                <tr className="border-b border-slate-100 dark:border-slate-700">
                  <td className="py-2 px-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        aria-expanded={expanded}
                        data-testid={`realized-pnl-ticker-${name}`}
                        onClick={() => setOpen(expanded ? null : name)}
                        className="font-medium text-slate-900 dark:text-white hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 rounded"
                      >
                        <span aria-hidden="true">{expanded ? '▾' : '▸'}</span> {name}
                      </button>
                      {ticker.wash_sale_flags > 0 && (
                        <Badge
                          tone="amber"
                          testid={`realized-pnl-wash-${name}`}
                          title="A loss with a purchase of the same stock within 30 days. The basis is not adjusted."
                        >
                          Wash sale ×{ticker.wash_sale_flags}
                        </Badge>
                      )}
                      {ticker.complete === false && (
                        <Badge
                          tone="amber"
                          testid={`realized-pnl-incomplete-${name}`}
                          title="Some trades of this ticker are missing. See the warnings."
                        >
                          Incomplete
                        </Badge>
                      )}
                      {ticker.excluded_rows > 0 && (
                        <Badge tone="slate" title="Lots left out because their cost is unknown.">
                          {ticker.excluded_rows} not counted
                        </Badge>
                      )}
                    </div>
                  </td>
                  <td className={cell}>
                    <Money value={ticker.short_term_pnl} reason={reasons.short_term_pnl} />
                  </td>
                  <td className={cell}>
                    <Money value={ticker.long_term_pnl} reason={reasons.long_term_pnl} />
                  </td>
                  <td className={cell}>
                    <Money
                      value={ticker.total_pnl}
                      reason={reasons.total_pnl}
                      className="font-medium"
                    />
                  </td>
                </tr>
                {expanded && (
                  <tr>
                    <td colSpan={4} className="px-2 bg-slate-50 dark:bg-slate-900/40">
                      <LotDetails rows={rows.filter((row) => row.underlying === name)} />
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

const WARNINGS_SHOWN = 3;

/** What is missing or does not agree. Loud when the totals are partial, quiet otherwise. */
function Warnings({ warnings, incomplete }) {
  const [expanded, setExpanded] = useState(false);
  if (!incomplete && warnings.length === 0) return null;
  const hidden = warnings.length - WARNINGS_SHOWN;
  const tone = incomplete
    ? 'border-2 border-amber-500 bg-amber-50 text-amber-900 dark:bg-amber-900/30 dark:text-amber-200'
    : 'bg-slate-50 text-slate-600 dark:bg-slate-900/40 dark:text-slate-300';
  return (
    <div
      role={incomplete ? 'alert' : undefined}
      data-testid={incomplete ? 'realized-pnl-incomplete' : undefined}
      className={`text-sm rounded-lg px-3 py-2 space-y-1 ${tone}`}
    >
      {incomplete && (
        <p className="font-semibold">
          Incomplete: these totals leave out some trades. Do not use them as the year&apos;s result.
        </p>
      )}
      <ul data-testid="realized-pnl-warnings" className="space-y-1 list-disc pl-5">
        {(expanded ? warnings : warnings.slice(0, WARNINGS_SHOWN)).map((warning) => (
          <li key={warning}>{plainText(warning)}</li>
        ))}
      </ul>
      {hidden > 0 && (
        <button
          type="button"
          aria-expanded={expanded}
          data-testid="realized-pnl-warnings-toggle"
          onClick={() => setExpanded(!expanded)}
          className="font-medium underline"
        >
          {expanded ? 'Show fewer' : `Show ${hidden} more`}
        </button>
      )}
    </div>
  );
}

function Figures({ data }) {
  const { totals } = data;
  const unavailable = data.null_reasons?.data_window ?? totals.null_reasons?.realized_pnl;
  if (totals.realized_pnl == null && data.by_ticker.length === 0) {
    return (
      <p data-testid="realized-pnl-unavailable" className="text-sm text-slate-600 dark:text-slate-300">
        No figures available. {plainText(unavailable)}
      </p>
    );
  }
  const incomplete = data.complete === false;
  const warnings = [...(data.warnings ?? [])];
  if (totals.excluded_rows > 0) {
    warnings.unshift(
      `${totals.excluded_rows} closed ${totals.excluded_rows === 1 ? 'lot is' : 'lots are'} ` +
        'not counted because the cost is unknown.'
    );
  }
  return (
    <div className="space-y-4">
      {incomplete && <Warnings warnings={warnings} incomplete />}
      <div className="flex flex-wrap items-baseline gap-x-6 gap-y-1">
        <span className="text-2xl font-semibold" data-testid="realized-pnl-total">
          <Money value={totals.realized_pnl} reason={totals.null_reasons?.realized_pnl} />
        </span>
        {incomplete && <Badge tone="amber">Partial total</Badge>}
        <span className="text-sm text-slate-500 dark:text-slate-400">
          Gains <Money value={totals.gains} /> · Losses <Money value={totals.losses} />
        </span>
      </div>
      {!incomplete && <Warnings warnings={warnings} />}
      <div className="grid gap-3 sm:grid-cols-2">
        <TermPanel title="Short-term" term={data.short_term} testid="realized-pnl-short-term" />
        <TermPanel title="Long-term" term={data.long_term} testid="realized-pnl-long-term" />
      </div>
      {data.by_ticker.length > 0 ? (
        <TickerTable data={data} />
      ) : (
        <p className="text-sm text-slate-500 dark:text-slate-400">Nothing was closed in {data.year}.</p>
      )}
    </div>
  );
}

export default function RealizedPnlCard() {
  const [thisYear] = useState(currentTaxYear);
  const [year, setYear] = useState(thisYear);
  const { data, loading, error, refetch } = useRealizedPnl(year);

  return (
    <Card dataTestid="realized-pnl-card">
      <div className="flex flex-wrap items-center justify-between gap-2 mb-4">
        <div className="flex items-center gap-2">
          <h3 className="text-lg font-semibold text-slate-900 dark:text-white">Realized P&amp;L</h3>
          <Badge tone="amber" title={data?.method} testid="realized-pnl-estimated">
            Estimated
          </Badge>
        </div>
        <select
          aria-label="Tax year"
          data-testid="realized-pnl-year"
          value={year}
          onChange={(event) => setYear(Number(event.target.value))}
          className="px-2 py-1 text-sm rounded-md border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 text-slate-700 dark:text-slate-200"
        >
          {Array.from({ length: PRIOR_YEARS + 1 }, (_, i) => thisYear - i).map((option) => (
            <option key={option} value={option}>
              {option === thisYear ? `${option} (to date)` : option}
            </option>
          ))}
        </select>
      </div>

      {loading && (
        <div className="space-y-2" aria-busy="true">
          {[0, 1, 2].map((i) => (
            <div key={i} className="h-6 animate-pulse rounded bg-slate-200 dark:bg-slate-700" />
          ))}
        </div>
      )}
      {error && (
        <p className="text-sm text-red-700 dark:text-red-300">
          {error}{' '}
          <button type="button" onClick={refetch} className="underline">
            Try again
          </button>
        </p>
      )}
      {data && (
        <>
          <Figures data={data} />
          <p
            data-testid="realized-pnl-method"
            className="mt-4 text-xs text-slate-500 dark:text-slate-400"
          >
            Estimated: {data.method}.
          </p>
        </>
      )}
    </Card>
  );
}
