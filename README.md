# Keeporr v1.6

A one-time Jellyfin library review for a self-hosted server. Users receive personal links, vote on each TV series, and submit a mandatory review. The administrator sees decisions, storage estimates and participation. **Keeporr never deletes, modifies, or unmonitors media.**

## Install from GitHub Container Registry (Unraid)

The workflow in `.github/workflows/docker.yml` tests the application, builds an amd64 Docker image, smoke-tests it, and publishes `ghcr.io/grimiock-v1/keeporr:latest` and an immutable-by-convention commit SHA tag when code is pushed to `main`. The first package is private by default; the repository owner must explicitly make the container package public for anonymous Unraid pulls, or configure registry authentication for a private package. This is independent of whether the source repository is public. Never commit `.env`, real API keys, databases, or user-specific voting links.

After the image is published, copy `unraid/my-Keeporr.xml` to `/boot/config/plugins/dockerMan/templates-user/my-Keeporr.xml` on Unraid (download the file while signed in if the repository is private). Prepare the bind mount once from the Unraid terminal:

```sh
mkdir -p /boot/config/plugins/dockerMan/templates-user
mkdir -p /mnt/user/appdata/keeporr/data
chown 10001:10001 /mnt/user/appdata/keeporr/data
chmod 700 /mnt/user/appdata/keeporr/data
```

Use a local appdata pool with SQLite-compatible locking. If the template is in a public repository, you can install it from the terminal after publication:

```sh
wget -O /boot/config/plugins/dockerMan/templates-user/my-Keeporr.xml https://raw.githubusercontent.com/GrimIock-v1/keeporr/main/unraid/my-Keeporr.xml
```

Open **Docker > Add Container > Template > Keeporr**. Set the admin password, leave demo mode enabled, and apply. The web interface is at `http://YOUR-UNRAID-IP:8098/admin`. In this installation method, the database is stored in the mapped appdata directory, not the Compose named volume. To switch from demo to live, edit the container, set `DEMO_MODE=false`, configure the upstream URLs and API keys, and use a new empty appdata folder (create it with the same ownership) to preserve the demo database separately. Leave account suspension disabled until tested against a disposable non-admin account. For updates use Unraid's standard Check for Updates / Update action; back up the database first.

## Quick start on Unraid (local build)

1. Extract the project to `/mnt/user/appdata/keeporr/project/` (the folder containing `compose.yaml`). Open an Unraid terminal:

   ```sh
   cd /mnt/user/appdata/keeporr/project
   cp .env.example .env
   chmod 600 .env
   nano .env
   ```

2. Set a unique long admin password (at least 16 characters). Keep `DEMO_MODE=true` for the first launch. If your chosen password contains `$`, `#` or spaces, single-quote it in `.env`.
3. Build and launch (requires Docker Compose v2; on Unraid install the Compose Manager plugin if `docker compose version` is unavailable):

   ```sh
   docker compose up -d --build
   docker compose logs --tail=50
   ```

4. Browse to `http://YOUR-UNRAID-IP:8098/admin` on your trusted local network. In-app login: username `admin`, password from `.env`. Sessions use an HttpOnly, SameSite=Strict cookie scoped to `/api/admin`, expire after eight hours, and are invalidated by sign-out or a container restart. The cookie is Secure on HTTPS. Plain HTTP on a trusted LAN does not encrypt credentials or sessions; use local HTTPS if the network is not trusted. HTTP Basic authentication is no longer supported.
5. Create a demo campaign, copy a personal link, open it in a private browser tab, vote, submit, then refresh the admin dashboard. Demo accounts and shows are synthetic. No live API calls or account writes occur.

## Connect to your real library

Before switching to live mode, remove **only the demo database** if you no longer need it. From the project directory:

```sh
docker compose down -v
nano .env
```

`down -v` permanently deletes Keeporr's named database volume, including any campaigns and votes. Do not run it on an actual campaign, especially when users are suspended. It does not touch your Jellyfin or Sonarr volumes.

Set:

```dotenv
DEMO_MODE=false
JELLYFIN_URL=http://YOUR-UNRAID-IP:8096
JELLYFIN_API_KEY=your-jellyfin-api-key
SONARR_URL=http://YOUR-UNRAID-IP:8989
SONARR_API_KEY=your-sonarr-api-key
SONARR_API_VERSION=v3
ALLOW_ACCOUNT_SUSPENSION=false
PUBLIC_BASE_URL=https://your-public-keeporr-hostname
```

- Jellyfin: Dashboard > API Keys > add a key for Keeporr. Use the server's actual base URL including any configured base path, but no trailing `/Items` or `/web`.
- Sonarr: Settings > General > Security > API Key. Use its server base URL. Sonarr is optional; leave **both** Sonarr URL and API key empty to omit storage estimates. The v3 endpoint targets Sonarr v3/v4. For Sonarr v5, `SONARR_API_VERSION=v5` is configurable but not live-tested.
- Use LAN IPs reachable from the container, not `localhost`. The app needs no media filesystem mounts.
- `PUBLIC_BASE_URL` is optional and should be the external HTTPS origin (no trailing path); if blank, links use the current browser origin. Set it if administering via LAN while distributing internet-accessible links.

Restart:

```sh
docker compose up -d --build
```

Create a campaign. All enabled Jellyfin accounts are selected by default, including your administrator account so you can vote too; admins are never suspended. Uncheck service accounts or accounts you wish to exempt. All users only see series returned by Jellyfin for their user ID. Large libraries may take time to snapshot; keep the admin page open, and use a sufficiently long reverse-proxy timeout if needed. If a sync fails, no campaign is created.

## Remote access

For remote users, put Keeporr behind your HTTPS reverse proxy (e.g. Nginx Proxy Manager) on a dedicated subdomain. Point it to the Unraid IP and port 8098. Do not expose raw port 8098 directly to the internet. Restrict `/admin` and `/api/admin/` to your LAN/VPN or an admin IP allowlist at the proxy; the separate admin session authentication is not a replacement for HTTPS or network restrictions. Allow `/vote`, `/api/vote`, `/api/vote/*`, `/api/poster/*`, and `/assets/*` for voting. Do not add URL query logging or request-header logging. Use HTTPS on untrusted networks.

A link looks like `https://your-host/vote#<secret>`. Send it privately to its intended recipient. The token is a bearer credential, not verified identity: anyone possessing the link can vote on that user's behalf. New links are derived from a random per-user nonce and a server secret in the protected SQLite database; hashes are retained for validation. Admins can redisplay all links at any time. Links issued before v1.3 remain valid but cannot be recovered; explicitly replace an old link if needed. Reissuing a link invalidates the old one and preserves votes. Protect database backups as credentials. The fragment is removed from the address bar on load and stored for the tab session. Links stay valid for the campaign, including after the deadline, so suspended users can finish. Closing the campaign invalidates all voting links, including read and poster access. Links remain valid after the voting deadline until the campaign closes so suspended users can complete it. Admins may revoke one link and reissue it without losing votes; revocation is blocked when an account still needs restoration or active enforcement applies. Do not share links publicly.

### Cloudflare Tunnel hardening

Use a public HTTPS hostname such as `keeporr.example.com` and set `PUBLIC_BASE_URL=https://keeporr.example.com`. Point the tunnel at port 8098. Keep the default original Host header (do not override it with the LAN IP). Configure a Cloudflare WAF block for both `/admin` and `/api/admin` prefixes on the public hostname, normalize paths to the origin, and bypass caching for Keeporr. Alternatively use a proxy that forwards only public routes. Never publish the origin directly or expose the Docker API. Test from a cellular connection that the two admin paths return 403 and a valid voting link works.

Application-level admin protection rejects the public hostname and Cloudflare request headers. By default administration accepts literal RFC1918/ULA LAN IP addresses or loopback/localhost Host headers. If you use a LAN DNS name, set `ADMIN_ALLOWED_HOSTS` to exact comma-separated LAN hostnames/IPs, without ports (e.g. `10.0.0.48,metroplex.local`). A configured list replaces the defaults. These are defense-in-depth checks, not a substitute for firewall/network isolation: an arbitrary client can set its own Host header if it can reach the origin. Do not set a tunnel host override to an allowed admin name. The server ignores forwarded client IP headers; application limits are shared behind a tunnel, so use Cloudflare edge rate limits for per-client throttling.

The service limits API requests using bounded per-minute global/socket-peer and bearer buckets, throttles failed admin authentication, rejects mutation bodies over 1 MiB (including chunked requests), and limits concurrent poster retrieval and response sizes. Limits reset when the process restarts and may temporarily affect legitimate users during abuse. Security log messages omit credentials, request bodies and URLs. Dependency auditing runs in GitHub Actions as an advisory check; review any findings before deploying. This is not an independent security audit. Keep API keys and database backups private, rotate exposed keys, leave account suspension off until tested, and shut down the public tunnel when finished.

## Voting and cleanup rules

- Seven vote options: finished/delete, finished/keep, recommend, watching, planned, terrible/delete, uninterested/delete. All options remain available to allow corrections to imperfect Jellyfin history.
- Scrollable series list, largest matched shows first; progress automatically saves. Phones collapse answered cards; submitting with missing votes filters to unanswered series. Final submission requires a vote on every assigned show. A bulk action is available only for explicitly selected, unreviewed, unwatched, non-favorite shows with known episode counts.
- A single keep/recommend/watching/planned vote protects the show. A delete candidate requires deletion votes from **every assigned voter** and all of them to have submitted. Missing votes are not consent. Draft keep votes protect conservatively.
- View individual votes and export CSV. Final submissions are locked. Closing a campaign freezes votes. To run another, close the current campaign first; the UI displays the most recent campaign only. Export results before starting a new campaign.
- The snapshot captures visible series and episode progress, not live playback. New items after the campaign begins are not included. Add an existing active Jellyfin user from Participation to assign the intersection of their visible series and the original snapshot, without changing existing voters or their votes. Admin should check excluded users, recently added content, active viewing and current Sonarr data before deleting. Storage matching uses unique TVDB/TMDB/IMDb IDs; unmatched/ambiguous and duplicate matches are marked unknown rather than guessing by title. Storage figures are Sonarr file sizes, not guaranteed reclaimed physical bytes (hard links, duplicates, etc.).
- Delete manually in Sonarr, and adjust monitoring as appropriate to avoid redownloads.

## Optional account enforcement (experimental until verified on your server)

**Leave disabled until you test the full flow on a disposable non-admin Jellyfin account.** Use a campaign that includes that account only and a short future deadline. Keep a separate working Jellyfin admin login available.

1. Set `ALLOW_ACCOUNT_SUSPENSION=true` in `.env` and run `docker compose up -d`.
2. In Keeporr admin, enable automatic suspension for the campaign. Both the environment switch and campaign switch are required.
3. After the deadline, the service checks every minute for incomplete, selected non-admin accounts and uses Jellyfin's policy API to disable eligible accounts. It reads the existing policy and changes only `IsDisabled`. Already-disabled and administrator accounts are skipped. On submission, it attempts to restore accounts it recorded as suspended. It retries owned restorations periodically; ambiguous suspension writes are flagged for manual review rather than blindly retried.
4. Turning enforcement off or closing the campaign attempts to restore accounts Keeporr suspended. Verify all suspension records clear before stopping the service, disabling the environment switch, or deleting the database. The app cannot restore accounts while offline or when its API key is invalid. If you manually disable an account for an unrelated reason after Keeporr already suspended it, turn off/reconcile its enforcement first; Jellyfin has no separate suspension-owner flag.
5. If needed, re-enable users manually in Jellyfin's admin dashboard and use Keeporr's **Reconcile manually** action. For an ambiguous write, always verify actual account state yourself. A pending or owned record blocks new campaigns until resolved.

The policy endpoint and payload have been verified against API documentation, but the actual live enable/disable behavior, active playback handling, and Jellyfin version compatibility must be tested on your server. Only one application worker/instance should use the database.

## Data and maintenance

SQLite is persisted in the `keeporr-data` Docker named volume. For an Unraid appdata bind mount instead, change the service volume mapping to `/mnt/user/appdata/keeporr/data:/data`, create the directory, and set its ownership to UID 10001 (container user); use a local disk/pool with SQLite-compatible locking. Stop the container before copying the DB for backup; never discard a database holding active suspension records. Keep your `.env` secure. No API keys are sent to browsers. The admin can see individual votes and viewing counts. No third-party scripts or external poster services are used.

```sh
docker compose logs -f
docker compose up -d --build
docker compose stop
```

Source: Python/FastAPI + SQLite, vanilla HTML/CSS/JS, one Docker container. `tests/test_app.py` covers demo campaign flow, authorization, vote persistence, bulk restrictions, link rotation, protection decisions, mocked Sonarr ID matching, and mocked policy changes. Run with `python -m pytest -q tests` after installing dependencies plus pytest and httpx in a local Python environment. No live server or Docker daemon was available during development.

API references: https://api.jellyfin.org/ and https://sonarr.tv/docs/api/.

### Removing and restoring participants

In Participation, select **Remove participant** to exclude someone from the open campaign without deleting their Jellyfin account, media, saved votes or submission status. Their old link is invalidated immediately, and their votes no longer count toward progress, deletion recommendations or CSV exports. Restore them from **Removed participants** to recover their original ballot and issue a new link. Other participants and their links remain unchanged. Keep at least one participant in the campaign; suspended accounts must first be restored and reconciled in Jellyfin. Removed users are exempt from campaign suspension. Before deleting any media, independently check the preferences of removed or otherwise excluded users. The database migration adds a default-active column without altering existing votes or links.
