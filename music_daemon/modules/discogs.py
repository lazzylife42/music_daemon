# music_daemon/modules/discogs.py
"""Find vinyl pressings of chosen songs on Discogs, keep the wantlist and collection in step.

Flow: match (song -> master, then cheapest vinyl pressings for sale) -> review (songs found on
several masters) -> want (add candidates to the wantlist) -> owned (collection sync: a bought
pressing removes its siblings from the wantlist). Only wants this tool added are ever removed:
they carry WANT_NOTE_PREFIX in their notes.
"""
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from music_daemon import db
from music_daemon.modules import rekordbox
from music_daemon.modules.scanner import now_iso
from music_daemon.utils.tags import normalize, strip_featuring, strip_original_mix

logger = logging.getLogger(__name__)

API = "https://api.discogs.com"
USER_AGENT = "music_daemon/0.1 +https://github.com/lazzylife42/music_daemon"
MIN_INTERVAL_S = 1.0  # Discogs allows 60 authenticated requests per minute
MAX_TRIES = 4
MAX_VERSIONS = 100  # shortcut: first page of vinyl versions only, raise if a big master misses
WANT_NOTE_PREFIX = "music_daemon song "


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class DiscogsClient:
    """Personal token client, throttled to stay under the rate limit."""

    def __init__(self, token: str):
        self._headers = {"Authorization": f"Discogs token={token}", "User-Agent": USER_AGENT}
        self._last = 0.0

    def request(self, method: str, path: str, **params) -> dict:
        url = f"{API}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(1, MAX_TRIES + 1):
            time.sleep(max(0.0, self._last + MIN_INTERVAL_S - time.monotonic()))
            self._last = time.monotonic()
            req = urllib.request.Request(url, method=method, headers=self._headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = resp.read()
                    return json.loads(body) if body else {}
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return {}
                if exc.code != 429 and exc.code < 500 or attempt == MAX_TRIES:
                    raise RuntimeError(f"Discogs {method} {path}: HTTP {exc.code} "
                                       f"{exc.read()[:200]!r}") from exc
                wait = 60 if exc.code == 429 else 5 * attempt
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == MAX_TRIES:
                    raise RuntimeError(f"Discogs {method} {path}: {exc}") from exc
                wait = 5 * attempt
            logger.warning("Discogs busy or unreachable, retrying in %d s (%s %s)", wait, method, path)
            time.sleep(wait)
        raise AssertionError("unreachable")

    def get(self, path: str, **params) -> dict:
        return self.request("GET", path, **params)

    def pages(self, path: str, key: str, **params) -> list[dict]:
        items, page = [], 1
        while True:
            data = self.get(path, page=page, per_page=100, **params)
            items += data.get(key, [])
            if page >= data.get("pagination", {}).get("pages", 1):
                return items
            page += 1


def client_from_config(config: dict) -> DiscogsClient:
    name = config["discogs"]["token_env"]
    token = os.environ.get(name)
    if not token:
        raise ValueError(f"Discogs token missing: set the {name} environment variable")
    return DiscogsClient(token)


# --------------------------------------------------------------------------- #
# Pure logic
# --------------------------------------------------------------------------- #
@dataclass
class Price:
    release_id: int
    num_for_sale: int
    lowest_price: float | None


def search_terms(artist: str, title: str) -> tuple[str, str]:
    """(first artist, bare title) as Discogs indexes them."""
    if not artist.strip() and " - " in title:
        artist, title = title.split(" - ", 1)
    first = re.split(r"\s*(?:,|&|/|\bx\b|\bfeat\b\.?|\bft\b\.?|\bvs\b\.?)\s*", artist.strip(),
                     maxsplit=1, flags=re.IGNORECASE)[0]
    return first.strip(), strip_featuring(strip_original_mix(title)).strip()


def groups(results: list[dict]) -> list[dict]:
    """Search results as distinct groups: a master, or a release that has none."""
    out: dict[tuple[str, int], dict] = {}
    for r in results:
        master = r.get("master_id") if r.get("type") == "release" else r["id"]
        key = ("master", master) if master else ("release", r["id"])
        out.setdefault(key, {**r, "kind": key[0], "id": key[1]})
    return list(out.values())


def pick_group(found: list[dict], track: str) -> tuple[str, dict | None]:
    """(status, group). One group: matched. Several: the one named after the track (its
    single or 12") if exactly one is, else ambiguous for a review by hand."""
    if not found:
        return "none", None
    if len(found) == 1:
        return "matched", found[0]
    want = normalize(track)
    named = [g for g in found
             if want in {normalize(part) for part in g["title"].split(" - ", 1)[-1].split(" / ")}]
    return ("matched", named[0]) if len(named) == 1 else ("ambiguous", None)


def cheapest(prices: list[Price], n: int) -> list[Price]:
    for_sale = [p for p in prices if p.num_for_sale > 0 and p.lowest_price is not None]
    return sorted(for_sale, key=lambda p: p.lowest_price)[:n]


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #
def target_songs(config: dict) -> list[db.Song]:
    """Songs of the configured Rekordbox playlists (import-rekordbox fills the songs table)."""
    names = config["discogs"]["playlists"]
    if not names:
        raise ValueError("discogs.playlists is empty: name the Rekordbox playlists to look up")
    xml_path = config["rekordbox"]["xml_path"]
    if not xml_path:
        raise ValueError("rekordbox.xml_path is required to read discogs.playlists")
    keys = rekordbox.playlist_song_keys(xml_path, names)
    songs = [s for s in db.Song.select() if (s.artist_key, s.title_key) in keys]
    if len(songs) < len(keys):
        logger.warning("%d playlist song(s) not in the songs table: run import-rekordbox",
                       len(keys) - len(songs))
    return songs


def search(client: DiscogsClient, song: db.Song) -> list[dict]:
    """Groups holding the song: masters first, then vinyl releases (many 12" have no master).
    Each is tried with the full title, then without its brackets (catalog numbers, credits)."""
    artist, track = search_terms(song.artist, song.title)
    bare = re.sub(r"\s*[(\[].*$", "", track).strip()
    for title in dict.fromkeys(t for t in (track, bare) if t):
        for extra in ({"type": "master"}, {"type": "release", "format": "Vinyl"}):
            found = groups(client.get("/database/search", artist=artist, track=title,
                                      per_page=25, **extra).get("results", []))
            if found:
                return found
    return []


def group_prices(client: DiscogsClient, m: db.DiscogsMatch) -> list[Price] | None:
    """Prices of the group's vinyl pressings, None if it was never pressed on vinyl."""
    if m.master_id is None:
        return release_prices(client, [m.release_id])
    versions = client.get(f"/masters/{m.master_id}/versions", format="Vinyl",
                          per_page=MAX_VERSIONS).get("versions", [])
    return release_prices(client, [v["id"] for v in versions]) if versions else None


def parse_discogs_url(text: str) -> dict | None:
    """A group from a pasted Discogs master or release link (any language prefix)."""
    found = re.search(r"discogs\.com/(?:[a-z]{2}/)?(master|release)/(\d+)", text)
    return {"kind": found[1], "id": int(found[2]), "title": text} if found else None


def release_prices(client: DiscogsClient, release_ids: list[int]) -> list[Price]:
    out = []
    for release_id in release_ids:
        stats = client.get(f"/marketplace/stats/{release_id}", curr_abbr="EUR")
        if stats.get("blocked_from_sale"):
            continue
        low = stats.get("lowest_price") or {}
        out.append(Price(release_id, stats.get("num_for_sale") or 0, low.get("value")))
    return out


def store_candidates(match: db.DiscogsMatch, best: list[Price]) -> None:
    with db.database.atomic():
        for p in best:
            (db.DiscogsCandidate.insert(match=match, release_id=p.release_id,
                                        num_for_sale=p.num_for_sale, lowest_price=p.lowest_price)
             .on_conflict(conflict_target=[db.DiscogsCandidate.match, db.DiscogsCandidate.release_id],
                          preserve=[db.DiscogsCandidate.num_for_sale,
                                    db.DiscogsCandidate.lowest_price])
             .execute())
        match.checked_at = now_iso()
        match.save()


def match(config: dict, limit: int | None = None) -> int:
    """Look the playlist songs up, then price the pressings of each matched master.

    Writes the local database only (Discogs is read). Each song is saved as soon as it is
    done, so an interrupted run resumes where it stopped.
    """
    client = client_from_config(config)
    n_best = config["discogs"]["max_candidates"]
    songs = target_songs(config)
    known = {m.song_id for m in db.DiscogsMatch.select(db.DiscogsMatch.song)}
    todo = [s for s in songs if s.id not in known][:limit]
    logger.info("Discogs: %d playlist song(s), %d to search", len(songs), len(todo))
    for n, song in enumerate(todo, start=1):
        status, group = pick_group(search(client, song), search_terms(song.artist, song.title)[1])
        db.DiscogsMatch.create(song=song, status=status, **_group_ids(group))
        logger.info("[%d/%d] %s - %s: %s%s", n, len(todo), song.artist, song.title, status,
                    f" ({group['kind']} {group['id']})" if group else "")
    unpriced = list(db.DiscogsMatch.select().where(
        (db.DiscogsMatch.status == "matched") & db.DiscogsMatch.checked_at.is_null())
        .where(db.DiscogsMatch.song.in_([s.id for s in songs])))
    for n, m in enumerate(unpriced, start=1):
        found = group_prices(client, m)
        if found is None:  # e.g. a CD-only version of a track pressed elsewhere: pick by hand
            m.status = "ambiguous"
            m.save()
            logger.info("[%d/%d] %s: never on vinyl in this group, to review", n, len(unpriced),
                        m.song.title)
            continue
        best = cheapest(found, n_best)
        store_candidates(m, best)
        logger.info("[%d/%d] %s: %s", n, len(unpriced), m.song.title,
                    ", ".join(f"{p.lowest_price:.2f} EUR" for p in best) or "no vinyl for sale")
    return 0


def _group_ids(group: dict | None) -> dict:
    kind = group and group["kind"]
    return {"master_id": group["id"] if kind == "master" else None,
            "release_id": group["id"] if kind == "release" else None}


def choose_group(client: DiscogsClient, m: db.DiscogsMatch, group: dict | None,
                 max_candidates: int) -> list[Price]:
    """Review answer: a group (priced now), or None for no vinyl wanted (skipped)."""
    ids = _group_ids(group)
    m.master_id, m.release_id = ids["master_id"], ids["release_id"]
    m.status = "matched" if group else "skipped"
    m.save()
    if group is None:
        return []
    best = cheapest(group_prices(client, m) or [], max_candidates)
    store_candidates(m, best)
    return best


def _want_note(match: db.DiscogsMatch) -> str:
    return f"{WANT_NOTE_PREFIX}{match.song_id}"


def want(config: dict, dry_run: bool) -> int:
    """Add the candidates of songs not owned yet to the wantlist."""
    client = client_from_config(config)
    user = client.get("/oauth/identity")["username"]
    owned = db.DiscogsCandidate.select(db.DiscogsCandidate.match).where(
        db.DiscogsCandidate.owned_at.is_null(False))
    todo = list(db.DiscogsCandidate.select().join(db.DiscogsMatch).where(
        db.DiscogsCandidate.wantlist_added_at.is_null()
        & db.DiscogsCandidate.owned_at.is_null()
        & db.DiscogsCandidate.match.not_in(owned)))
    for c in todo:
        if dry_run:
            logger.info("would want release %d (%s EUR) for %s", c.release_id,
                        c.lowest_price, c.match.song.title)
            continue
        client.request("PUT", f"/users/{user}/wants/{c.release_id}", notes=_want_note(c.match))
        c.wantlist_added_at = now_iso()
        c.save()
    logger.info("%s %d release(s) to the wantlist of %s", "Would add" if dry_run else "Added",
                len(todo), user)
    return 0


def owned(config: dict, dry_run: bool) -> int:
    """Read the collection: a song bought in any pressing of its master is owned, and the
    wants this tool added for it are removed."""
    client = client_from_config(config)
    user = client.get("/oauth/identity")["username"]
    collection = client.pages(f"/users/{user}/collection/folders/0/releases", "releases")
    by_master = {r["basic_information"].get("master_id"): r["id"] for r in collection}
    by_release = {r["id"] for r in collection}
    removed = bought = 0
    for m in db.DiscogsMatch.select().where(db.DiscogsMatch.status == "matched"):
        cands = list(m.candidates)
        if any(c.owned_at for c in cands):
            continue
        release_id = next((c.release_id for c in cands if c.release_id in by_release),
                          m.release_id if m.release_id in by_release else by_master.get(m.master_id))
        if release_id is None:
            continue
        bought += 1
        siblings = [c for c in cands if c.release_id != release_id and c.wantlist_added_at]
        logger.info("%s owned (release %d): %d want(s) to remove", m.song.title, release_id,
                    len(siblings))
        if dry_run:
            continue
        with db.database.atomic():
            (db.DiscogsCandidate.insert(match=m, release_id=release_id, owned_at=now_iso())
             .on_conflict(conflict_target=[db.DiscogsCandidate.match, db.DiscogsCandidate.release_id],
                          update={db.DiscogsCandidate.owned_at: now_iso()})
             .execute())
        for c in siblings:
            client.request("DELETE", f"/users/{user}/wants/{c.release_id}")
            c.wantlist_added_at = None
            c.save()
            removed += 1
    logger.info("%d song(s) newly owned, %d want(s) %sremoved", bought, removed,
                "would be " if dry_run else "")
    return 0
