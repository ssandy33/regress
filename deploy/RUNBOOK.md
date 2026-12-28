# Deploy Runbook

Operational reference for the regress VPS (prod + QA stacks on one box).

## Disk reclamation

The box accumulates Docker build cache and dangling images over time. The
deploy pipeline reclaims space automatically; this section documents the
signals and the manual break-glass.

### Automatic pre-deploy reclaim at 85%

The first thing the SSH deploy does on the box, before `docker login`,
`git reset --hard` or `docker compose pull`, is log `df -h /` and
`docker system df`. If `/` is at or above 85%, it then runs:

```bash
docker container prune -f
docker image prune -af
docker builder prune -af
```

and logs both reports again, so the deploy log shows the space reclaimed.

- It never touches volumes, database files, backups or running containers.
- It covers the whole box: a QA deploy also removes *stopped* prod containers and
  their images (and vice versa). Redeploy that stack to bring it back.
- If `/` is still full afterwards, the space is not Docker's: check backups and logs.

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

This check runs after the automatic reclaim above, so the Summary tab shows the
level *after* reclaiming. If you still see the warning, Docker cleanup was not enough.

### Routine 24h unused-image prune

At the end of every successful deploy, after `docker image prune -f`, the deploy runs:

```bash
docker image prune -af --filter "until=24h"
```

This removes images that no container uses and that were built more than 24 hours
ago. Old digest-pinned GHCR images are not "dangling", so the plain prune keeps
them. Rollbacks are unaffected as long as GHCR is reachable: they pull the older
images again.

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
  containers — running images are not build cache, and the image prunes only
  remove images no container uses. Both prod and QA containers stay `Up`.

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

## Live Post-Deploy Test Account & Secrets

Live checks sign in as a dedicated GitHub account listed in `READONLY_USERS`, never as
Shawn (#510). Shawn creates the account and sets every secret by hand. No script,
workflow or agent does it.

What the account can do:

- Every `GET`, plus the `POST` endpoints that only compute: option scan and relax,
  regression, recovery plan, and CSV import preview.
- Any other request gets `403 {"detail": "Read-only account cannot modify data"}`.
- Every MCP write tool refuses it, even if its token has a write scope.
- Some reads still save data the app derives itself, such as cached prices.

It sees the same real balances and positions as the owner, so protect it like a real
login.

### 1. Create the GitHub account

1. Sign out of GitHub, or use a private window, and create a new account with its own
   email address. GitHub allows one free machine account per person.
2. Turn on two-factor authentication. Keep the password and recovery codes in the
   password manager, not in GitHub Actions.
3. Do not add it to any repository or organization. It only proves who is signing in.

### 2. Add it to `READONLY_USERS`

Do QA first (`~/regress-qa`), then production (`~/regress`). The release containing #510
must be deployed there.

1. On the server, edit the `.env` file in that directory:

   ```bash
   ALLOWED_USERS=<shawn's GitHub username>
   READONLY_USERS=<test account username>
   ```

   - **`ALLOWED_USERS` must not be empty.** Once either list has a name, only listed
     users can sign in, so setting `READONLY_USERS` alone locks Shawn out.
   - If a name is in both lists, read-only wins. Never put Shawn's own name in
     `READONLY_USERS`.
2. Redeploy so the containers pick up the change. A plain restart does not re-read
   `.env`.

   ```bash
   gh workflow run deploy.yml -f environment=qa
   gh workflow run deploy.yml -f environment=production -f ref=<current release tag>
   ```

3. Check that both backends see the name:

   ```bash
   docker exec qa-backend printenv READONLY_USERS
   cd ~/regress && docker compose -f docker-compose.prod.yml exec -T backend printenv READONLY_USERS
   ```

### 3. Mint a token

Run this on the server. The script reads `NEXTAUTH_SECRET` inside the container, so the
secret never leaves the box. **Never put `NEXTAUTH_SECRET` in GitHub Actions**: anyone
holding it can sign in as any user.

```bash
# QA
docker exec qa-backend python -m scripts.mint_readonly_test_tokens \
  --username <test account username> --type session

# Production
cd ~/regress && docker compose -f docker-compose.prod.yml exec -T backend \
  python -m scripts.mint_readonly_test_tokens --username <test account username> --type session
```

| `--type` | What it is | Used by |
|---|---|---|
| `session` | Web sign-in cookie | `LIVE_SESSION_COOKIE` (`npm run test:e2e:live`) |
| `mcp` | `regress:read` MCP token (production only; QA has no MCP) | `MCP_LIVE_ACCESS_TOKEN` (`scripts.mcp_live_smoke`) |
| `api` | Bearer token for `/api/*` | `curl` checks |

- Tokens last 15 minutes. `--ttl-minutes` accepts 1 to 60. They cannot be renewed.
- The script refuses any name that is not in `READONLY_USERS`.
- Only the token goes to stdout, so it can be piped. Do not paste it into chat, an issue
  or a log.

### 4. Check that it is read-only

Mint an `api` token into `TOKEN`, then:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $TOKEN" \
  https://<host>/api/settings                              # expect 200
curl -s -w '\n%{http_code}\n' -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://<host>/api/journal/trades/does-not-exist         # expect 403
```

The second call is safe even if the setup is wrong: that trade does not exist, so a
writable account gets 404. If you see 404, stop and fix `READONLY_USERS`.

### 5. Configure GitHub Actions

`_post-deploy-verify.yml` runs the live checks (see "Post-deploy verification and
rollback" above). It reads the secrets from the GitHub Environment it runs against.

1. In the repository, open **Settings → Environments** and use `qa` and `production`,
   so each has its own values.
2. The site addresses need no setup: the workflow passes them in. Set them yourself only
   when running a suite by hand:

   | Variable | `qa` | `production` |
   |---|---|---|
   | `LIVE_BASE_URL` | `https://qa.<domain>` | `https://<domain>` |
   | `MCP_LIVE_BASE_URL` | not used | `https://<domain>` |

3. Just before a run, mint a token and pipe it straight into its secret. Run this on a
   computer with `gh` signed in and SSH access to the server:

   ```bash
   set -o pipefail
   ssh <user>@<server> "docker exec qa-backend python -m scripts.mint_readonly_test_tokens \
     --username <test account username> --type session --ttl-minutes 30" \
     | gh secret set LIVE_SESSION_COOKIE --env qa
   ```

   For production, run the production command from step 3 over SSH with
   `--env production`. Do the same with `--type mcp` for `MCP_LIVE_ACCESS_TOKEN`.
4. Start the workflow before the token expires, and delete the secret afterwards. **An
   expired secret fails the checks**: in `production` that rolls prod back, and in `qa` it
   blocks promotion.

To automate this later, have the job mint its own token over SSH with the existing
`DEPLOY_*` secrets and hide it with `::add-mask::` before using it. No stored token is
needed then.

### Turn it off

- Remove the name from `READONLY_USERS`, check it is not in `ALLOWED_USERS`, and redeploy.
  Its API and MCP tokens stop working at once. Keep `ALLOWED_USERS` set: with both lists
  empty, any GitHub account can sign in.
- To cancel every MCP token right away, including Shawn's:
  `docker compose -f docker-compose.prod.yml exec backend python -m app.cli mcp-revoke`
- Delete `LIVE_SESSION_COOKIE` and `MCP_LIVE_ACCESS_TOKEN` from GitHub Actions.
