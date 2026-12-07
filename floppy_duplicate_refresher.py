#!/usr/bin/env python3
"""
Floppy Duplicate Refresher.

Artist mode:
  - Finds duplicate artist names (case-insensitive; whitespace-normalized).
  - Refreshes each duplicate artist record using Floppy's sync-discography endpoint.

Album mode:
  - Finds duplicate album titles for the same artist.
  - Floppy's documented API does not expose a dedicated album refresh endpoint.
    Instead, refreshes the associated artist's discography once per unique artist.

No records are deleted or merged.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
from collections import defaultdict
from typing import Any

import requests
from dotenv import load_dotenv
from requests import Response
from requests.exceptions import RequestException

load_dotenv()

FLOPPY_URL = os.getenv("FLOPPY_URL", "").strip().rstrip("/")
FLOPPY_TOKEN = os.getenv("FLOPPY_TOKEN", "").strip()
REFRESH_DELAY = int(os.getenv("REFRESH_DELAY_SECONDS", "300"))
PAGE_SIZE = int(os.getenv("PAGE_SIZE", "200"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "45"))
VERIFY_SSL = os.getenv("VERIFY_SSL", "true").strip().lower() not in {
    "0", "false", "no", "off"
}
SYNC_METHOD = os.getenv("SYNC_METHOD", "POST").strip().upper()
DRY_RUN_DEFAULT = os.getenv("DRY_RUN_DEFAULT", "true").strip().lower() in {
    "1", "true", "yes", "on"
}
# Comma-separated metadata groups to check in artist detail responses.
# Each group supports aliases so Floppy/API version differences are tolerated.
ARTIST_REQUIRED_METADATA = [
    value.strip().lower()
    for value in os.getenv(
        "ARTIST_REQUIRED_METADATA",
        "musicbrainz_id,biography,image,genres,country"
    ).split(",")
    if value.strip()
]

API_ROOT = f"{FLOPPY_URL}/api/v1" if FLOPPY_URL else ""

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler("floppy_duplicates.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("floppy-duplicates")


class FloppyAPIError(RuntimeError):
    pass


def normalize(value: Any) -> str:
    """Case-insensitive, whitespace-normalized comparison."""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip().casefold()


def first_value(obj: dict, *keys: str) -> Any:
    for key in keys:
        value = obj.get(key)
        if value not in (None, ""):
            return value
    return None


def extract_list(payload: Any) -> list[dict]:
    """Accept common plain-list and paginated API response shapes."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]

    if not isinstance(payload, dict):
        raise FloppyAPIError(
            f"Unexpected API response type: {type(payload).__name__}"
        )

    for key in ("results", "artists", "albums", "items", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]

    # Some APIs wrap the actual response one level deeper.
    for value in payload.values():
        if isinstance(value, dict):
            for key in ("results", "artists", "albums", "items"):
                nested = value.get(key)
                if isinstance(nested, list):
                    return [x for x in nested if isinstance(x, dict)]

    raise FloppyAPIError(
        "Could not find a list in the API response. "
        "Check the response shape in Floppy's /api/docs/."
    )


class FloppyClient:
    def __init__(self) -> None:
        if not FLOPPY_URL or not FLOPPY_TOKEN:
            raise FloppyAPIError(
                "FLOPPY_URL and FLOPPY_TOKEN must be set in your .env file."
            )

        self.session = requests.Session()
        self.session.headers.update({
            "X-API-Key": FLOPPY_TOKEN,
            "Accept": "application/json",
        })

    def request(self, method: str, path: str, **kwargs) -> Response:
        url = f"{API_ROOT}/{path.lstrip('/')}"
        try:
            response = self.session.request(
                method,
                url,
                timeout=REQUEST_TIMEOUT,
                verify=VERIFY_SSL,
                **kwargs,
            )
        except RequestException as exc:
            raise FloppyAPIError(f"Request failed: {exc}") from exc

        if not response.ok:
            body = response.text[:1000]
            raise FloppyAPIError(
                f"{method} {url} returned HTTP {response.status_code}: {body}"
            )
        return response

    def get_all(self, resource: str) -> list[dict]:
        """Read a paginated Floppy resource using limit/offset."""
        all_items: list[dict] = []
        offset = 0

        while True:
            response = self.request(
                "GET",
                f"music/{resource}/",
                params={"limit": PAGE_SIZE, "offset": offset},
            )
            batch = extract_list(response.json())
            all_items.extend(batch)

            if len(batch) < PAGE_SIZE:
                break

            offset += len(batch)

        return all_items

    def artists(self) -> list[dict]:
        return self.get_all("artists")

    def albums(self) -> list[dict]:
        return self.get_all("albums")

    def artist_detail(self, ident: Any) -> dict:
        response = self.request("GET", f"music/artists/{ident}/")
        payload = response.json()
        if not isinstance(payload, dict):
            raise FloppyAPIError(
                f"Unexpected artist detail response for ID {ident}"
            )
        # Support common API wrappers.
        for key in ("artist", "data", "result"):
            nested = payload.get(key)
            if isinstance(nested, dict):
                return nested
        return payload

    def sync_artist_discography(self, artist_id: Any) -> None:
        path = f"music/artists/{artist_id}/sync-discography/"
        self.request(SYNC_METHOD, path)


def artist_name(artist: dict) -> str:
    value = first_value(artist, "name", "artist", "artist_name", "title")
    if isinstance(value, dict):
        return str(first_value(value, "name", "title") or "")
    return str(value or "")


def artist_id(artist: dict) -> Any:
    return first_value(artist, "id", "artist_id", "pk")


def album_title(album: dict) -> str:
    return str(first_value(album, "title", "name", "album_title") or "")


def album_artist_details(album: dict) -> tuple[str, Any]:
    """
    Return (artist display name, artist ID) from common nested/flat shapes.
    The actual fields depend on the Floppy version; inspect /api/docs/ if
    your response uses a different representation.
    """
    nested = first_value(album, "artist", "album_artist")
    if isinstance(nested, dict):
        name = str(first_value(nested, "name", "title") or "")
        ident = first_value(nested, "id", "artist_id", "pk")
        return name, ident

    if isinstance(nested, str):
        name = nested
    else:
        name = str(first_value(album, "artist_name", "album_artist_name") or "")

    ident = first_value(album, "artist_id", "album_artist_id")

    # Some APIs represent credited artists as an array.
    artists = album.get("artists")
    if isinstance(artists, list) and artists:
        first = artists[0]
        if isinstance(first, dict):
            name = name or str(first_value(first, "name", "title") or "")
            ident = ident or first_value(first, "id", "artist_id", "pk")
        elif isinstance(first, str):
            name = name or first

    return name, ident


def find_artist_duplicates(artists: list[dict]) -> list[list[dict]]:
    groups: dict[str, list[dict]] = defaultdict(list)

    for item in artists:
        name = artist_name(item)
        ident = artist_id(item)
        key = normalize(name)
        if key and ident is not None:
            groups[key].append(item)

    return [group for group in groups.values() if len(group) > 1]


def find_album_duplicates(albums: list[dict]) -> list[list[dict]]:
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)

    for item in albums:
        title = album_title(item)
        name, _ = album_artist_details(item)
        key = (normalize(title), normalize(name))
        if key[0] and key[1]:
            groups[key].append(item)

    return [group for group in groups.values() if len(group) > 1]




# Artist metadata fields can have different names across Floppy/API versions.
ARTIST_FIELD_ALIASES = {
    "musicbrainz_id": (
        "musicbrainz_id", "musicbrainzid", "mbid", "musicbrainz",
    ),
    "biography": (
        "biography", "bio", "description", "artist_bio",
    ),
    "image": (
        "image", "image_url", "imageurl", "picture", "picture_url",
        "thumbnail", "thumbnail_url", "artist_image", "cover",
    ),
    "genres": ("genres", "genre", "tags"),
    "country": ("country", "country_name", "area"),
    "type": ("type", "artist_type", "artisttype"),
    "begin_date": (
        "begin_date", "begindate", "formed", "formed_year", "birth_date",
    ),
}


def value_is_missing(value: Any) -> bool:
    """Return True when a metadata value is empty or absent."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def get_field_value(data: dict, aliases: tuple[str, ...]) -> Any:
    """Look up a metadata field case-insensitively, including lifespan dates."""
    normalized = {str(key).lower(): value for key, value in data.items()}

    for alias in aliases:
        if alias in normalized:
            return normalized[alias]

    if "begin_date" in aliases:
        lifespan = normalized.get("life_span") or normalized.get("lifespan")
        if isinstance(lifespan, dict):
            for key in ("begin", "begin_date", "start"):
                if key in lifespan:
                    return lifespan[key]

    return None


def find_incomplete_artists(
    client: FloppyClient,
    artists: list[dict],
) -> list[tuple[dict, list[str]]]:
    """Fetch artist detail records and return artists missing configured fields."""
    incomplete: list[tuple[dict, list[str]]] = []

    for index, artist in enumerate(artists, start=1):
        ident = artist_id(artist)
        name = artist_name(artist) or f"(unnamed artist ID {ident})"

        if ident is None:
            log.warning("Skipping artist without an ID: %s", name)
            continue

        try:
            detail = client.artist_detail(ident)
        except FloppyAPIError as exc:
            log.error(
                "Could not inspect artist %s (ID %s): %s",
                name, ident, exc
            )
            continue

        missing: list[str] = []
        for field in ARTIST_REQUIRED_METADATA:
            aliases = ARTIST_FIELD_ALIASES.get(field, (field,))
            value = get_field_value(detail, aliases)
            if value_is_missing(value):
                missing.append(field)

        if missing:
            combined = dict(artist)
            combined.update(detail)
            incomplete.append((combined, missing))

        if index % 100 == 0:
            log.info(
                "Checked metadata for %d/%d artists", index, len(artists)
            )

    return incomplete


def print_incomplete_artists(
    items: list[tuple[dict, list[str]]],
) -> None:
    print(f"\nFound {len(items)} artist(s) with incomplete metadata.\n")
    for artist, missing in items:
        print(
            f"ARTIST: {artist_name(artist) or '(unnamed)'} "
            f"| ID: {artist_id(artist)}"
        )
        print(f"  Missing: {', '.join(missing)}")
    print()


def refresh_incomplete_artists(
    client: FloppyClient,
    items: list[tuple[dict, list[str]]],
) -> None:
    """Refresh each incomplete artist once, respecting the configured delay."""
    queue = [artist for artist, _missing in items]
    if not queue:
        log.info("No incomplete artists to refresh.")
        return

    log.info("Auto-refreshing %d incomplete artist(s).", len(queue))
    for index, artist in enumerate(queue, start=1):
        ident = artist_id(artist)
        name = artist_name(artist) or "(unnamed)"
        try:
            log.info(
                "[%d/%d] Syncing discography for incomplete artist %s (ID %s)",
                index, len(queue), name, ident
            )
            client.sync_artist_discography(ident)
            log.info("Success: %s (ID %s)", name, ident)
        except FloppyAPIError as exc:
            log.error("Failed: %s (ID %s): %s", name, ident, exc)

        wait_between_requests(index, len(queue))


def print_artist_groups(groups: list[list[dict]]) -> None:
    print(f"\nFound {len(groups)} duplicate artist group(s).\n")
    for group in groups:
        print(f"ARTIST: {artist_name(group[0])}")
        for item in group:
            print(f"  - ID: {artist_id(item)} | Name: {artist_name(item)}")
        print()


def print_album_groups(groups: list[list[dict]]) -> None:
    print(f"\nFound {len(groups)} duplicate album group(s).\n")
    for group in groups:
        artist, _ = album_artist_details(group[0])
        print(f"ALBUM: {album_title(group[0])} | ARTIST: {artist}")
        for item in group:
            ident = first_value(item, "id", "album_id", "pk")
            print(f"  - ID: {ident} | Title: {album_title(item)}")
        print()


def wait_between_requests(completed: int, total: int) -> None:
    if completed < total and REFRESH_DELAY > 0:
        log.info("Waiting %s seconds before the next refresh...", REFRESH_DELAY)
        time.sleep(REFRESH_DELAY)


def refresh_artists(client: FloppyClient, groups: list[list[dict]]) -> None:
    queue = [item for group in groups for item in group]
    if not queue:
        log.info("Nothing to refresh.")
        return

    log.info("Refresh queue contains %d artist entries.", len(queue))
    for index, item in enumerate(queue, start=1):
        ident = artist_id(item)
        name = artist_name(item)
        try:
            log.info("[%d/%d] Syncing artist discography: %s (ID %s)",
                     index, len(queue), name, ident)
            client.sync_artist_discography(ident)
            log.info("Success: %s (ID %s)", name, ident)
        except FloppyAPIError as exc:
            log.error("Failed: %s (ID %s): %s", name, ident, exc)
        wait_between_requests(index, len(queue))


def refresh_album_parent_artists(client: FloppyClient,
                                 groups: list[list[dict]]) -> None:
    """
    Albums do not have a documented dedicated refresh endpoint.
    Refresh each distinct parent artist discography once.
    """
    artist_queue: dict[str, tuple[Any, str]] = {}

    for group in groups:
        for album in group:
            name, ident = album_artist_details(album)
            if ident is not None:
                artist_queue[str(ident)] = (ident, name)

    if not artist_queue:
        log.warning(
            "Could not identify parent artist IDs in album API results. "
            "No refresh requests were sent. Check album fields in /api/docs/."
        )
        return

    queue = list(artist_queue.values())
    log.info(
        "%d unique parent artist(s) will be refreshed for the duplicate albums.",
        len(queue),
    )

    for index, (ident, name) in enumerate(queue, start=1):
        try:
            log.info("[%d/%d] Syncing discography for %s (ID %s)",
                     index, len(queue), name or "unknown artist", ident)
            client.sync_artist_discography(ident)
            log.info("Success: parent artist %s (ID %s)", name, ident)
        except FloppyAPIError as exc:
            log.error("Failed: parent artist %s (ID %s): %s", name, ident, exc)
        wait_between_requests(index, len(queue))


def confirm_execution() -> bool:
    if DRY_RUN_DEFAULT:
        print("\n.env has DRY_RUN_DEFAULT=true. This run will be a dry-run.")
        print("Set DRY_RUN_DEFAULT=false in .env to enable refreshes.")
        return False

    answer = input(
        "\nThis will send refresh requests to Floppy. Continue? [y/N]: "
    ).strip().lower()
    return answer in {"y", "yes"}


def main() -> None:
    try:
        client = FloppyClient()
    except FloppyAPIError as exc:
        log.error("%s", exc)
        sys.exit(1)

    print("\n====================================")
    print("       FLOPPY DUPLICATE REFRESHER")
    print("====================================")
    print("1. Find duplicate artists")
    print("2. Find duplicate albums (title + artist)")
    print("3. Refresh ALL artists")
    print("4. Refresh ALL albums (via parent artists)")
    print("5. Find incomplete artists and auto-refresh")
    print("6. Exit")

    choice = input("\nChoose an option [1-6]: ").strip()
    if choice == "6":
        print("Goodbye.")
        return
    if choice not in {"1", "2", "3", "4", "5"}:
        print("Invalid choice.")
        return

    try:
        if choice == "1":
            log.info("Loading artists...")
            groups = find_artist_duplicates(client.artists())
            print_artist_groups(groups)
            if not groups:
                return
            if confirm_execution():
                refresh_artists(client, groups)
            else:
                log.info("Dry-run complete. No refresh requests sent.")

        elif choice == "2":
            log.info("Loading albums...")
            groups = find_album_duplicates(client.albums())
            print_album_groups(groups)
            if not groups:
                return
            print(
                "NOTE: Album refresh is performed through the parent artist's "
                "discography-sync endpoint."
            )
            if confirm_execution():
                refresh_album_parent_artists(client, groups)
            else:
                log.info("Dry-run complete. No refresh requests sent.")

        elif choice == "3":
            log.info("Loading all artists...")
            artists = client.artists()
            print(f"\nFound {len(artists)} artist record(s).")
            for item in artists:
                print(f"  - ID: {artist_id(item)} | Name: {artist_name(item)}")
            if not artists:
                return
            if confirm_execution():
                refresh_artists(client, [[item] for item in artists])
            else:
                log.info("Dry-run complete. No refresh requests sent.")

        elif choice == "4":
            log.info("Loading all albums...")
            albums = client.albums()
            print(f"\nFound {len(albums)} album record(s).")
            print(
                "NOTE: Floppy's documented API does not expose a dedicated "
                "album refresh endpoint. This option refreshes each unique "
                "parent artist's discography once."
            )
            if not albums:
                return
            if confirm_execution():
                refresh_album_parent_artists(
                    client, [[album] for album in albums]
                )
            else:
                log.info("Dry-run complete. No refresh requests sent.")

        elif choice == "5":
            log.info("Loading artists for metadata check...")
            artists = client.artists()
            print(f"\nChecking metadata for {len(artists)} artist(s)...")
            print(
                "Fields checked: " + ", ".join(ARTIST_REQUIRED_METADATA)
            )
            incomplete = find_incomplete_artists(client, artists)
            print_incomplete_artists(incomplete)

            if not incomplete:
                return

            if DRY_RUN_DEFAULT:
                log.info(
                    "DRY RUN: %d incomplete artist(s) found; no refreshes sent. "
                    "Set DRY_RUN_DEFAULT=false in .env to enable automatic refresh.",
                    len(incomplete),
                )
            else:
                # By request, no extra confirmation in live mode.
                print(
                    f"\nLive mode: automatically refreshing {len(incomplete)} "
                    "incomplete artist(s)."
                )
                refresh_incomplete_artists(client, incomplete)

    except FloppyAPIError as exc:
        log.error("%s", exc)
        sys.exit(1)
    except KeyboardInterrupt:
        log.warning("Interrupted by user.")


if __name__ == "__main__":
    main()
