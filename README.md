# Regress — Personal Wheel-Strategy Trading Cockpit

A personal trading operating system for disciplined wheel-strategy traders. Regress connects research, options scanning, portfolio-aware decision support, and trade journaling into one feedback loop — so you can define your system, run it consistently, find disciplined entries, and learn from outcomes.

It is not broker execution, predictive AI, or a generic charting platform. It is the cockpit around your existing brokerage workflow.

![Screenshot placeholder](docs/screenshot.png)

## Features

- **Options Scanning** — Surface disciplined wheel entries (cash-secured puts, covered calls) filtered by your rules, with earnings-adjacent expirations excluded
- **Portfolio-Aware Decision Support** — Position context, assignment risk, and buying-power impact alongside every candidate trade
- **Trade Journaling** — Capture entries, exits, and notes so each cycle feeds back into the next
- **Regression Analysis** — Linear, multi-factor, and rolling models for the research side of the loop, with comparison mode to normalize 2-5 assets
- **Macro & Real Estate Context** — FRED economic series, Case-Shiller metro indices, and Zillow zip-code data for broader market backdrop
- **Session Management** — Save, reload, and share analysis configurations across the research loop
- **Chart Annotations** — Mark dated events and decisions on charts
- **Data Quality Indicators** — Source badges, staleness warnings, alignment notes
- **Plain-English Interpretation** — Auto-generated summaries of statistical results
- **Dark Mode** — Full dark/light theme support
- **Export** — CSV data export and Plotly chart image export

## Prerequisites

- **Docker** and **Docker Compose** (recommended), or:
  - Python 3.12+
  - Node.js 20+
- **FRED API Key** (free) — [Get one here](https://fred.stlouisfed.org/docs/api/api_key.html)
  - Required for interest rates, housing indices, and economic data
- **Schwab API credentials** — Required for stock/index/commodity data and options scanning
- **Alpha Vantage API Key** (free, optional) — [Get one here](https://www.alphavantage.co/support/#api-key)
  - Used for earnings calendar data (25 requests/day on free tier)
  - Options scanner works without it but won't exclude earnings-adjacent expirations
  - In production, save it as the GitHub Actions secret `ALPHA_VANTAGE_API_KEY`; the deploy copies it to the server

## Quick Start (Docker)

```bash
# Clone the repository
git clone <repo-url> regression_tool
cd regression_tool

# Set up environment variables
cp backend/.env.example backend/.env
# Edit backend/.env and add your keys:
#   FRED_API_KEY        — required for economic data (https://fred.stlouisfed.org/docs/api/api_key.html)
#   SCHWAB_APP_KEY      — required for market data (register at https://developer.schwab.com)
#   SCHWAB_APP_SECRET   — required for market data
#   ALPHA_VANTAGE_API_KEY — optional, for earnings calendar (https://www.alphavantage.co/support/#api-key)

# Build and run
docker-compose up --build

# Frontend: http://localhost:3000
# Backend API: http://localhost:8000
# API docs: http://localhost:8000/docs
```

## Development Setup (without Docker)

### Backend

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Set up environment
cp .env.example .env
# Edit .env with your FRED API key

# Run
uvicorn app.main:app --reload
# API available at http://localhost:8000
```

### Frontend

```bash
cd frontend
npm install
npm run dev
# App available at http://localhost:3000
# Vite proxies /api/* to localhost:8000
```

### Running Tests

```bash
cd backend
source .venv/bin/activate
pytest tests/ -v
```

## Architecture

### System Context

```mermaid
graph TB
    User["Trader"]
    App["Regress<br/><i>FastAPI + React</i>"]
    Schwab["Schwab API<br/><i>Stocks, indices, options</i>"]
    FRED["FRED API<br/><i>Rates, housing, economic data</i>"]
    Zillow["Zillow Research<br/><i>ZHVI home values by zip</i>"]
    AV["Alpha Vantage<br/><i>Earnings calendar</i>"]

    User -->|"HTTPS"| App
    App -->|"HTTPS + OAuth"| Schwab
    App -->|"HTTPS + API key"| FRED
    App -->|"HTTPS (CSV)"| Zillow
    App -->|"HTTPS + API key"| AV

    style App fill:#438DD5,color:#fff
    style Schwab fill:#999,color:#fff
    style AV fill:#999,color:#fff
    style FRED fill:#999,color:#fff
    style Zillow fill:#999,color:#fff
```

### Container Diagram

```mermaid
graph TB
    User["Trader"]

    subgraph sys ["Regress"]
        Frontend["Frontend SPA<br/><i>React 19, Plotly, Tailwind CSS</i>"]
        Backend["Backend API<br/><i>FastAPI, Python 3.12</i>"]
        DB[("SQLite<br/><i>Cache, sessions, settings</i>")]
    end

    Schwab["Schwab API"]
    FRED["FRED API"]
    Zillow["Zillow Research"]
    AV["Alpha Vantage"]

    User -->|"HTTPS"| Frontend
    Frontend -->|"HTTP/JSON"| Backend
    Backend -->|"SQLAlchemy"| DB
    Backend -->|"OAuth + httpx"| Schwab
    Backend -->|"fredapi (throttled)"| FRED
    Backend -->|"CSV download"| Zillow
    Backend -->|"REST API"| AV

    style Frontend fill:#438DD5,color:#fff
    style Backend fill:#438DD5,color:#fff
    style DB fill:#438DD5,color:#fff
    style Schwab fill:#999,color:#fff
    style AV fill:#999,color:#fff
    style FRED fill:#999,color:#fff
    style Zillow fill:#999,color:#fff
```

### Backend Components

```mermaid
graph TB
    subgraph Routers
        RR["Regression Router<br/><i>linear, multi-factor,<br/>rolling, compare</i>"]
        DR["Data Router<br/><i>GET /data/{ticker}<br/>GET /data/zillow/{zip}</i>"]
        AR["Assets Router<br/><i>search, case-shiller,<br/>suggest</i>"]
        SR["Sessions Router<br/><i>CRUD /sessions</i>"]
        STR["Settings Router<br/><i>config, cache mgmt,<br/>backups</i>"]
        HR["Health Router<br/><i>source checks</i>"]
    end

    subgraph Services
        DF["Data Fetcher<br/><i>Source detection, retry,<br/>Schwab + FRED throttle</i>"]
        RS["Regression Service<br/><i>OLS, ADF stationarity,<br/>VIF, Durbin-Watson</i>"]
        CS["Cache Service<br/><i>Frequency-aware TTL,<br/>fresh/stale retrieval</i>"]
        BS["Backup Service<br/><i>SQLite backup/restore</i>"]
        TR["Transforms<br/><i>Align datasets,<br/>frequency inference</i>"]
    end

    DB[("SQLite<br/><i>cache, sessions,<br/>app_settings</i>")]
    Schwab["Schwab API"]
    FRED["FRED API"]
    Zillow["Zillow Research"]
    AV["Alpha Vantage"]

    RR --> RS
    RR --> DF
    RR --> TR
    DR --> DF
    AR --> DF
    SR --> DB
    STR --> CS
    STR --> BS
    HR --> AV
    HR --> FRED

    DF --> CS
    DF --> Schwab
    DF --> FRED
    DF --> Zillow
    CS --> DB
    BS --> DB

    style RR fill:#438DD5,color:#fff
    style DR fill:#438DD5,color:#fff
    style AR fill:#438DD5,color:#fff
    style SR fill:#438DD5,color:#fff
    style STR fill:#438DD5,color:#fff
    style HR fill:#438DD5,color:#fff
    style DF fill:#1168BD,color:#fff
    style RS fill:#1168BD,color:#fff
    style CS fill:#1168BD,color:#fff
    style BS fill:#1168BD,color:#fff
    style TR fill:#1168BD,color:#fff
    style DB fill:#438DD5,color:#fff
    style Schwab fill:#999,color:#fff
    style AV fill:#999,color:#fff
    style FRED fill:#999,color:#fff
    style Zillow fill:#999,color:#fff
```

### Frontend Components

```mermaid
graph TB
    subgraph Pages
        AP["AnalysisPage<br/><i>Main analysis UI</i>"]
        SP["SettingsPage<br/><i>FRED key, cache, backups</i>"]
        HP["HelpPage<br/><i>Docs & data sources</i>"]
    end

    subgraph UI ["UI Components"]
        Layout["Layout<br/><i>Header, Sidebar,<br/>OfflineBanner</i>"]
        Controls["Controls<br/><i>AssetSelector, DateRange,<br/>ComparePicker, ModeSelector</i>"]
        Charts["Charts<br/><i>Regression, Comparison,<br/>Residual, Rolling, Compare</i>"]
        Results["Results<br/><i>StatsPanel, Interpretation,<br/>DataQuality, Export</i>"]
    end

    subgraph State ["State Management"]
        UR["useRegression<br/><i>Analysis state & modes</i>"]
        US["useSessions<br/><i>Save/load sessions</i>"]
        UA["useAssetSearch<br/><i>Search with offline fallback</i>"]
        UH["useSourceHealth<br/><i>Data source availability</i>"]
    end

    API["API Client<br/><i>Axios, 30s timeout</i>"]
    CTX["Contexts<br/><i>Theme (dark/light),<br/>Offline awareness</i>"]
    Backend["Backend API"]

    AP --> Layout
    AP --> Controls
    AP --> Charts
    AP --> Results

    AP --> UR
    AP --> US
    Controls --> UA
    Layout --> UH

    UR --> API
    US --> API
    UA --> API
    UH --> API
    Layout --> CTX

    API -->|"HTTP/JSON"| Backend

    style AP fill:#438DD5,color:#fff
    style SP fill:#438DD5,color:#fff
    style HP fill:#438DD5,color:#fff
    style Layout fill:#438DD5,color:#fff
    style Controls fill:#438DD5,color:#fff
    style Charts fill:#438DD5,color:#fff
    style Results fill:#438DD5,color:#fff
    style UR fill:#1168BD,color:#fff
    style US fill:#1168BD,color:#fff
    style UA fill:#1168BD,color:#fff
    style UH fill:#1168BD,color:#fff
    style API fill:#1168BD,color:#fff
    style CTX fill:#1168BD,color:#fff
    style Backend fill:#999,color:#fff
```

### Key Design Decisions

| Decision | Detail |
|---|---|
| **Cache-first fetching** | All data checks SQLite cache before calling external APIs |
| **Frequency-aware TTL** | Daily data cached 24h, monthly/quarterly cached 7 days |
| **Stale fallback** | If API fails after retries, serves stale cache with `is_stale` flag |
| **Schwab market data** | OAuth-authenticated access to Schwab API for quotes and options |
| **FRED throttle** | Thread-safe 500ms minimum interval between calls |
| **Exponential backoff** | 3 attempts with 2-10s waits (Schwab) and 1-4s waits (FRED) |
| **Stationarity checks** | ADF test + auto-differencing for non-stationary series |

### Project Structure

```
regression_tool/
├── backend/                    # Python/FastAPI
│   ├── app/
│   │   ├── main.py             # App entry, lifespan, CORS, error handlers
│   │   ├── config.py           # Settings (pydantic-settings)
│   │   ├── routers/            # API endpoints
│   │   │   ├── assets.py       # Asset search, Case-Shiller list, suggestions
│   │   │   ├── data.py         # Historical data (auto-detect source)
│   │   │   ├── regression.py   # Linear, multi-factor, rolling, compare
│   │   │   ├── sessions.py     # CRUD for saved sessions
│   │   │   └── settings.py     # App settings, cache management
│   │   ├── services/
│   │   │   ├── data_fetcher.py # Schwab/FRED/Zillow with cache + retry
│   │   │   ├── regression.py   # Regression computation engines
│   │   │   └── cache.py        # SQLite cache with freshness rules
│   │   ├── models/
│   │   │   ├── database.py     # SQLAlchemy models
│   │   │   └── schemas.py      # Pydantic request/response schemas
│   │   └── utils/
│   │       └── transforms.py   # Dataset alignment, frequency detection
│   └── tests/
├── frontend/                   # React + Vite
│   ├── src/
│   │   ├── api/client.js       # Axios API wrapper
│   │   ├── components/
│   │   │   ├── layout/         # Header, Sidebar, Layout, LoadingSkeleton
│   │   │   ├── controls/       # AssetSelector, DateRangePicker, ComparePicker, etc.
│   │   │   ├── charts/         # Plotly charts for each regression mode
│   │   │   ├── results/        # StatsPanel, Interpretation, Annotations, Export
│   │   │   ├── sessions/       # Save/load sessions
│   │   │   └── settings/       # Settings page, Setup wizard
│   │   ├── hooks/              # useRegression, useAssetSearch, useSessions
│   │   ├── context/            # ThemeContext (dark/light mode)
│   │   └── utils/              # Formatters, CSV export
│   └── nginx.conf              # Production SPA + API proxy config
└── docker-compose.yml
```

## API Documentation

When the backend is running, interactive API docs are available at:

- **Swagger UI**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **ReDoc**: [http://localhost:8000/redoc](http://localhost:8000/redoc)

### Key Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/health` | Health check |
| GET | `/api/assets/search?q=` | Search assets |
| GET | `/api/data/{ticker}` | Historical data |
| POST | `/api/regression/linear` | Linear regression |
| POST | `/api/regression/multi-factor` | Multi-factor OLS |
| POST | `/api/regression/rolling` | Rolling regression |
| POST | `/api/regression/compare` | Compare assets |
| GET | `/api/settings` | App settings |

## Tech Stack

**Backend**: Python 3.12, FastAPI, SQLAlchemy, SQLite, httpx, fredapi, statsmodels, scipy, pandas, tenacity

**Frontend**: React 18, Vite, Tailwind CSS, Plotly.js, Axios, React Router, react-datepicker, react-hot-toast

**Infrastructure**: Docker, nginx, Docker Compose

## Production Deployment

Deploy to a single VPS (Hetzner, DigitalOcean, or similar) with automatic HTTPS via Caddy.

**Estimated cost:** $4.50–6/month for a small VPS with 2GB+ RAM.

> **Before deploying, read [SECURITY.md](SECURITY.md).** It documents the
> mandatory hardening requirements for a production deployment: SQLite database
> file permissions and service-account ownership, running as a non-root user,
> and keeping FastAPI port 8000 behind a reverse proxy. The bundled `deploy/`
> scripts and `docker-compose.prod.yml` satisfy these requirements; the doc
> explains how to verify them and how to reproduce the hardened setup on other
> infrastructure.

### Prerequisites

- A VPS with 2GB+ RAM running Ubuntu/Debian
- A domain name (e.g., `regression.yourdomain.com`)
- DNS A record pointing your domain to the server's IP address
- A FRED API key ([get one free](https://fred.stlouisfed.org/docs/api/api_key.html))

### Deploy to a fresh server

```bash
# SSH into your server
ssh root@your-server-ip

# Clone the repo
git clone <repo-url> /opt/regression-tool
cd /opt/regression-tool

# Run the deploy script
sudo bash deploy/deploy.sh
```

The script will:
- Install Docker and configure the firewall (UFW)
- Prompt for your domain name, FRED API key, and optional basic auth credentials
- Build and start all containers (Caddy + backend + frontend)
- Print your live URL when done

### Update to latest version

```bash
cd /opt/regression-tool
bash deploy/update.sh
```

Pulls latest code, rebuilds containers, and cleans up old images.

### Backup the database

```bash
cd /opt/regression-tool
bash deploy/backup.sh
```

Creates a timestamped copy of the SQLite database and prints an `scp` command to download it.

### Check status

```bash
cd /opt/regression-tool
bash deploy/status.sh
```

Shows container health, resource usage, HTTPS cert expiry, and recent backend logs.

### Friends-only access (basic auth)

To restrict access to your group, add these to your `.env` file:

```
BASIC_AUTH_USER=myusername
BASIC_AUTH_PASS=mypassword
```

Then restart Caddy:

```bash
docker compose -f docker-compose.prod.yml restart caddy
```

To remove basic auth, delete those lines from `.env` and restart Caddy.

Basic auth covers the whole site, so it also blocks the Claude connector below.

### Connect Claude

Regress can act as a custom connector, so you can ask Claude about your positions,
open options, cash, trade history, realized gains by tax year, option scans, trading rules, watchlist, the
Schwab sign-in status and whether it is safe to issue trade tickets. If you allow it, it can also edit your saved trading rules — the
same set the web **Settings → Trading Rules** page edits, through the same validation —
and add tickers to or remove them from your watchlist. It cannot place, change or cancel
an order, change anything at Schwab, or change your journal or trade data. The one thing
it saves outside the trading rules and the watchlist is a refreshed Schwab token, the
same way the app does.

The thirteen tools are `get_positions`, `get_open_options`, `get_cash`,
`get_trade_history`, `get_realized_pnl`, `scan_option_chain`, `get_rules`, `get_watchlist`,
`get_connection_status`, `get_health_status` (all read-only), `set_rules` (edits the saved trading rules
only, supports `dry_run` for a validate-only preview), and `add_to_watchlist` /
`remove_from_watchlist` (edit the watchlist only; `add_to_watchlist` checks the ticker
with Schwab first).

**What an option scan covers**

- `cash_secured_put` scans the tickers you name, and only those on your Regress watchlist.
- `covered_call` scans every stock you hold 100 or more shares of (up to 20 at a time).
  Name tickers to scan only some of them. The watchlist plays no part.

**Earnings dates in option scans**

`scan_option_chain` leaves out expirations within the earnings buffer (a saved trading
rule, 7 days by default) of the next earnings date. `next_earnings_date_status` says where
that date comes from, in order of preference:

| Status | Source |
|--------|--------|
| `override` | A date you set by hand. Ignored once it has passed. |
| `confirmed` | Alpha Vantage's earnings calendar, or else a date Nasdaq shows as expected. |
| `estimated` | A date Nasdaq worked out from past reports. Failing that, one projected by Regress: the same quarter last year plus 364 days, or the usual gap between reports. Not announced by the company. |
| `unknown` | None of the above, so nothing was filtered for earnings. |

`next_earnings_date_source` names the source: `override`, `alpha_vantage_calendar`,
`nasdaq` or `projected_from_history`. `earnings_sources_tried` lists the ones asked. When
Alpha Vantage's calendar gave no date, `null_reasons.next_earnings_date` says why for each
source that failed. If Alpha Vantage refused the request, the reason is one of:

| Reason | Meaning |
|--------|---------|
| `rate_limited` | The request limit is used up (25 a day on the free tier). |
| `invalid_key` | The API key is wrong or missing. |
| `premium_only` | The request needs a paid plan. |
| `refused` | Alpha Vantage gave no reason. Its earnings calendar never does. |

After a refusal Regress does not call Alpha Vantage again for 15 minutes. One calendar
request covers every ticker and is reused for 12 hours, as are Nasdaq's dates. Report
history is reused for 7 days. Nasdaq needs no key.

Set, list and remove your own dates with the signed-in REST API. The connector only reads
them, and the scanner in the web app does not use them:

```
GET    /api/settings/earnings-overrides
PUT    /api/settings/earnings-overrides/AAL   {"date": "2027-01-26"}
DELETE /api/settings/earnings-overrides/AAL
```

**Reading and writing are approved separately**

Each kind of writing is gated by its own OAuth scope (`rules:write` for the trading
rules, `watchlist:write` for the watchlist) and is off by default. To let an already
connected client write, disconnect the connector, reconnect it, and on the Regress
approval screen tick the **Change your saved trading rules** box, the **Change the
Regress watchlist** box, or both. Neither one grants the other. A read-only token keeps
working for every read tool, including `get_watchlist`; a write tool whose scope is
missing refuses with a clear re-authorization message.

Scopes the server advertises in its OAuth metadata:

| Scope | What it allows | Default on the approval screen |
|-------|----------------|--------------------------------|
| `regress:read` | The ten read tools (positions, options, cash, trades, realized gains, scans, rules, watchlist, connection status, health status). | Always granted on a successful sign-in. |
| `rules:write` | `set_rules` (edits your saved trading rules). | **Unchecked** — you tick it to grant. |
| `watchlist:write` | `add_to_watchlist` and `remove_from_watchlist` (edit your Regress watchlist). | **Unchecked** — you tick it to grant. |
| `offline_access` | Standard refresh-token hint. | Passed through unchanged. |

The approval screen offers every write box to anyone in `ALLOWED_USERS`, even when
the client asked only for `regress:read`. Approving without ticking a box issues a
read-only token, whatever the client asked for. A `READONLY_USERS` login sees no
write boxes and cannot be granted a write scope, even by a crafted form. Unknown
scopes submitted on the form are ignored for everyone.

**Turn off every MCP write at once**

Set `MCP_WRITES_ENABLED=false` in the server `.env` and restart the backend.
Every MCP write tool then refuses (with a message that names the env var), even
for a client that already holds `rules:write` or `watchlist:write`. Reads are unaffected and no
token is revoked. Flip it back to `true` and existing write-scoped tokens
resume working — no re-authorization round is needed.

**Set it up once**

1. Create a [GitHub OAuth App](https://github.com/settings/developers) just for
   this, with the callback URL `https://<your-domain>/oauth/github/callback`.
2. Save its client ID and secret as the GitHub Actions secrets
   `MCP_GITHUB_CLIENT_ID` and `MCP_GITHUB_CLIENT_SECRET`. The production deploy
   copies them into the server's `.env`. If you don't deploy with GitHub Actions, set
   them in `.env` yourself. Make sure `ALLOWED_USERS` holds only your GitHub
   username: everyone listed there can connect, and if it is empty nobody can.
3. Deploy, then restart Caddy so it picks up the new routes:
   `docker compose -f docker-compose.prod.yml restart caddy`

**Add it to Claude**

1. In Claude, open **Settings → Connectors** and add a custom connector.
2. Enter `https://<your-domain>/mcp`. Leave the client ID and secret empty.
3. Select **Connect**, sign in to GitHub, and approve the request.

**Other MCP clients (Grok Bot, MCP Inspector, Claude Desktop, …)**

Any standards-compliant MCP client works too. Point it at `https://<your-domain>/mcp`
and let it register itself via RFC 7591 dynamic client registration. The server
accepts RFC 8252 §7.3 loopback redirect URIs out of the box — `http://localhost:<port>/<path>`,
`http://127.0.0.1:<port>/<path>` and `http://[::1]:<port>/<path>`, with any port
and any path — so a client that listens on an ephemeral local port can complete
the OAuth flow without any per-client allowlist entry. Two hosted redirects are
accepted by default: Claude's, and the `www.cursor.com` one that Grok Bot signs in
through. Other non-loopback `http` and `https` redirects are refused unless added to
`MCP_ALLOWED_REDIRECT_URIS`; setting it replaces both defaults. Grok Bot also registers
a `cursor://` app link, which the server ignores and never redirects to.

**When a value is null**

Claude gets a reason with every missing value. An old price is not missing: it comes with
its quote time, its age and a `price_status` of `live`, `last_session` (the market is
closed) or `stale`. The usual reason for a null is the Schwab sign-in, which lasts 7 days.
After that, prices and cash balances stay null until you reconnect Schwab in Regress
settings.

**Checking the Schwab sign-in**

Ask the connector `get_connection_status` to see how long the Schwab sign-in has left.
It returns `ok`, `expiring_soon` (two days or less), `expired` or `not_connected` with
`issued_at`, `expires_at`, `hours_remaining`, and an absolute `reconnect_url` pointing
at Regress settings. The same `schwab_connection` block (status and expiry) is also
embedded in `get_cash` and `get_positions`, so a caller sees expiry without an extra
call. `issued_at` is the last real Schwab login; the automatic access-token refresh does
not extend the 7 days. No tokens are ever returned or logged.

**Journal sync and open options**

New option trades are copied from every linked Schwab account into the journal by a
background job: shortly after startup, every 10 minutes on weekdays from 6:00 to 14:30
Arizona time, and hourly otherwise (`JOURNAL_SYNC_*` in `.env.example`). The first sync
starts the day after the newest trade in the journal, so CSV history is not read again.
Stock trades are not copied. `get_connection_status` has a `journal_sync` block with the
last run, last success and last error; `GET /api/journal/sync` returns the same, and
`POST /api/journal/sync` runs a sync now.

`get_open_options` and `get_cash` also check Schwab's live positions. An option Schwab has
and the journal lacks is listed with `source: schwab_position`, a journal row Schwab no
longer shows has `at_schwab: false`, and a `journal_out_of_sync` note says what differs.
The cash securing puts comes from Schwab's short puts, per account; if they cannot be read,
`cash_securing_puts_source` is `journal` and free cash can be too high.

**Realized gains by tax year**

`get_realized_pnl` takes an optional `year` (the current one by default, up to six back) and
returns the same data as `GET /api/pnl/realized?year=YYYY` and the dashboard's **Realized P&L**
card: closed lots split into short-term and long-term, and within each into stock and options.
It is an estimate, computed first in, first out from your live Schwab transactions and, for
closes Schwab does not have, from the Regress journal. It can differ from Schwab's 1099-B. Things to know:

- It reads the tax year plus the two years before it. A lot opened earlier has no known cost:
  its row is listed with a null result, left out of the totals and counted in `excluded_rows`.
- The premium of an assigned option moves into the stock's cost (puts) or proceeds (calls).
- A loss is flagged as a wash sale when the same stock was bought within 30 days either side.
  The basis is never adjusted.
- Without a Schwab sign-in every figure is null, with the reason.
- Schwab only knows an account since it was opened. Closes it does not have, such as those
  from before, come from the journal: those rows have `source: "journal"`, count in every
  total, and are summed in `totals.journal_realized_pnl` (`totals.journal_rows` counts them).
  Options are matched by contract and quantity, stock sales by quantity and date; where both
  sources have a close, Schwab's is used.
- Positions moved in from another account are openings, not sales (`transferred_in`). Their
  cost is Schwab's average price for the holding, or else the cost on the transfer;
  `basis_source` says which. Their purchase date comes from the journal. Without one the term
  is unknown, and the result counts in the total but in neither term.
- `complete` is false when neither source shows how a trade was closed, when a close has no
  opening trade, when Schwab sent something that could not be read, or when history or
  holdings could not be read in full. The totals are then partial, and `warnings` names the
  contracts and dates. Smaller differences between Schwab and the journal are listed too, but
  do not make the result incomplete.
- `diagnostics` counts, per year read, what Schwab returned and what was skipped and why. It
  also lists each account's first transaction date, the positions moved in, and up to 20
  transactions Schwab left unclear (`raw_samples`). It holds no account numbers, ids or
  hashes, and numbers in descriptions are masked.
- Schwab's transactions are kept in memory for 15 minutes, so a new trade can take that long
  to appear.

**Checking before a trade ticket**

`get_health_status` is a red light for anything that issues trade tickets. Issue none
unless `safe_to_issue_tickets` is `true`, and treat a failed call as red. `status` is the
worst of three checks, and `reasons` explains every check that is not green:

| Check | Red | Yellow |
|-------|-----|--------|
| `schwab` | Not connected, expired, failing to refresh, or 6 hours or less left | 48 hours or less left, or expiry unknown |
| `quotes` | Any open position's stock quote is stale, missing or has no quote time | – |
| `providers` | Alpha Vantage unreachable twice in a row, the latest within the last hour | Its latest call failed in any other way (such as quota used up), or it has no API key |

Yellow still allows tickets. Alpha Vantage is never called by this check: its state comes
from calls Regress already made, and is forgotten when the backend restarts. Signed-in
users get the same answer from `GET /api/health/trading-readiness`.

Scans look up a missing earnings date from Alpha Vantage, which counts toward its daily
limit. The connector keeps the date in memory and does not save it.

**Revoke access**

- Everything at once, on the server:
  `docker compose -f docker-compose.prod.yml exec backend python -m app.cli mcp-revoke`
- One person: remove them from `ALLOWED_USERS` and `READONLY_USERS`, then redeploy. Their tokens stop
  working right away.
- Turn the connector off: delete both GitHub Actions secrets, clear
  `MCP_GITHUB_CLIENT_ID` in the server's `.env`, and redeploy.
- Removing the connector in Claude, or the OAuth App's access in GitHub, does not
  by itself cancel tokens already issued. Run the command above as well.

### DNS setup

Create an **A record** in your DNS provider:

| Type | Name | Value |
|------|------|-------|
| A | regression (or your subdomain) | Your server's IP address |

Caddy will automatically obtain and renew HTTPS certificates from Let's Encrypt once DNS is pointing correctly.

### Architecture (production)

```
Internet → Caddy (HTTPS, :80/:443)
              ├── /api/*  → Backend (FastAPI, internal only)
              ├── /mcp, /oauth/*, /.well-known/oauth-* → Backend (Claude connector)
              └── /*      → Frontend (nginx, internal only)
```

Backend port 8000 is **not** exposed to the internet — only Caddy can reach it
via Docker's internal network. This is a **security requirement**, not just an
architectural choice: FastAPI port 8000 must never be published directly to the
internet, and a reverse proxy with HTTPS (Caddy or nginx) is required for any
production deployment. See [SECURITY.md](SECURITY.md) section 3 for details.

## Contributing

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/my-feature`)
3. Make your changes
4. Run tests (`pytest tests/ -v`)
5. Commit and push
6. Open a Pull Request
