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
                reason = ("rate limit reached" if exc.code == 429
                          else f"server error HTTP {exc.code}")
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == MAX_TRIES:
                    raise RuntimeError(f"Discogs {method} {path}: {exc}") from exc
                wait = 5 * attempt
                reason = f"unreachable ({exc})"
            logger.warning("Discogs %s, retrying in %d s (attempt %d/%d, %s %s)",
                           reason, wait, attempt, MAX_TRIES, method, path)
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
    if " - " in title and (not artist.strip() or normalize(title.split(" - ", 1)[0]) == normalize(artist)):
        artist, title = title.split(" - ", 1)  # "Artist - Title" in the title field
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


def track_key(artist: str, title: str) -> tuple[str, str]:
    """(first artist, title without brackets), normalized: how a song is found in a tracklist."""
    artist, track = search_terms(artist, title)
    artist = re.sub(r"\s*\(\d+\)$", "", artist.replace("*", ""))  # Discogs "Name (2)", "Name*"
    return normalize(artist), normalize(re.sub(r"\s*[(\[].*$", "", track) or track)


def tracklist_keys(release: dict) -> set[tuple[str, str]]:
    """track_key of every track of a release, under each of its artists."""
    keys = set()
    for t in release.get("tracklist", []):
        if t.get("type_", "track") != "track":
            continue
        for a in t.get("artists") or release.get("artists", []):
            keys.add(track_key(a["name"], t["title"]))
    return keys


def bundles(hits: dict[int, set[tuple[str, int]]]) -> dict[int, tuple[str, int]]:
    """{match id: group} for groups holding 2 songs or more, biggest first: one album
    rather than several singles. hits: {match id: groups its search found}."""
    holders: dict[tuple[str, int], set[int]] = {}
    for match_id, groups_found in hits.items():
        for g in groups_found:
            holders.setdefault(g, set()).add(match_id)
    out: dict[int, tuple[str, int]] = {}
    for g, ids in sorted(holders.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        free = ids - out.keys()
        if len(free) >= 2:
            out.update(dict.fromkeys(free, g))
    return out


def cheapest(prices: list[Price], n: int) -> list[Price]:
    for_sale = [p for p in prices if p.num_for_sale > 0 and p.lowest_price is not None]
    return sorted(for_sale, key=lambda p: p.lowest_price)[:n]


@dataclass(frozen=True)
class Offer:
    release_id: int
    cost: float  # in the budget currency, shipping included
    songs: frozenset[int]


def basket(offers: list[Offer], plays: dict[int, int], budget: float) -> list[Offer]:
    """Greedy pick: the record bringing the most plays per franc first, among the songs not
    covered yet, so an album counts once. Unplayed songs count 1."""
    chosen, covered, left = [], set(), budget
    offers = sorted(offers, key=lambda o: (o.cost, o.release_id))  # cheapest wins ties
    while True:
        best, best_value = None, 0.0
        for o in offers:
            new = o.songs - covered
            if o.cost <= left and new:
                value = sum(plays[s] + 1 for s in new) / max(o.cost, 0.01)
                if value > best_value:
                    best, best_value = o, value
        if best is None:
            return chosen
        chosen.append(best)
        covered |= best.songs
        left -= best.cost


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


def query_variants(artist: str, title: str) -> list[tuple[str, str]]:
    """(artist, track) to try in turn: the tags as they are, then the fixes YouTube tags need:
    a channel name as artist with "Artist - Title" in the title, or the two fields swapped."""
    variants = [search_terms(artist, title)]
    parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    if len(parts) == 2:
        variants.append(search_terms(*parts))
    variants.append(search_terms(title, artist))
    # Discogs finds nothing for "I'm Lonely" and the master for "Im Lonely"
    clean = [tuple(re.sub(r"['’`]", "", x) for x in v) for v in variants]
    return list(dict.fromkeys(v for v in clean if all(v)))


def search(client: DiscogsClient, song: db.Song) -> list[dict]:
    """Groups holding the song: masters first, then vinyl releases (many 12" have no master).
    Each variant is tried with the full title, then without its brackets (catalog numbers,
    credits)."""
    for artist, track in query_variants(song.artist, song.title):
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


def match(config: dict, limit: int | None = None, retry_none: bool = False) -> int:
    """Look the playlist songs up, then price the pressings of each matched master.

    Writes the local database only (Discogs is read). Each song is saved as soon as it is
    done, so an interrupted run resumes where it stopped.
    """
    client = client_from_config(config)
    n_best = config["discogs"]["max_candidates"]
    songs = target_songs(config)
    if retry_none:  # after a search fix: look the songs found nowhere up again
        gone = db.DiscogsMatch.delete().where(db.DiscogsMatch.status == "none").execute()
        logger.info("Searching again %d song(s) found nowhere", gone)
    have = collection_tracks(client)
    mark_owned_from_collection(have)
    redo_without_hits()
    known = {m.song_id for m in db.DiscogsMatch.select(db.DiscogsMatch.song)}
    todo = [s for s in songs if s.id not in known][:limit]
    logger.info("Discogs: %d playlist song(s), %d to search", len(songs), len(todo))
    for n, song in enumerate(todo, start=1):
        group = have.get(track_key(song.artist, song.title))
        if group:
            db.DiscogsMatch.create(song=song, status="owned", **_group_ids(group))
            logger.info("[%d/%d] %s - %s: already owned (%s)", n, len(todo), song.artist,
                        song.title, group["title"])
            continue
        found = search(client, song)
        status, group = pick_group(found, search_terms(song.artist, song.title)[1])
        with db.database.atomic():
            m = db.DiscogsMatch.create(song=song, status=status, **_group_ids(group))
            for g in found:
                db.DiscogsHit.create(match=m, kind=g["kind"], group_id=g["id"], title=g["title"])
        logger.info("[%d/%d] %s - %s: %s%s", n, len(todo), song.artist, song.title, status,
                    f" ({group['kind']} {group['id']})" if group else "")
    bundle_songs()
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


def collection_tracks(client: DiscogsClient) -> dict[tuple[str, str], dict]:
    """{track_key: group} of every track of the records already in the collection."""
    user = client.get("/oauth/identity")["username"]
    out: dict[tuple[str, str], dict] = {}
    # shortcut: one request per record on each run, cache tracklists if the collection grows big
    for item in client.pages(f"/users/{user}/collection/folders/0/releases", "releases"):
        release = client.get(f"/releases/{item['id']}")
        master = release.get("master_id")
        group = {"kind": "master" if master else "release", "id": master or item["id"],
                 "title": release.get("title", "")}
        out.update(dict.fromkeys(tracklist_keys(release), group))
    logger.info("Collection: %d record(s), %d track(s) owned", len({g["id"] for g in out.values()}),
                len(out))
    return out


def _untouched():
    """Matches nothing was done with on Discogs yet (no want added, nothing owned)."""
    touched = db.DiscogsCandidate.select(db.DiscogsCandidate.match).where(
        db.DiscogsCandidate.wantlist_added_at.is_null(False) | db.DiscogsCandidate.owned_at.is_null(False))
    return db.DiscogsMatch.select().where(
        db.DiscogsMatch.status.in_(("matched", "ambiguous", "none")) & db.DiscogsMatch.id.not_in(touched))


def mark_owned_from_collection(have: dict[tuple[str, str], dict]) -> None:
    """Songs matched before their record entered the collection (or before this check
    existed) are owned: their pressings are dropped."""
    n = 0
    for m in _untouched():
        group = have.get(track_key(m.song.artist, m.song.title))
        if group is None:
            continue
        with db.database.atomic():
            db.DiscogsCandidate.delete().where(db.DiscogsCandidate.match == m).execute()
            ids = _group_ids(group)
            m.status, m.master_id, m.release_id = "owned", ids["master_id"], ids["release_id"]
            m.save()
        n += 1
        logger.info("already owned (%s): %s - %s", group["title"], m.song.artist, m.song.title)
    if n:
        logger.info("%d song(s) found in the collection", n)


def redo_without_hits() -> None:
    """Matches made before search hits were kept (no album grouping): searched again."""
    with_hits = db.DiscogsHit.select(db.DiscogsHit.match)
    old = (db.DiscogsMatch.delete()
           .where(db.DiscogsMatch.id.in_(_untouched().where(
               (db.DiscogsMatch.status != "none") & db.DiscogsMatch.reviewed_at.is_null()
               & db.DiscogsMatch.id.not_in(with_hits))))
           .execute())
    if old:
        logger.info("%d song(s) matched by an older version: searched again", old)


def bundle_songs() -> None:
    """Point songs not priced yet at an album found for 2 of them or more."""
    open_matches = {m.id: m for m in db.DiscogsMatch.select().where(
        db.DiscogsMatch.status.in_(("matched", "ambiguous")) & db.DiscogsMatch.checked_at.is_null()
        & db.DiscogsMatch.reviewed_at.is_null())}
    hits: dict[int, set[tuple[str, int]]] = {}
    titles: dict[tuple[str, int], str] = {}
    for h in db.DiscogsHit.select().where(db.DiscogsHit.match.in_(list(open_matches))):
        hits.setdefault(h.match_id, set()).add((h.kind, h.group_id))
        titles[(h.kind, h.group_id)] = h.title
    chosen = bundles(hits)
    for match_id, (kind, group_id) in chosen.items():
        m = open_matches[match_id]
        ids = _group_ids({"kind": kind, "id": group_id})
        m.master_id, m.release_id, m.status = ids["master_id"], ids["release_id"], "matched"
        m.save()
    for g in set(chosen.values()):
        logger.info("one record for %d songs: %s", list(chosen.values()).count(g), titles[g])


def _group_ids(group: dict | None) -> dict:
    kind = group and group["kind"]
    return {"master_id": group["id"] if kind == "master" else None,
            "release_id": group["id"] if kind == "release" else None}


def choose_group(client: DiscogsClient, m: db.DiscogsMatch, group: dict | None,
                 max_candidates: int, price: bool = True) -> list[Price]:
    """Review answer: a group, or None for no vinyl wanted (skipped). Without price, the
    next match run fetches the prices (one request per pressing: slow for big masters)."""
    ids = _group_ids(group)
    m.master_id, m.release_id = ids["master_id"], ids["release_id"]
    m.status = "matched" if group else "skipped"
    m.reviewed_at, m.checked_at = now_iso(), None
    with db.database.atomic():
        m.save()
        if group:  # a chosen record counts as found: never searched again
            (db.DiscogsHit.insert(match=m, kind=group["kind"], group_id=group["id"],
                                  title=group.get("title", ""))
             .on_conflict_ignore().execute())
    if group is None or not price:
        return []
    best = cheapest(group_prices(client, m) or [], max_candidates)
    store_candidates(m, best)
    return best


def _want_note(cands: list[db.DiscogsCandidate]) -> str:
    return WANT_NOTE_PREFIX + ",".join(str(c.match.song_id) for c in cands)


def _open_candidates():
    """Candidate pressings of the songs not owned yet."""
    owned = db.DiscogsCandidate.select(db.DiscogsCandidate.match).where(
        db.DiscogsCandidate.owned_at.is_null(False))
    return db.DiscogsCandidate.select().join(db.DiscogsMatch).where(
        db.DiscogsCandidate.owned_at.is_null() & db.DiscogsCandidate.match.not_in(owned))


def want(config: dict, dry_run: bool) -> int:
    """Add the candidates of songs not owned yet to the wantlist."""
    client = client_from_config(config)
    user = client.get("/oauth/identity")["username"]
    todo = list(_open_candidates().where(db.DiscogsCandidate.wantlist_added_at.is_null()))
    by_release: dict[int, list[db.DiscogsCandidate]] = {}
    for c in todo:  # an album wanted for several songs is added once
        by_release.setdefault(c.release_id, []).append(c)
    for release_id, cands in by_release.items():
        titles = ", ".join(c.match.song.title for c in cands)
        if dry_run:
            logger.info("would want release %d (%s EUR) for %s", release_id,
                        cands[0].lowest_price, titles)
            continue
        client.request("PUT", f"/users/{user}/wants/{release_id}", notes=_want_note(cands))
        with db.database.atomic():
            for c in cands:
                c.wantlist_added_at = now_iso()
                c.save()
    logger.info("%s %d release(s) to the wantlist of %s", "Would add" if dry_run else "Added",
                len(by_release), user)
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


def eur_rate(client: DiscogsClient, release_id: int, currency: str) -> float:
    """EUR -> currency, as Discogs converts it (stored prices are in EUR)."""
    if currency == "EUR":
        return 1.0
    eur, other = ((client.get(f"/marketplace/stats/{release_id}", curr_abbr=c)
                   .get("lowest_price") or {}).get("value") for c in ("EUR", currency))
    if not eur or not other:
        raise RuntimeError(f"Discogs gave no {currency} price for release {release_id}")
    return other / eur


def budget(config: dict, amount: float, shipping: float, currency: str, refresh: bool) -> int:
    """Best basket for a budget, from the stored prices (lowest listing, any condition)."""
    client = client_from_config(config)
    refreshed: set[int] = set()
    rate = None
    while True:
        cands = list(_open_candidates().where(db.DiscogsCandidate.num_for_sale > 0,
                                              db.DiscogsCandidate.lowest_price.is_null(False)))
        if not cands:
            logger.info("No pressing for sale among the songs not owned: run discogs match")
            return 0
        if rate is None:  # the dearest record rounds least
            rate = eur_rate(client, max(cands, key=lambda c: c.lowest_price).release_id, currency)
        songs: dict[int, set[int]] = {}
        price: dict[int, float] = {}
        plays: dict[int, int] = {}
        for c in cands:
            songs.setdefault(c.release_id, set()).add(c.match.song_id)
            price[c.release_id] = c.lowest_price
            plays[c.match.song_id] = c.match.song.play_count
        offers = [Offer(r, price[r] * rate + shipping, frozenset(ids)) for r, ids in songs.items()]
        chosen = basket(offers, plays, amount)
        stale = [o.release_id for o in chosen if o.release_id not in refreshed]
        if not refresh or not stale:
            break
        logger.info("Repricing %d record(s) of the basket", len(stale))
        for p in release_prices(client, stale):
            (db.DiscogsCandidate.update(num_for_sale=p.num_for_sale, lowest_price=p.lowest_price)
             .where(db.DiscogsCandidate.release_id == p.release_id).execute())
        refreshed |= set(stale)
    titles = {c.match.song_id: c.match.song.title for c in cands}
    for o in chosen:
        logger.info("%7.2f %s  %s  https://www.discogs.com/sell/release/%d", o.cost, currency,
                    ", ".join(titles[s] for s in sorted(o.songs)), o.release_id)
    total = sum(o.cost for o in chosen)
    covered = len(set().union(*(o.songs for o in chosen))) if chosen else 0
    logger.info("%d record(s), %d song(s) for %.2f of %.2f %s (shipping %.2f per record "
                "estimated, prices %s)", len(chosen), covered, total, amount, currency, shipping,
                "just refreshed" if refresh else "from the last discogs match")
    return 0
