# music_daemon/modules/rekordbox.py
"""Rekordbox XML export: parse the collection and fill the songs table."""
import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from peewee import chunked

from music_daemon import db
from music_daemon.utils.tags import song_key, strip_original_mix

logger = logging.getLogger(__name__)

RATING_STEP = 51  # Rekordbox stores 0-5 stars as 0, 51, 102, 153, 204, 255


@dataclass
class RbTrack:
    track_id: str
    artist: str
    title: str
    play_count: int
    rating: int  # stars, 0-5


@dataclass
class RbSong:
    artist: str
    title: str
    artist_key: str
    title_key: str
    rb_track_id: str
    play_count: int
    rating: int


def _int(value: str | None, attr: str, track_id: str) -> int:
    try:
        return int(value or 0)
    except ValueError:
        raise ValueError(f"Track {track_id}: invalid {attr} {value!r}") from None


def parse_xml(xml_path: str | Path) -> list[RbTrack]:
    """Collection tracks of a Rekordbox XML export (playlist entries are skipped)."""
    tracks: list[RbTrack] = []
    try:
        for _event, elem in ET.iterparse(xml_path, events=("end",)):
            if elem.tag == "COLLECTION":
                break  # playlists come after, nothing more to read
            if elem.tag != "TRACK":
                continue
            track_id = elem.get("TrackID", "")
            tracks.append(RbTrack(
                track_id=track_id,
                artist=(elem.get("Artist") or "").strip(),
                title=(elem.get("Name") or "").strip(),
                play_count=_int(elem.get("PlayCount"), "PlayCount", track_id),
                rating=round(_int(elem.get("Rating"), "Rating", track_id) / RATING_STEP),
            ))
            elem.clear()
    except (ET.ParseError, OSError) as exc:
        raise ValueError(f"Cannot read Rekordbox XML {xml_path}: {exc}") from exc
    if not tracks:
        raise ValueError(f"No track found in Rekordbox XML: {xml_path}")
    return tracks


def dedupe(tracks: list[RbTrack]) -> list[RbSong]:
    """One song per (artist_key, title_key): play counts add up, best rating wins.

    The kept track id and display names are those of the most played copy.
    """
    songs: dict[tuple[str, str], RbSong] = {}
    best_plays: dict[tuple[str, str], int] = {}
    for t in tracks:
        key = song_key(t.artist, t.title)
        if not key[1]:
            logger.warning("Skipping track %s: empty title (%r)", t.track_id, t.title)
            continue
        song = songs.get(key)
        if song is None:
            songs[key] = RbSong(t.artist, strip_original_mix(t.title), *key,
                                t.track_id, t.play_count, t.rating)
            best_plays[key] = t.play_count
            continue
        song.play_count += t.play_count
        song.rating = max(song.rating, t.rating)
        if t.play_count > best_plays[key]:
            best_plays[key] = t.play_count
            song.artist, song.title = t.artist, strip_original_mix(t.title)
            song.rb_track_id = t.track_id
    return list(songs.values())


def import_songs(songs: list[RbSong]) -> int:
    """Upsert songs (the XML is the reference for play_count and rating). Needs init_db."""
    rows = [vars(s) for s in songs]
    with db.database.atomic():
        for batch in chunked(rows, 100):  # 7 columns: stays under SQLite's 999 variables
            (db.Song.insert_many(batch)
             .on_conflict(
                 conflict_target=[db.Song.artist_key, db.Song.title_key],
                 preserve=[db.Song.artist, db.Song.title, db.Song.rb_track_id,
                           db.Song.play_count, db.Song.rating])
             .execute())
    return len(rows)


def import_xml(xml_path: str | Path) -> dict[str, int]:
    """Parse, dedupe and store a Rekordbox export. Returns counters for the caller to show."""
    tracks = parse_xml(xml_path)
    songs = dedupe(tracks)
    import_songs(songs)
    stats = {
        "tracks": len(tracks),
        "songs": len(songs),
        "played": sum(1 for s in songs if s.play_count > 0),
        "rated": sum(1 for s in songs if s.rating > 0),
    }
    logger.info("Rekordbox import from %s: %s", xml_path, stats)
    return stats
