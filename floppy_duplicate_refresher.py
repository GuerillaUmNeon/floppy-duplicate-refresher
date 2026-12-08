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

import argparse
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




# Release type aliases used to identify Albums and EPs. Missing/Unknown types
# are deliberately not treated as Albums or EPs.
RELEASE_TYPE_KEYS = (
    "type", "album_type", "release_type", "primary_type", "format",
)


def release_type(album: dict) -> str:
    value = first_value(album, *RELEASE_TYPE_KEYS)
    if isinstance(value, dict):
        value = first_value(value, "name", "title", "type")
    return normalize(value)


def find_artists_without_albums_or_eps(
    artists: list[dict],
    albums: list[dict],
) -> list[dict]:
    """Return artists without any associated release explicitly typed Album or EP.

    Album-to-artist IDs are preferred. Normalized artist names are used only
    when an album record has no artist ID. Releases with missing or Unknown
    types do not qualify as Albums or EPs.
    """
    artists_with_album_or_ep_ids: set[str] = set()
    artists_with_album_or_ep_names: set[str] = set()

    for album in albums:
        kind = release_type(album)
        if kind not in {"album", "ep"}:
            continue

        name, ident = album_artist_details(album)
        if ident is not None:
            artists_with_album_or_ep_ids.add(str(ident))
        elif normalize(name):
            artists_with_album_or_ep_names.add(normalize(name))

    candidates: list[dict] = []
    for artist in artists:
        ident = artist_id(artist)
        name_key = normalize(artist_name(artist))
        has_album_or_ep = (
            (ident is not None and str(ident) in artists_with_album_or_ep_ids)
            or (name_key and name_key in artists_with_album_or_ep_names)
        )
        if not has_album_or_ep:
            candidates.append(artist)

    return candidates


def print_artists_without_albums_or_eps(artists: list[dict]) -> None:
    print(f"\nFound {len(artists)} artist(s) with no Albums or EPs.\n")
    for artist in artists:
        name = artist_name(artist) or "(unnamed artist)"
        print(f"ARTIST: {name} | ID: {artist_id(artist)}")
    print()


def refresh_artists_without_albums_or_eps(
    client: FloppyClient,
    artists: list[dict],
) -> None:
    """Refresh each artist with no Album/EP releases, respecting the delay."""
    if not artists:
        log.info("No artists without Albums or EPs to refresh.")
        return

    log.info("Auto-refreshing %d artist(s) with no Albums or EPs.", len(artists))
    for index, artist in enumerate(artists, start=1):
        ident = artist_id(artist)
        name = artist_name(artist) or "(unnamed artist)"
        if ident is None:
            log.warning("Skipping artist without an ID: %s", name)
            continue
        try:
            log.info(
                "[%d/%d] Syncing discography for artist with no Albums or EPs: %s (ID %s)",
                index, len(artists), name, ident
            )
            client.sync_artist_discography(ident)
            log.info("Success: %s (ID %s)", name, ident)
        except FloppyAPIError as exc:
            log.error("Failed: %s (ID %s): %s", name, ident, exc)

        wait_between_requests(index, len(artists))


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


def wait_between_requests(
    completed: int,
    total: int,
    delay_seconds: int | None = None,
) -> None:
    # Use the configured delay by default; callers can override it for a
    # specific refresh mode.
    delay = REFRESH_DELAY if delay_seconds is None else delay_seconds
    if completed < total and delay > 0:
        log.info("Waiting %s second(s) before the next refresh...", delay)
        time.sleep(delay)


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
                     index, len(queue), name or "(unnamed artist)", ident)
            client.sync_artist_discography(ident)
            log.info("Success: parent artist %s (ID %s)", name, ident)
        except FloppyAPIError as exc:
            log.error("Failed: parent artist %s (ID %s): %s", name, ident, exc)
        # Fixed 1-second pause for the ALL albums refresh option.
        wait_between_requests(index, len(queue), delay_seconds=1)


def confirm_execution(force: bool = False) -> bool:
    # --force explicitly authorizes live refreshes and skips the prompt.
    if force:
        log.warning("--force supplied: running live refreshes without confirmation.")
        return True

    if DRY_RUN_DEFAULT:
        print("\n.env has DRY_RUN_DEFAULT=true. This run will be a dry-run.")
        print("Set DRY_RUN_DEFAULT=false in .env to enable refreshes.")
        return False

    answer = input(
        "\nThis will send refresh requests to Floppy. Continue? [y/N]: "
    ).strip().lower()
    return answer in {"y", "yes"}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Find duplicates and refresh Floppy artist discographies."
    )
    parser.add_argument(
        "choice",
        nargs="?",
        choices=("1", "2", "3", "4", "5", "6"),
        help=(
            "operation: 1=duplicate artists, 2=duplicate albums, "
            "3=all artists, 4=all albums, 5=artists without Albums/EPs, "
            "6=exit"
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="perform live refreshes, overriding DRY_RUN_DEFAULT and skipping confirmation",
    )
    args = parser.parse_args()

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
    print("5. Find artists with no Albums or EPs and auto-refresh")
    print("6. Exit")

    choice = args.choice or input("\nChoose an option [1-6]: ").strip()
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
            if confirm_execution(args.force):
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
            if confirm_execution(args.force):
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
            if confirm_execution(args.force):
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
            if confirm_execution(args.force):
                refresh_album_parent_artists(
                    client, [[album] for album in albums]
                )
            else:
                log.info("Dry-run complete. No refresh requests sent.")

        elif choice == "5":
            log.info("Loading artists and albums to find artists without Albums or EPs...")
            artists = client.artists()
            albums = client.albums()
            print(
                f"\nChecking {len(artists)} artist(s) against "
                f"{len(albums)} release record(s)..."
            )
            without_albums_or_eps = find_artists_without_albums_or_eps(
                artists, albums
            )
            print_artists_without_albums_or_eps(without_albums_or_eps)

            if not without_albums_or_eps:
                return

            if DRY_RUN_DEFAULT and not args.force:
                log.info(
                    "DRY RUN: %d artist(s) with no Albums or EPs found; "
                    "no refreshes sent. Set DRY_RUN_DEFAULT=false in .env "
                    "to enable automatic refresh.",
                    len(without_albums_or_eps),
                )
            else:
                # Live mode (DRY_RUN_DEFAULT=false or --force): no extra prompt.
                print(
                    f"\nLive mode: automatically refreshing "
                    f"{len(without_albums_or_eps)} artist(s) with no Albums or EPs."
                )
                refresh_artists_without_albums_or_eps(
                    client, without_albums_or_eps
                )

    except FloppyAPIError as exc:
        log.error("%s", exc)
        sys.exit(1)
    except KeyboardInterrupt:
        log.warning("Interrupted by user.")


if __name__ == "__main__":
    main()
