# Deploy Runbook

Operational reference for the regress VPS (prod + QA stacks on one box).

## Disk reclamation

The box accumulates Docker build cache and dangling images over time. The
deploy pipeline reclaims space automatically; this section documents the
signals and the manual break-glass.

### 85% pre-flight disk signal (#371)

Before every `docker compose pull`, the SSH deploy
(`.github/workflows/_deploy-ssh.yml`) runs a `df`-based pre-flight check on
`/`:

- Threshold: `DISK_WARN_PCT=85`.
- It always logs an informational line — `Disk headroom: / at N% (threshold 85%).` —
  and surfaces it to the run's Summary tab via the `::DISK_RESULT::` marker.
- If `/` is at or above 85%, it emits a `::warning::` annotation naming the
  host. **The warning is non-fatal by design** — it must not block the very
  deploy that reclaims space (see the builder prune below).

If you see the warning repeatedly, run the break-glass full reclaim below.

### 168h builder-prune bound (#369)

At the end of every deploy, after `docker image prune -f` (which removes only
dangling images), the deploy runs:

```bash
docker builder prune -f --filter until=168h
```

- `docker builder prune` removes dangling/unreferenced build cache by default.
- The `--filter until=168h` (7-day) age bound additionally preserves the last
  week of warm cache, so routine CI rebuilds stay fast.
- It never touches cache referenced by the currently-running prod + QA
  containers — running images are not build cache, and `docker image prune -f`
  only removes dangling images. Both prod and QA containers stay `Up`.

Verify after a deploy: `docker system df` shows reclaimed build cache;
`docker compose -f docker-compose.prod.yml ps` and the QA `ps` both show
containers `Up`.

### Break-glass: full reclaim

When the 85% warning persists or the box is critically low on space, run a
full, unbounded build-cache reclaim on the box:

```bash
docker builder prune -af
```

This removes **all** build cache (not just cache older than 168h), so the next
CI build will be a cold build. Use only when the bounded prune is not enough.

## Post-deploy verification and rollback (#504)

After each deploy, `_post-deploy-verify.yml` checks the live site:

| Result | Meaning | Effect |
|---|---|---|
| `passed` | A signed-in suite ran and nothing failed | None |
| `skipped` | Public checks passed, no signed-in suite ran (missing credentials) | Warning only |
| `failed` | A check failed | Alert and red run; **prod is rolled back** |
| empty | The checks could not be set up (npm, GitHub) | Alert and red run, no rollback |

A commit whose QA verification failed can't be promoted to prod until it passes. If
the cause wasn't the code, re-run the `verify-qa` job itself, not "failed jobs":
the verify job reports failure as an output, so GitHub shows it as green.

### QA gate before production (#505)

A full release, or a manual production deploy, first runs the same checks against the
live QA site (`gate-qa-before-prod`). Nothing is promoted or deployed until it is done.

| Gate result | Effect |
|---|---|
| `passed` | Promotion goes ahead |
| `skipped` | Promotion goes ahead, with a warning in the run summary |
| `failed` or empty | **Promotion is blocked**, prod is untouched, alert and red run |

The gate checks whatever QA is running now, which may be newer than the release. When
it blocks, fix QA (or replace an expired QA credential), then re-run the
`gate-qa-before-prod` job itself; the jobs after it follow. As above, "failed jobs"
won't do, because GitHub shows the gate job as green.

### Secrets

All are optional. Set the first four per GitHub Environment (`qa`, `production`),
because each site has its own sign-ins.

- `MCP_LIVE_ACCESS_TOKEN` (production): see the warning below.
- `LIVE_SESSION_COOKIE`, or `LIVE_STORAGE_STATE_B64`; optionally `LIVE_SESSION_COOKIE_NAME`.
- `SLACK_WEBHOOK_URL` (repository): a webhook created for `#bot-reports`. Without it,
  alerts still arrive as GitHub issues labeled `post-deploy-alert`.

**An expired credential counts as a failure, so it rolls prod back.** MCP access
tokens last one hour: set a fresh one just before a release and delete it after. An
expired Schwab sign-in also fails the MCP smoke. An expired QA credential blocks
production promotion.

### What a rollback does

It redeploys the newest earlier full release whose own Deploy run succeeded, using
the image digests promoted under that tag, then checks the site again. It does not
restore the database: the older code runs against the current data.

It covers a deploy that finished but fails verification. If `deploy-prod` itself
fails, nothing is rolled back.

### Rolling back by hand

Run the Deploy workflow with `environment: production` and `ref` set to the older
release tag.
That deploy is verified too, so if its checks also fail, prod moves back one more
release. Remove an expired credential first.

The QA gate applies here too: while QA is failing, this deploy is blocked. If prod
can't wait for QA to be fixed, deploy the older tag over SSH on the box, following the
steps in `_deploy-ssh.yml` (the compose file needs both image digests exported).

## Synthetic monitoring (#509)

`synthetic-monitor.yml` runs the same production checks every 2 hours, Mon–Fri during
US market hours (7am–1pm AZ), or on demand from the Actions tab. It only alerts, and
only on `failed`: Slack, one open GitHub issue labeled `synthetic-monitor-alert`
(repeat failures become comments; close it once fixed), and a red run. It never rolls
prod back.

It uses the `production` secrets above, so the one-hour life of
`MCP_LIVE_ACCESS_TOKEN` matters here too:

- **Not set:** the Schwab, price and provider checks don't run. The result is
  `skipped`, with no alert.
- **Set but expired:** every run fails and alerts until the token is replaced or
  deleted.
