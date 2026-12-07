# Floppy Duplicate Refresher

Python utility for a Docker-hosted Floppy instance.

## Menu

1. Find duplicate artists (same normalized artist name).
2. Find duplicate albums (same normalized album title + artist).
3. Refresh all artists.
4. Refresh all albums via each unique parent artist's discography.
5. Find artists with incomplete metadata and auto-refresh in live mode.
6. Exit.

## Install

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\\Scripts\\Activate.ps1
pip install -r requirements.txt
cp .env.example .env       # Windows: Copy-Item .env.example .env
```

Edit `.env` with your Floppy base URL and API token, then run:

```bash
python floppy_duplicate_refresher.py
```

`DRY_RUN_DEFAULT=true` reports results without sending refresh requests.
Set `DRY_RUN_DEFAULT=false` to enable live refreshes. Option 5 automatically
refreshes artists it identifies as incomplete when live mode is enabled.

The default metadata checks are MusicBrainz ID, biography, image, genres and
country. Adjust `ARTIST_REQUIRED_METADATA` in `.env` to change the fields.

Refresh requests are separated by `REFRESH_DELAY_SECONDS` (default 300 seconds).

## Important API notes

- The script does not delete or merge records.
- Artist refresh uses Floppy's artist `sync-discography` endpoint.
- Floppy's documented API does not expose a dedicated album-only refresh
  endpoint, so album refresh options operate through parent artist discography
  sync.
- Verify API methods and response fields in your own Floppy `/api/docs/`.
- Metadata refresh can only populate fields supplied by Floppy's configured
  metadata provider.
