# Divanarr

See what everyone on your couch has watched, across Jellyfin, Plex and Tracearr, in one place. ("Divano" is Italian for couch.)

## Features

- One catalog of what household members watched, merged from Jellyfin, Plex and Tracearr.
- "All" view with movies and shows, show pages with episode lists, and a history view.
- Per-person watched status; a season counts as complete only when every regular episode is watched (specials are ignored).
- Poster cache with configurable size and lifetime.
- Mobile-first UI with bottom navigation on phones and a sidebar on larger screens.
- Light, dark and system themes; English and Italian.
- Single container, all data in one volume (SQLite database and posters).

Plex friends are available only through Tracearr. Trakt sync is coming in a later release.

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

Images are published as `ghcr.io/gioxx/divanarr` and `gfsolone/divanarr`, starting with the first release tag. Until then, build the image locally:

```bash
docker build -t divanarr .
```

The container runs as an unprivileged user (uid 10001) and exposes `/healthz` for health checks. If you bind-mount a host folder on `/data` instead of using a named volume, make it writable by uid 10001:

```bash
mkdir -p ./data && sudo chown 10001 ./data
```

## Backup and restore

Settings → Maintenance downloads a backup of the database and restores one. A restore upload goes through everything in front of the app: behind Cloudflare it is limited by Cloudflare's request body limit (about 100 MB on the Free and Pro plans). Restore larger backups from your LAN, connecting to the container directly.

## Security

Divanarr has a single admin user and no login of its own. Put access control in front of it (for example Cloudflare Zero Trust or an authenticating reverse proxy) and do not expose it directly to the internet.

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

MIT. See [LICENSE](LICENSE).
