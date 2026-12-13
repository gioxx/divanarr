# Divanarr

See what everyone on your couch has watched, across Jellyfin, Plex and Tracearr, in one place. ("Divano" is Italian for couch.)

Divanarr rises from the ashes of my two earlier apps, [watched-by-all](https://github.com/gioxx/watched-by-all) and [trakt-multi-scrobbler](https://github.com/gioxx/trakt-multi-scrobbler), and replaces both.

## Features

- One catalog of what household members watched, merged from Jellyfin, Plex and Tracearr.
- "All" view with movies and shows, show pages with episode lists, and a history view.
- Per-person watched status; a season counts as complete only when every regular episode is watched (specials are ignored).
- Poster cache with configurable size and lifetime.
- Mobile-first UI with bottom navigation on phones and a sidebar on larger screens.
- Light, dark and system themes; English and Italian.
- Library filter: on refresh Divanarr reads what Jellyfin and Plex still hold. A household switch in Settings (on by default) hides titles that are in neither any more; Trakt still receives every view. Nothing is hidden until every configured server has been read, and titles without external ids are never hidden.
- Single container, all data in one volume (SQLite database and posters).
- Optional Trakt sync: send what your household watched to one or more Trakt accounts, with per-title rules.
- Quick links: add shortcuts to your other services (Sonarr, Radarr, Prowlarr, Transmission and more) in Settings. They show in the sidebar, or under a grid button on phones, with the projects' own logos bundled in the app.

Plex friends are available only through Tracearr.

## Requirements

- At least one source: Tracearr, Jellyfin or Plex (API key or token required).
- Docker, or Python 3.12+ and Node.js for local development.

## Configuration

All configuration is through environment variables.

| Variable | Default | Description |
| --- | --- | --- |
| `DATA_DIR` | `/data` | Where `divanarr.db` and `posters/` are stored. |
| `TRACEARR_URL` | | Tracearr base URL, e.g. `https://tracearr.example.local`. |
| `TRACEARR_APIKEY` | | Tracearr public API key. |
| `JELLYFIN_URL` | | Jellyfin base URL, e.g. `https://jellyfin.example.local`. |
| `JELLYFIN_APIKEY` | | Jellyfin admin API key (created in the Jellyfin dashboard), so every user's watched status can be read. |
| `PLEX_URL` | | Plex base URL, e.g. `https://plex.example.local`. |
| `PLEX_TOKEN` | | Token of the Plex server admin account. |
| `REFRESH_MINUTES` | `30` | Interval between background refreshes. |
| `WATCH_THRESHOLD` | `0.95` | Progress ratio counted as watched, only for sources without an explicit watched flag. |
| `HTTP_TIMEOUT` | `10` | Timeout in seconds for calls to sources. |
| `POSTER_MAX_HEIGHT` | `500` | Maximum cached poster height in pixels. |
| `POSTER_CACHE_TTL_HOURS` | `72` | How long cached posters are kept. |
| `TRAKT_CLIENT_ID` | | Trakt API application client id. Trakt is disabled when this or the secret is empty. |
| `TRAKT_CLIENT_SECRET` | | Trakt API application client secret. |
| `TRAKT_API_URL` | `https://api.trakt.tv` | Trakt API base URL. |
| `MIRROR_WINDOW_HOURS` | `24` | Window in hours for matching plays across servers; must be 0 or more. |
| `TRAKT_EVENTS` | `true` | Listen to Tracearr events to refresh early after a stream stops. |
| `PORT` | `8090` | HTTP port. |
| `ALLOWED_HOSTS` | | Comma-separated host names the app answers to, e.g. `divanarr.example.local,192.0.2.10`. Bare names only, no scheme or port. Requests for any other host get a 400, which blocks DNS rebinding. `localhost` and `127.0.0.1` stay allowed for the healthcheck. Empty (the default) answers only IP addresses (IPv4, or IPv6 in brackets, any port) and `localhost`: set it as soon as you reach Divanarr by a name, such as through a reverse proxy. |

At least one source (URL plus key or token) must be configured, otherwise the app refuses to start.

## Run with Docker

```bash
docker run -d --name divanarr \
  -p 8090:8090 \
  -v divanarr-data:/data \
  -e JELLYFIN_URL=https://jellyfin.example.local \
  -e JELLYFIN_APIKEY=your-api-key \
  ghcr.io/gioxx/divanarr:latest
```

Or use the included `docker-compose.yml`, filling in your own URLs and keys:

```bash
docker compose up -d
```

Images are published for `linux/amd64` and `linux/arm64` as `ghcr.io/gioxx/divanarr` and `gfsolone/divanarr` (Docker Hub). `latest` follows the newest release; every release also has its own tag, such as `0.1.0`. To build the image yourself:

```bash
docker build -t divanarr .
```

The container runs as an unprivileged user (uid 10001) and exposes `/healthz` for health checks. If you bind-mount a host folder on `/data` instead of using a named volume, make it writable by uid 10001:

```bash
mkdir -p ./data && sudo chown 10001 ./data
```

## Trakt

Trakt is optional and stays off until you set `TRAKT_CLIENT_ID` and `TRAKT_CLIENT_SECRET`.

1. Create a Trakt API app at <https://trakt.tv/oauth/applications> (any name; use `urn:ietf:wg:oauth:2.0:oob` as redirect URI) and copy its client id and secret into the two variables.
2. Restart Divanarr and open **Trakt** in the navigation. Choose **Connect a Trakt account**: the device flow shows a code and a link. Open the link, enter the code and approve. Repeat for every Trakt account you want to feed.
3. Choose whose watches go to Trakt ("source people"). With none selected, the whole household counts.

How it works:

- **Rules.** Each Trakt account has its own rule per title: default, send or block. By default movies go to every account and shows to none, so opt shows in per account from **Titles and rules**.
- **Writes.** Every write is a history entry with the original watch date. A title is sent once per account, and a rewatch only when it is a new play. A title with no TMDB, IMDb or TVDB id is never sent and is listed as skipped.
- **Baseline.** Nothing watched before an account was connected is sent automatically.
- **Backlog preview.** Older history is proposed in a preview: uncheck what you do not want, then send, or dismiss it.
- **Timing.** A sync runs after every refresh. When Tracearr is configured, `TRAKT_EVENTS` makes Divanarr listen to its events and refresh early when a stream stops.

### Coming from watched-by-all

Divanarr replaces watched-by-all. Nothing needs importing: give Divanarr the same source URLs and keys (Jellyfin, Plex, Tracearr) and it reads everything from the servers on its first refresh.

### Import from trakt-multi-scrobbler

Settings has an "Import from trakt-multi-scrobbler" card. Stop trakt-multi-scrobbler before importing, so the two apps never send to Trakt at the same time. Then upload the backup ZIP of the old app: it brings over the accounts with their tokens, the per-title rules, the selected Jellyfin users (as source people) and the point each account had synced to. What the old app already sent is recorded without sending it again. Run a refresh first, so there is history to match against. Each imported account then waits for a backlog preview.

Use the **same** Trakt client id and secret as the old app: the imported tokens were issued to that app and stay valid only with its credentials.

## Backup and restore

Settings → Maintenance downloads a backup of the database and restores one. The backup holds no Trakt tokens: the accounts, their rules and their history are in it, but not the access to Trakt. After any restore, every Trakt account needs reconnecting, also when the backup comes from an older version that still carried tokens (they are discarded). The Trakt page marks each such account with "Reconnect needed" and a Reconnect button: approve the code with the same Trakt user and the account picks up where it was. Nothing is sent to Trakt until then. Every account also starts again from the moment of the restore: history since the backup goes through the backlog preview, which skips what Trakt already has, instead of being sent automatically. A restore upload goes through everything in front of the app: behind Cloudflare it is limited by Cloudflare's request body limit (about 100 MB on the Free and Pro plans). Restore larger backups from your LAN, connecting to the container directly.

## Security

Divanarr has a single admin user and no login of its own. Put access control in front of it (for example Cloudflare Zero Trust or an authenticating reverse proxy) and do not expose it directly to the internet.

Divanarr answers only the host names it knows, against DNS rebinding (a web page making your browser talk to Divanarr under the attacker's own domain). With `ALLOWED_HOSTS` empty it answers only IP addresses and `localhost`, and logs this at startup; a request for any name gets a 400. To reach it by name, for example `divanarr.example.local` behind a reverse proxy, list that name in `ALLOWED_HOSTS`.

## Local development

```bash
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
npm ci
npm run build:css       # or: npm run watch:css
.venv/bin/pytest -q
JELLYFIN_URL=https://jellyfin.example.local JELLYFIN_APIKEY=key DATA_DIR=./data \
  .venv/bin/python -m divanarr
```

## License

GNU Affero General Public License v3.0 only. See [LICENSE](LICENSE).
