# Grotto

[![CI](https://github.com/StevenKight/Grotto/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/StevenKight/Grotto/actions/workflows/ci.yml)

A self-hosted streaming app for a home media library, plus the Docker stack that runs it. Grotto is the part you use: browse, search, request titles, and watch them, with progress that resumes where you left off. Everything runs on your own server on your local network, with no cloud accounts and no telemetry.

> Intended for legally obtained media. The authors take no responsibility for how the software is used.

<!-- SCREENSHOT: home page and a title detail page side by side -->

## What it does

- **Browse and search** movies, TV and anime. Browsing by category and genre shows what your server has or your indexers can find; search finds any title and shows whether your indexers have it, and keeps your recent searches
- **Title pages** that show what's on the server, what's downloading (live progress), and what can be requested, with cast, trailers, episodes and recommendations
- **Requests** with a per-user daily quota, sent on to Sonarr and Radarr
- **Playback** in the browser with continue-watching and resume, subtitles, and audio track selection
- **Personal lists and ratings** per user

## Architecture

```
browser ──> grotto-client (nginx: React build, proxies /api)
                │
                └──> grotto-api (FastAPI) ──> grotto-db (PostgreSQL 17)
                          │
                          ├──> Sonarr / Radarr   (titles, library and requests)
                          ├──> Prowlarr          (search, and what's popular on the indexers)
                          ├──> Shoko             (anime names and AniDB details, optional)
                          ├──> TMDB              (title pages only, optional)
                          └──> media files       (signed stream URLs)
```

| Part | Stack |
|---|---|
| API | Python 3.13, FastAPI, SQLAlchemy 2 (async), Alembic migrations, Pydantic, JWT access tokens with httpOnly refresh cookies, OpenAPI spec |
| Client | React 19, TypeScript, Vite, Tailwind, API client generated from the OpenAPI spec |
| Data | PostgreSQL 17 (users, requests, lists, ratings, watch progress); titles are read from Sonarr and Radarr, not stored |
| Deployment | Docker Compose; nginx serves the client and proxies `/api` so the browser sees one origin |

<!-- Optional: one or two design decisions worth explaining, e.g. why nginx proxies /api (keeps the refresh cookie same-origin, no CORS), or how stream URLs are signed. -->

## Tests

```bash
cd grotto/backend
pip install -r requirements-dev.txt
python -m pytest -q
```

Tests cover auth, browse, search, titles, availability, requests, lists and playback. They run against an in-memory SQLite database with strict fakes for Sonarr, Radarr, Prowlarr, Shoko and TMDB, so no test can reach a live service. CI runs them, lints, tests and builds the client, and builds both Docker images on every pull request and every push to `main`. The migration tests need a throwaway Postgres (`MIGRATION_TEST_DATABASE_URL`), which CI has, and are skipped without one.

## Running it

Grotto runs as part of the media stack below. Follow **Getting Started** below, then open `http://<server-ip>:8080` (or your `GROTTO_PORT`).

If somebody forgets their password, set a new one with:

```bash
docker exec -it grotto-api python manage.py set-password
```

Anyone who can reach the site can make an account. To stop that, set `GROTTO_SIGNUP_OPEN=false` in `.env` and run `docker compose up -d`. The first account can always be made, and it becomes the admin. To add someone later, set it back to `true`, run the command again, let them sign up, then close it.

---

## Stack Overview

| Service | Purpose | Default Port |
|---|---|---|
| [Sonarr](https://sonarr.tv) | TV show and anime library manager | `:8989` |
| [Radarr](https://radarr.video) | Movie library manager | `:7878` |
| [Prowlarr](https://github.com/Prowlarr/Prowlarr) | Indexer manager — syncs sources to Sonarr and Radarr | `:9696` |
| [qBittorrent](https://www.qbittorrent.org) | Torrent download client | `:8081` |
| [Bazarr](https://www.bazarr.media) | Automatic subtitle downloader | `:6767` |
| [Shoko Server](https://shokoanime.com) | Anime library manager — AniDB identification and metadata | `:8111` |
| **Grotto** (this repo) | Browse, request, and watch — the app described above | `:8080` |
| Grotto DB | PostgreSQL 17 for Grotto; internal only | — |

All ports are configurable in `.env`.

---

## Privacy

No service in this stack sends personal data, usage habits, or identifiable information to any external party.

| Service | Telemetry | External Calls | Notes |
|---|---|---|---|
| Sonarr / Radarr | None | TVDB / TMDB title lookups | IP + title name only |
| Prowlarr | None | Indexer sites for search results, including searches made in Grotto | IP + search terms only |
| qBittorrent | None | Torrent peers and trackers | Standard torrent traffic |
| Bazarr | None | OpenSubtitles / Animetosho | IP + title name only |
| Shoko Server | None | AniDB for anime identification | IP + anime title only |
| Grotto (server) | None | TMDB for title pages, if a key is set | IP + title IDs only |
| Grotto (your browser) | None | Poster and backdrop hosts (mostly TMDB and TheTVDB), Google Fonts, and YouTube when you play a trailer | IP + the image, font or video requested |

---

## Prerequisites

- A machine running **Ubuntu Server 24.04 LTS** (bare metal, no desktop environment)
- Static IP assigned to the server — via DHCP reservation on your router or set directly on the machine
- Sufficient storage for your media library
- `curl` and `jq` installed: `sudo apt install -y curl jq`

---

## Getting Started

### 1. Install Docker

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
```

Log out and back in for the group change to take effect.

### 2. Configure your environment

```bash
cp .env.example .env
```

Open `.env` and fill in:

| Variable | What to set | How to find it |
|---|---|---|
| `PUID` / `PGID` | Your user and group ID | Run `id` in terminal |
| `TZ` | Your timezone | [Timezone list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) |
| `MEDIA_ROOT` | Where your media storage is mounted | e.g. `/mnt/storage` or `/srv/media` |
| `SERVER_IP` | This machine's local IP address | Run `hostname -I` |
| `SONARR_API_KEY`, `RADARR_API_KEY`, `PROWLARR_API_KEY` | Keys Grotto uses to reach each app | Available after the first deploy, in each app under **Settings > General > API Key** |
| `SHOKO_API_KEY` | Optional. Lets Grotto recognize fansub releases and show AniDB details | Create one in Shoko's web UI after its setup wizard |
| `TMDB_API_KEY` | Optional. Cast, trailers, recommendations, and episodes of shows you don't have | [themoviedb.org/settings/api](https://www.themoviedb.org/settings/api) |
| `BAZARR_PASS` | Password for Bazarr's web UI, with the username in `BAZARR_USER` | Choose your own. The deploy stops while it's empty or the example |
| `GROTTO_DB_PASSWORD`, `GROTTO_SECRET_KEY`, `GROTTO_STREAM_SIGNING_KEY` | Grotto's database password and secrets | Generate each with `openssl rand -hex 32` |

All other values (ports, config paths) have sensible defaults and can be left as-is unless you have conflicts. After adding a key later, run `docker compose up -d` so Grotto picks it up.

### 3. Deploy

```bash
chmod +x deploy.sh
sudo ./deploy.sh
```

This runs the full deployment in one shot:

- Creates all required directories with correct ownership
- Starts all containers and waits until every service is ready
- Authenticates with every service and wires them together:
  - Connects qBittorrent to Sonarr and Radarr as the download client
  - Registers Prowlarr with Sonarr and Radarr for indexer syncing
  - Configures root media folders in Sonarr and Radarr
  - Sets a login on Bazarr and connects it to Sonarr and Radarr

### 4. Verify everything is running

```bash
docker compose ps
```

All services should show `running`. To view logs for a specific service:

```bash
docker compose logs -f sonarr
```

---

## Post-Setup Configuration

### Prowlarr — Add indexers

The wiring script connects Prowlarr to Sonarr and Radarr, but you still need to add your indexers. Go to **Indexers > Add Indexer**, search by name, and use the test button before saving. Once saved, Prowlarr pushes them to Sonarr and Radarr automatically — do not add indexers directly in either app.

### Shoko Server — First-run setup

Shoko requires a one-time setup wizard before it can manage your library. Sonarr still handles searching and downloading — Shoko takes over AniDB identification, metadata, and organisation of `/media/anime`.

1. Open Shoko at `http://<server-ip>:8111`
2. Complete the setup wizard — create an admin account and connect to AniDB
3. Go to **Import Folders** and add `/media/anime` as an import folder
4. Trigger an initial scan to let Shoko identify your existing anime library

### Bazarr — Subtitle provider setup

The wiring script connects Bazarr to Sonarr and Radarr, but subtitle providers require your account credentials and must be added manually.

1. Open Bazarr at `http://<server-ip>:6767` and log in with `BAZARR_USER` and `BAZARR_PASS` from `.env`
2. Go to **Settings > Providers** and add at least one provider:
   - **OpenSubtitles.com** — free account required at opensubtitles.com
   - **Animetosho** — no account needed, recommended for anime
3. Go to **Settings > Languages**, create a language profile containing English, and set it as the default for both Series and Movies
4. Go to **Movies** and **Series**, select all existing content, and bulk edit to assign the English profile — this covers content added before the profile was set
5. Go to **System > Tasks** and run **Search for Missing Subtitles** to trigger an immediate download across your library

---

## Pre-Download Checklist

Before downloading anything, verify the full pipeline is correctly wired. Work through this once after `./deploy.sh` completes.

### Prowlarr

- Confirm at least one indexer is listed under **Indexers**
- Click the test icon on each indexer to confirm it is reachable
- Go to **Settings > Apps** and confirm Sonarr and Radarr both show green

### Sonarr

- Go to **Settings > Media Management > Root Folders** and confirm `/media/tvshows` and `/media/anime` are listed
- Go to **Settings > Download Clients** and confirm qBittorrent shows green
- Go to **Settings > Indexers** and confirm your Prowlarr indexers have synced through

### Radarr

- Go to **Settings > Media Management > Root Folders** and confirm `/media/movies` is listed
- Go to **Settings > Download Clients** and confirm qBittorrent shows green
- Go to **Settings > Indexers** and confirm your Prowlarr indexers have synced through

### qBittorrent

- Confirm you can log in with your permanent password
- Go to **Tools > Options > Downloads** and confirm the default save path is `/downloads`
- Go to **Tools > Options > Connection** — a red port status means port `6881` is not forwarded on your router, which will significantly reduce download speeds. Forward `6881` TCP and UDP to your server's LAN IP in your router's admin panel.

### Bazarr

- Go to **Settings > Sonarr** and **Settings > Radarr** and click **Test** on both — should return a version number
- Confirm at least one subtitle provider is listed under **Settings > Providers**
- Confirm a language profile is assigned under **Settings > Languages** with defaults set for both Series and Movies
- Confirm your library is populated under **Movies** and **Series**

### Shoko Server

- Open the web UI and confirm the setup wizard is complete
- Confirm `/media/anime` is listed under **Import Folders**
- Confirm AniDB connection is active under **Settings > AniDB**
- Trigger a manual scan and confirm anime titles are being identified

### End-to-End Test

Run through this once to confirm the full pipeline:

1. Add a movie in Radarr and trigger a search
2. Confirm a download starts in qBittorrent within a few minutes
3. Confirm the file is imported in Radarr once downloaded
4. Confirm subtitles were downloaded in Bazarr

If every step passes the full pipeline is working correctly.

---

## Directory Structure

Paths below reflect the defaults in `.env.example`. They can be changed to any location by editing `.env`.

```
/srv/
├── media/
│   ├── movies/          # Radarr output
│   ├── tvshows/         # Sonarr output
│   ├── anime/           # Sonarr output
│   ├── music/
│   └── photos/
├── downloads/           # qBittorrent download folder
├── sonarr/config/
├── radarr/config/
├── prowlarr/config/
├── qbittorrent/config/
├── bazarr/config/
├── shoko/config/
└── grotto/postgres/     # Grotto database
```

---

## Hardware Notes

This stack runs well on modest hardware. Reference build:

- **CPU:** AMD Ryzen 5 5500 (6-core, 12-thread, 4.2GHz boost)
- **RAM:** 16GB DDR4-3200
- **OS Drive:** Any SSD (NVMe recommended)
- **Media Storage:** Any HDD or SSD with sufficient capacity

---

## Useful Commands

```bash
# Start all services
docker compose up -d

# Stop all services
docker compose down

# Restart a single service
docker compose restart sonarr

# View live logs for a service
docker compose logs -f sonarr

# Pull latest images and restart
docker compose pull && docker compose up -d

# Check resource usage across containers
docker stats
```

### Upgrading Grotto

The API container updates its database when it starts, and an update can remove tables for good. Back it up first:

```bash
docker compose exec grotto-db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > grotto-backup.sql
```

Then get the new version and rebuild. Without `--build` the old one keeps running:

```bash
git pull && docker compose up -d --build
```

### Converting video on an NVIDIA card

Grotto converts video on the processor unless its container can use a graphics card. Install the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html), then uncomment the NVIDIA lines under `grotto-api` in `docker-compose.yaml`.

---

## License

This project is licensed under the [GNU General Public License v3.0](LICENSE.md).

You are free to use, modify, and distribute this project, but any derivative work must also be distributed under the same license terms.
