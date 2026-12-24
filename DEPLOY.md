# Ubuntu Production Deployment

This document describes the current production deployment for the repository.

Use this document when you want to deploy the current multi-service stack with external OAuth/OIDC sign-in on a server from scratch.

If you are upgrading an older production installation that already uses the split Docker Compose stack but still relies on the old local sign-in flow, follow [migrate.md](migrate.md) first. That migration keeps the existing Compose topology and persistent volumes, but it changes the production authentication model.

## Target Topology

The current production stack uses Docker Compose with:

- `scamscreener-db` as the internal MariaDB service
- `scamscreener-hub` as the internal Training Hub service
- `scamscreener-api` as the internal public Lowest BIN, Bazaar, and player/profile API service
- `marketguard-hub` as the internal public MarketGuard frontend under `/market/`
- `caddy` as the internal HTTP entrypoint that routes to the services above
- `scamscreener-redis` as an optional internal Redis cache when `MARKETGUARD_REDIS_ENABLED=true`

The stack does not publish any port and does not handle TLS. That is the job of an edge proxy that you run next to it (Caddy, nginx, Traefik, ...). It terminates HTTPS on `80/443` and passes requests on to `http://scamscreener-caddy:80` over the Docker network `scamscreener-edge`.

## Architecture Files

Production is driven by:

- `docker-compose.yml`
- `Caddyfile`
- `Dockerfile`
- `docker/entrypoint.sh`
- `docker/mariadb-entrypoint.sh`
- `docker/redis-entrypoint.sh`
- `scripts/preflight.sh`
- `scripts/update.py`
- `scripts/reset.py`

## Prerequisites

Before deployment, make sure:

- your public domain already points to the server
- an edge proxy on the server terminates HTTPS for that domain (section 7)
- inbound `80/tcp` and `443/tcp` are open for it
- you can SSH to the server
- you have credentials for at least one supported external sign-in provider
- you have reviewed the legal/privacy values rendered on `/impressum` and `/datenschutz`

## 1) Provision The Server

Use a fresh Ubuntu LTS host.

Recommended minimum:

- 2 vCPU
- 2 GB RAM
- 20 GB SSD

## 2) Verify DNS

Create the required DNS records for your public host.

Verify from your workstation:

```bash
dig +short scamscreener.example.com
dig +short AAAA scamscreener.example.com
```

Both lookups must resolve to your server before you start the public deploy.

## 3) Update Ubuntu

SSH to the server and install base packages:

```bash
ssh root@YOUR_SERVER_IP
apt update
apt upgrade -y
DEBIAN_FRONTEND=noninteractive apt install -y ca-certificates curl gnupg git iptables-persistent
```

## 4) Optional: Create A Deploy User

```bash
adduser scamscreener
usermod -aG sudo scamscreener
```

You can add the user to the Docker group after Docker is installed.

## 5) Apply A Host Firewall

Keep the current SSH session open while applying rules.

```bash
iptables -F INPUT
iptables -A INPUT -i lo -j ACCEPT
iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -A INPUT -p tcp --dport 22 -j ACCEPT
iptables -A INPUT -p tcp --dport 80 -j ACCEPT
iptables -A INPUT -p tcp --dport 443 -j ACCEPT
iptables -P INPUT DROP
iptables -P FORWARD ACCEPT
iptables -P OUTPUT ACCEPT
netfilter-persistent save
```

If the host has public IPv6, mirror the rules with `ip6tables`.

Do not set `FORWARD` to `DROP`; Docker needs packet forwarding.

## 6) Install Docker Engine And Compose

Install Docker from the official repository:

```bash
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
chmod a+r /etc/apt/keyrings/docker.gpg
echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | tee /etc/apt/sources.list.d/docker.list > /dev/null
apt update
apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

Verify:

```bash
docker --version
docker compose version
```

If you use the deploy user:

```bash
usermod -aG docker scamscreener
```

Reconnect afterwards or run `newgrp docker`.

## 7) Prepare The Edge Proxy And Upload The Repository

Create the network that the edge proxy and this stack share, and connect the container of the edge proxy to it:

```bash
docker network create scamscreener-edge
docker network connect scamscreener-edge YOUR_EDGE_PROXY_CONTAINER
```

The edge proxy has to pass on `Host` and set `X-Forwarded-Proto` and `X-Forwarded-For`. A complete example for Caddy:

```caddyfile
scamscreener.example.com {
	reverse_proxy scamscreener-caddy:80
}
```

`X-Forwarded-For` decides which client a request counts for in the rate limits. Private addresses and the published Cloudflare ranges are accepted as proxies. If any other public proxy or CDN sits in front of the server, add its addresses to `CADDY_EXTRA_TRUSTED_PROXIES` (space-separated IPs or CIDR ranges); otherwise all of its visitors share one rate limit.

Behind Cloudflare, the edge proxy also has to pass on the address that Cloudflare sends. Otherwise it only names the Cloudflare machine, and all players behind that machine share one rate limit. A Caddy does so once it trusts Cloudflare. Put this at the top of the edge proxy's own Caddyfile:

```caddyfile
{
	servers {
		trusted_proxies static CLOUDFLARE_RANGES
		trusted_proxies_strict
	}
}
```

Replace `CLOUDFLARE_RANGES` with the ranges from the `trusted_proxies` line of the `Caddyfile` in this repository. `grep -o '173\.245\.48\.0/20.*' Caddyfile` prints them.

A Caddyfile can only have one such block at its top. If yours already has one, for example with your `email`, add just the `servers` part to it. This needs Caddy 2.8 or newer. Run `caddy validate --config /etc/caddy/Caddyfile` in the container of the edge proxy before you restart it, because a Caddy with a broken file does not start again.

Create the deployment directory:

```bash
sudo mkdir -p /srv/scamscreener
sudo chown -R scamscreener:scamscreener /srv/scamscreener
sudo chmod 750 /srv/scamscreener
```

Clone the repository into it, so that later updates are a `git pull`:

```bash
git clone https://github.com/Tangos-Mods/scamscreener-api.git /srv/scamscreener
cd /srv/scamscreener
```

The directory should contain at least:

```text
/srv/scamscreener/docker-compose.yml
/srv/scamscreener/Caddyfile
/srv/scamscreener/Dockerfile
/srv/scamscreener/.env.example
/srv/scamscreener/scripts/update.py
/srv/scamscreener/scripts/migrate.py
/srv/scamscreener/scripts/reset.py
```

## 8) Create `.env.production`

Start from the example:

```bash
cp .env.example .env.production
nano .env.production
chmod 600 .env.production
```

Set the base production values:

```env
CADDY_SITE_ADDRESS=scamscreener.example.com

TRAINING_HUB_ENV=production
TRAINING_HUB_PUBLIC_BASE_URL=https://scamscreener.example.com
TRAINING_HUB_ENFORCE_HTTPS=true
TRAINING_HUB_ALLOWED_HOSTS=scamscreener.example.com
TRAINING_HUB_RETENTION_AUTO_ENABLED=true

SCAMSCREENER_DB_MANAGED=true
SCAMSCREENER_DB_NAME=scamscreener_hub
SCAMSCREENER_DB_USER=scamscreener
SCAMSCREENER_REDIS_MANAGED=true

TRAINING_HUB_SECRET_KEY=SET_A_REAL_SECRET_WITH_AT_LEAST_32_CHARACTERS
TRAINING_HUB_ADMIN_SUBJECTS=YOUR_NUMERIC_GITHUB_USER_ID

TRAINING_HUB_SITE_PROJECT_CLASSIFICATION=Private non-commercial community project
TRAINING_HUB_SITE_OPERATOR_NAME=YOUR_LEGAL_NAME_OR_ENTITY
TRAINING_HUB_SITE_POSTAL_ADDRESS=YOUR_SERVICEABLE_POSTAL_ADDRESS
TRAINING_HUB_SITE_CONTACT_CHANNEL=YOUR_PUBLIC_CONTACT
TRAINING_HUB_SITE_PRIVACY_CONTACT=YOUR_PRIVACY_CONTACT
TRAINING_HUB_SITE_HOSTING_LOCATION=Ashburn, Virginia, USA

MARKETGUARD_HYPIXEL_API_KEY=SET_A_REAL_HYPIXEL_API_KEY
MARKETGUARD_PLAYERS_RATE_LIMIT_PER_MINUTE=3
MARKETGUARD_PLAYERS_MAX_UPSTREAM_CONCURRENCY=4
MARKETGUARD_API_DOCS_ENABLED=false
TRAINING_HUB_API_DOCS_ENABLED=false
```

Then configure at least one external provider block.

GitHub OAuth example:

```env
TRAINING_HUB_GITHUB_OAUTH_CLIENT_ID=YOUR_GITHUB_CLIENT_ID
TRAINING_HUB_GITHUB_OAUTH_CLIENT_SECRET=YOUR_GITHUB_CLIENT_SECRET
TRAINING_HUB_GITHUB_OAUTH_ALLOWED_LOGINS=your-github-login
```

Authelia OIDC example:

```env
TRAINING_HUB_AUTHELIA_OIDC_ISSUER_URL=https://auth.example.com
TRAINING_HUB_AUTHELIA_OIDC_CLIENT_ID=YOUR_AUTHELIA_CLIENT_ID
TRAINING_HUB_AUTHELIA_OIDC_CLIENT_SECRET=YOUR_AUTHELIA_CLIENT_SECRET
TRAINING_HUB_AUTHELIA_OIDC_ALLOWED_USERNAMES=your-authelia-username
```

Optional MarketGuard Redis cache:

```env
MARKETGUARD_REDIS_ENABLED=true
MARKETGUARD_REDIS_DB=0
MARKETGUARD_REDIS_REQUIRE_TLS=false
MARKETGUARD_REDIS_CACHE_TTL_SECONDS=60
MARKETGUARD_REDIS_KEY_PREFIX=marketguard:response
MARKETGUARD_REDIS_MAXMEMORY=128mb
MARKETGUARD_REDIS_MAXMEMORY_POLICY=allkeys-lru
```

Important notes:

- `SCAMSCREENER_DB_MANAGED=true` tells the app containers to use the bundled internal MariaDB service
- the managed MariaDB container generates and persists strong app/root passwords on first boot
- if `TRAINING_HUB_SECRET_KEY` is omitted, the app generates one in `/app/data/runtime`; for production, set it explicitly
- at least one external provider must be configured, otherwise the public login flow has no usable sign-in method
- set `TRAINING_HUB_ADMIN_SUBJECTS` to your account id, for GitHub the number that `https://api.github.com/users/<name>` shows. The hub does not go by the name, because somebody else can take it after a rename
- `TRAINING_HUB_GITHUB_OAUTH_ALLOWED_LOGINS=*` lets everybody with a GitHub account in, once you have switched on "New accounts can be created" under Admin > Users
- the hub sends no emails, and it stores neither email addresses nor passwords
- keep `TRAINING_HUB_TRUSTED_PROXIES=127.0.0.1` unless you know you need more; proxies in front of the stack belong into `CADDY_EXTRA_TRUSTED_PROXIES` instead
- if a key appears twice in the file, the last one counts, as in Docker Compose
- `/docs`, `/redoc`, and `/openapi.json` should stay disabled publicly unless you intentionally expose them
- keep `WEB_CONCURRENCY=1` while `/api/v1/players` uses its process-local per-IP limiter; Redis shares cached responses but not rate-limit state
- Redis only holds player and player-finance responses. Lowest BIN and Bazaar are served from memory, and the API also starts and runs while Redis is down
- keep `MARKETGUARD_BACKGROUND_REFRESH_ENABLED=true`; the single worker relies on snapshots being refreshed off the request path
- use Admin Analytics > Metrics to inspect Player QUERY cache hit rate, response time, active upstream loads, and upstream failures before raising `MARKETGUARD_PLAYERS_MAX_UPSTREAM_CONCURRENCY`

## 9) Run Preflight

Before the first deploy:

```bash
bash scripts/preflight.sh
```

This checks:

- required files exist
- required production values exist
- Caddy host and public base URL match
- GitHub OAuth and Authelia OIDC blocks are complete when enabled
- at least one external provider is configured
- the account id of the admin is set
- MariaDB and Redis settings are coherent for Compose
- Compose resolves successfully

## 10) Start The Stack

Build and start production:

```bash
python3 scripts/update.py
```

This performs:

- preflight validation unless you pass `--skip-preflight`
- `docker compose build --pull`
- `docker compose up -d --remove-orphans`
- health waiting for the DB, hub, API, and market services
- a final recreate of `caddy`, which has to become healthy as well
- removal of the Redis container if Redis has been switched off
- persistence of an OAuth deployment marker in the shared app-data volume
- final `docker compose ps`

If you want to skip base-image pulls:

```bash
python3 scripts/update.py --skip-pull
```

Caddy and Redis are pinned to exact versions in `docker-compose.yml`, so a new release brings new versions of them. MariaDB follows the `11.4` LTS tag and is never replaced by `update.py`. To install its bug fixes, back up the database first (section 18), then run:

```bash
docker compose --env-file .env.production pull scamscreener-db
python3 scripts/update.py
```

If the server is still running the older split stack with local sign-in routes, `update.py` stops and tells you to use `python3 scripts/migrate.py` instead.

## 11) Verify Container Health

```bash
docker compose ps
docker compose logs --tail=100 scamscreener-db
docker compose logs --tail=100 scamscreener-hub
docker compose logs --tail=100 scamscreener-api
docker compose logs --tail=100 marketguard-hub
docker compose logs --tail=100 caddy
```

If Redis is enabled, also check:

```bash
docker compose logs --tail=100 scamscreener-redis
```

Expected:

- `scamscreener-db` is `healthy`
- `scamscreener-hub` is `healthy`
- `scamscreener-api` is `healthy`
- `marketguard-hub` is `healthy`
- `caddy` is `healthy`

## 12) Verify The Public Surface

From your workstation:

```bash
for path in / /hub /market/ /api/v2/lowestbin /api/v1/ready /api/v1/health /api/v1/metrics /docs; do
  curl -s -o /dev/null -w "%{http_code} $path\n" "https://scamscreener.example.com$path"
done
```

Expected:

- `/market/` and `/api/v2/lowestbin` return `200`, `/hub` redirects to the login
- `/` returns `200`, or `303` in releases without a start page
- `/api/v1/ready` returns `200`, or `206` or `503` during the first minute
- `/api/v1/health` and `/api/v1/metrics` return `403`. They only answer clients on the Docker network that ask Caddy directly, without the edge proxy
- `/docs` returns `404` unless you explicitly enabled docs

## 13) Bootstrap And Verify Admin Access

After startup:

1. open `https://scamscreener.example.com/hub`
2. sign in through the configured external provider
3. verify the user reaches `/dashboard`
4. verify admin access works for the intended account
5. open Account > Privacy, press "Get my data" or start another protected action, and verify that the hub asks for the external sign-in again

If the account is no admin, either `TRAINING_HUB_ADMIN_SUBJECTS` has another account id, or somebody else is admin already and has to make this account one under Admin > Users.

## 14) Regular Updates

**Coming from commit `efea843` or older:** the first start deletes email addresses, passwords, passkeys, and the addresses stored with sessions, and there is no way back to them except a database backup. Accounts then only exist through their GitHub or Authelia sign-in. Before the update:

- copy `.env.production` to your home directory and make a dump as in section 18. The old release does not start without the lines that you delete below
- let everybody whose account matters sign in once through GitHub or Authelia. So far the first sign-in found an old account by its email address, afterwards such an account and its uploads are out of reach. This lists the accounts that have not done it:

```bash
docker exec scamscreener-db sh -c 'exec mariadb --user=root --password="$(cat /scamscreener-shared/runtime/mariadb/root-password)" --execute="SELECT id, username, is_admin FROM users WHERE id NOT IN (SELECT user_id FROM external_identities)" scamscreener_hub'
```

Then edit `.env.production`:

- set `TRAINING_HUB_ADMIN_SUBJECTS`, otherwise preflight stops
- add whoever was only allowed by email address to `TRAINING_HUB_GITHUB_OAUTH_ALLOWED_LOGINS` or `TRAINING_HUB_GITHUB_OAUTH_ALLOWED_SUBJECTS`
- delete the lines `TRAINING_HUB_SMTP_*`, `TRAINING_HUB_ADMIN_USERNAMES`, `TRAINING_HUB_ADMIN_EMAILS`, `*_ALLOWED_EMAILS`, `TRAINING_HUB_SESSION_BIND_*`, `TRAINING_HUB_ADMIN_MFA_REQUIRED`, and `TRAINING_HUB_PASSWORD_RESET_*`, which nothing reads any more
- with Authelia, take `email` out of `TRAINING_HUB_AUTHELIA_OIDC_SCOPES`
- before you set `TRAINING_HUB_GITHUB_OAUTH_ALLOWED_LOGINS=*`, switch off "New accounts can be created" under Admin > Users. If somebody switched it on in the old release, everybody gets in right away
- set `TRAINING_HUB_RETENTION_AUTO_ENABLED=true`, otherwise preflight stops, because the cleanup is what removes old IP addresses

`update.py` rebuilds and restarts whatever is checked out; it does not fetch new commits (its `--pull` only refreshes the base image of the app). Keep `.env.production`, then run the commands below. They first print the release that is running. Note it, so that you can go back to it; a second run already prints the new one. They only rebuild if the new release could be pulled:

```bash
cd /srv/scamscreener &&
  git rev-parse HEAD &&
  git pull --ff-only origin main &&
  python3 scripts/update.py
```

If `git pull` complains about local changes in `scripts/`, only the file permissions differ, because this document used to ask for a `chmod`. Run `git checkout -- scripts` and pull again.

If it complains about other files, you changed them. Git does not overwrite your changes: keep a copy of such a file, run `git checkout -- FILE`, pull again and repeat your change in the new version.

If git says `not a git repository`, the files were uploaded, as this document used to ask for. Turn the directory into a clone once. This changes none of your files:

```bash
git clone --no-checkout https://github.com/Tangos-Mods/scamscreener-api.git ~/scamscreener-clone &&
  git -C ~/scamscreener-clone config core.fileMode false &&
  git -C ~/scamscreener-clone reset --quiet e662263 &&
  mv ~/scamscreener-clone/.git /srv/scamscreener/
```

```bash
cd /srv/scamscreener && git status --short
```

`e662263` is the last release that was meant to be uploaded. The list shows how your files differ from it, which should only be your own changes. Permissions are ignored, because an upload does not keep them. If the list shows far more, another release is running: run `git reset --quiet` in `/srv/scamscreener` with the commit of that one. Then update as above.

## 15) Logs And Restarts

Tail logs:

```bash
docker compose logs -f scamscreener-db
docker compose logs -f scamscreener-hub
docker compose logs -f scamscreener-api
docker compose logs -f marketguard-hub
docker compose logs -f caddy
```

Docker keeps the newest 150 MB per service. The database logs next to nothing and has no limit.

Restart individual services:

```bash
docker compose restart scamscreener-db
docker compose restart scamscreener-hub
docker compose restart scamscreener-api
docker compose restart marketguard-hub
docker compose restart caddy
```

A restart keeps the old settings. After a change in `.env.production`, run `python3 scripts/update.py` instead.

The app containers finish running requests for up to 10 seconds before they stop. An open "Live metrics" page always uses up that time and leaves a harmless `CancelledError` in the log.

## 16) Stop Without Deleting Data

```bash
docker compose down
```

Do not add `-v` unless you intentionally want to destroy persistent volumes.

## 17) Full Reset

Only use this for an intentional clean-room rebuild:

```bash
python3 scripts/reset.py
```

This deletes containers and persistent volumes for:

- application shared data
- MariaDB data
- Caddy certificates/config

For migration from the old stack, do not use `scripts/reset.py`. Use [migrate.md](migrate.md) instead.

## 18) Backups

Keep two backup layers:

1. application-level backups from the admin UI
2. a dump of the database plus a copy of the `scamscreener_data` volume

The dump works while the stack is running:

```bash
(
  umask 077
  docker exec scamscreener-db sh -c 'exec mariadb-dump --user=root --password="$(cat /scamscreener-shared/runtime/mariadb/root-password)" --single-transaction --all-databases' | gzip > scamscreener-db-$(date +%Y%m%d).sql.gz
)
```

Such a dump also has the IP addresses and browsers of the last days, and one from commit `efea843` or older has email addresses and password hashes too. Delete a dump as soon as you no longer need it, at the latest after the 30 days that the privacy page names for backups.

Keep the parentheses. They end the `umask` together with the dump; `git pull` would otherwise write a `Caddyfile` that Caddy cannot read.

Do not copy the files of `scamscreener_db_data` while MariaDB is running. Such a copy cannot be restored reliably; run `docker compose down` first.

Persistent volumes in the current stack:

- `scamscreener_data`
- `scamscreener_db_data`
- `caddy_data`
- `caddy_config`

## 19) Rollback Strategy

Check out the release that ran before and deploy it like an update:

```bash
cd /srv/scamscreener &&
  git checkout PREVIOUS_COMMIT &&
  python3 scripts/update.py
```

If git complains about local changes, set these files aside as in section 14 and run the commands again.

They rebuild the old release and keep the data. `docker compose up -d` is not enough: it starts the image that was built last, which is the new release. If you changed `.env.production` for the new release, restore the old file first. Restore a database backup only if the data itself is damaged.

To return to the newest release later, run `git checkout main` and continue with section 14.

If you are rolling back a migration from the old local-sign-in split stack, use the rollback section in [migrate.md](migrate.md).

## 20) Common Problems

### `network scamscreener-edge declared as external, but could not be found`

Create the network and connect the edge proxy to it, see section 7.

### The site has no certificate or does not answer

Certificates and the ports `80` and `443` belong to the edge proxy, not to this stack. Check:

- DNS points to the server
- ports `80` and `443` are reachable and used by the edge proxy
- the edge proxy is connected to `scamscreener-edge` and reaches `http://scamscreener-caddy:80`

### Visitors get `429` although they send few requests

They probably share one address. Check that the edge proxy sets `X-Forwarded-For`, that it trusts Cloudflare if Cloudflare is in front of it, and that every other public proxy in front of it is covered by `CADDY_EXTRA_TRUSTED_PROXIES`, see section 7.

### Uploads are refused with `Global upload storage capacity reached.`

This hits all uploads until there is space again. The log says whether the upload storage or the disk is full:

```bash
docker compose logs scamscreener-hub | grep "An upload was refused"
```

- Disk almost full: free some space, for example with `docker image prune` and by moving old backups away. `/admin/system` shows how much is free.
- Upload storage full: raise `TRAINING_HUB_GLOBAL_UPLOAD_STORAGE_CAP_BYTES` in `.env.production` and run `python3 scripts/update.py`. Uploads take about five times their size on the disk, so keep the value below a fifth of the free space.
- Or delete old uploads: lower `TRAINING_HUB_RETENTION_UPLOADS_DAYS` in the same way, then use "Run retention" on `/admin/system`. With `TRAINING_HUB_RETENTION_AUTO_ENABLED=true`, the hub already does so when it starts. The cases of deleted uploads stay in the case list, but new training bundles leave them out unless a newer upload has them too. Cases that the content filter held back are deleted with their upload.

### The app keeps redirecting to HTTPS

Check:

- `TRAINING_HUB_PUBLIC_BASE_URL` uses `https://`
- `TRAINING_HUB_ENFORCE_HTTPS=true`
- the edge proxy sets `X-Forwarded-Proto`
- trusted proxies were not loosened incorrectly

### Startup fails in preflight

Run:

```bash
bash scripts/preflight.sh
```

Fix the exact value the script reports before retrying the deploy.

### Uptime monitor reports the API offline or flapping

The public API keeps its Hypixel snapshots warm with a background refresher. If
uptime checks flap, work through this in order.

1. Point the monitor at `https://<host>/api/v1/ready` and accept `200` and `206`
   as up. `206` means "serving slightly stale data", not "down"; only `503`
   means no usable snapshot. Do not monitor `/api/v1/health` - it is
   intentionally `403` from public networks.
2. Look for problems of the refresher, which only logs those:

   ```bash
   docker compose logs scamscreener-api | grep "background refresh"
   ```

   No output is good. `MarketGuard background refresh is disabled` means that
   `MARKETGUARD_BACKGROUND_REFRESH_ENABLED` is set to `false`. Refreshes then
   run when a client asks and the snapshot has expired.
3. Check for repeated `background refresh failed` warnings. Those are upstream
   Hypixel or storage errors: the last good snapshot is still served (marked
   stale) and the refresher retries every
   `MARKETGUARD_BACKGROUND_REFRESH_RETRY_SECONDS`.
4. If snapshots are consistently just past their TTL, raise
   `MARKETGUARD_READINESS_FRESH_GRACE_SECONDS` rather than lowering
   `MARKETGUARD_CACHE_TTL_SECONDS`; Hypixel only regenerates these datasets
   about once per minute, so fetching more often buys nothing and burns quota.
   The grace period does not hide an outage: once clients no longer get the
   data, the endpoint returns `503`.

Behind Cloudflare, also make sure the monitor is not being served a cached
response: `/api/v1/ready` sends `Cache-Control: no-store`, so a cached `200`
there means a proxy rule is overriding origin cache headers.

### Compose starts but the app is unhealthy

Check:

- `docker compose logs --tail=200 scamscreener-hub`
- `docker compose logs --tail=200 scamscreener-api`
- `docker compose logs --tail=200 scamscreener-db`

Typical causes:

- invalid production env values
- mismatched domain settings
- missing external-auth provider credentials when that flow is enabled
- the API container failing its healthcheck because the event loop is busy; with
  background refresh enabled this should not happen, so capture
  `docker compose logs scamscreener-api` before restarting

## Final Expected State

For a healthy production deployment:

- only the edge proxy is exposed publicly
- Caddy, the hub, API, market frontend, MariaDB, and optional Redis publish no ports
- `TRAINING_HUB_ENV=production`
- `TRAINING_HUB_PUBLIC_BASE_URL` and `CADDY_SITE_ADDRESS` point to the same public host
- `/api/v2/lowestbin` and `/api/v1/bazaar` are available publicly
- `/api/v1/health`, `/api/v1/metrics`, and internal-only routes are blocked publicly
- docs endpoints are not publicly exposed unless intentionally enabled
