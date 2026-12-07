# Floppy Duplicate Refresher

Standalone Python utility for a Docker-hosted Floppy instance. It runs on your host
(or any machine that can reach Floppy's HTTP API); it does not need to be installed
inside the Floppy container.

## Features

- Interactive menu: duplicate artists, duplicate albums, all artists, or all albums.
- Artist duplicate matching: case-insensitive, whitespace-normalized artist name.
- Album duplicate matching: normalized album title + normalized artist name.
- Dry-run by default.
- Logs to `floppy_duplicates.log`.
- Waits 300 seconds between refresh requests by default.
- Never deletes or merges records.

## Important album refresh note

Floppy's documented API lists `GET /api/v1/music/albums` but does not document a
dedicated album refresh endpoint. Album mode therefore refreshes the parent artist's
discography using `/api/v1/music/artists/{id}/sync-discography/`, once per unique
parent artist among the duplicate album groups. This is not a direct album-only
refresh.

The documented API overview lists the artist sync-discography route but says the
running instance's `/api/docs/` is the source of truth for exact methods and fields.
Before enabling refreshes, verify the `sync-discography` method and the artist/album
response fields in your own Floppy instance's `/api/docs/`.

## Install

Python 3.10+ recommended.

```bash
python -m venv .venv
```

Activate it:

Linux/macOS:
```bash
source .venv/bin/activate
```

Windows PowerShell:
```powershell
.\.venv\Scripts\Activate.ps1
```

Install dependencies:
```bash
pip install -r requirements.txt
```

Create your config:
```bash
cp .env.example .env
```

On Windows PowerShell:
```powershell
Copy-Item .env.example .env
```

Edit `.env` and set `FLOPPY_URL` and `FLOPPY_TOKEN`.

- `FLOPPY_URL`: base URL only, e.g. `http://192.168.1.100:8000`
- `FLOPPY_TOKEN`: Floppy API token from Settings -> Access & Tokens -> API Token

Do not append `/api/v1` to `FLOPPY_URL`.

## Run

```bash
python floppy_duplicates.py
```

The menu offers:
1. Find duplicate artists.
2. Find duplicate albums (title + artist).
3. Refresh all artists.
4. Refresh all albums (implemented by refreshing each unique parent artist's
   discography once, because no dedicated album refresh endpoint is documented).
5. Exit.

The first run is a dry-run because `DRY_RUN_DEFAULT=true`.

To enable refresh prompts, set this in `.env`:
```env
DRY_RUN_DEFAULT=false
```

Then run the script again. It will show the duplicate groups and ask for confirmation
before making refresh requests.

## Delay behavior

`REFRESH_DELAY_SECONDS=300` means the script waits five minutes between completed
refresh requests. It does not wait before the first request or after the final request.

## Troubleshooting

- `401`: check the API token.
- `404`: check the base URL and the API route for your installed Floppy version.
- `405`: check the HTTP method shown for `sync-discography` at `/api/docs/`, then
  change `SYNC_METHOD` in `.env` to the documented method.
- No album parent artist IDs found: inspect the album response schema at `/api/docs/`.
  The album endpoint may expose a different field shape in your installed version.
- If Floppy is behind a reverse proxy, use the externally reachable base URL.

The script only reads library data and sends the documented discography-sync request.
It does not delete, merge, or modify duplicate records directly.
