# music_daemon/modules/rekordbox.py
"""Rekordbox XML export: parse the collection and fill the songs table."""
import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from mutagen import File as MutagenFile
from peewee import chunked

from music_daemon import db
from music_daemon.modules.downloader import playlist_files
from music_daemon.modules.scanner import PLAYLISTS_DIR
from music_daemon.utils.tags import ID_IN_NAME, nfc, song_key, strip_original_mix

logger = logging.getLogger(__name__)

RATING_STEP = 51  # Rekordbox stores 0-5 stars as 0, 51, 102, 153, 204, 255
REKORDBOX_XML_NAME = "rekordbox_yt.xml"
REKORDBOX_FOLDER = "YT Sync"
KIND_BY_EXT = {
    ".mp3": "MP3 File", ".m4a": "M4A File", ".flac": "FLAC File", ".wav": "WAV File",
    ".aiff": "AIFF File", ".aif": "AIFF File", ".ogg": "OGG File", ".opus": "OPUS File",
}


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


# --------------------------------------------------------------------------- #
# File paths known to Rekordbox, and the YouTube playlists export
# --------------------------------------------------------------------------- #
def load_rekordbox_ids(xml_path: str | Path) -> dict[str, str]:
    """{absolute NFC file path: TrackID} for every track of a Rekordbox XML export."""
    ids: dict[str, str] = {}
    try:
        for _event, elem in ET.iterparse(xml_path, events=("end",)):
            if elem.tag == "TRACK":
                location = elem.get("Location")
                if location:
                    ids[nfc(unquote(urlparse(location).path))] = elem.get("TrackID", "")
                elem.clear()
    except (ET.ParseError, OSError) as exc:
        raise ValueError(f"Cannot read Rekordbox XML {xml_path}: {exc}") from exc
    if not ids:
        raise ValueError(f"No track location found in Rekordbox XML: {xml_path}")
    return ids


def playlist_song_keys(xml_path: str | Path, names: list[str]) -> set[tuple[str, str]]:
    """(artist_key, title_key) of the tracks in the named playlists (any folder)."""
    try:
        root = ET.parse(xml_path).getroot()
    except (ET.ParseError, OSError) as exc:
        raise ValueError(f"Cannot read Rekordbox XML {xml_path}: {exc}") from exc
    key_of = {t.get("TrackID"): song_key(t.get("Artist") or "", t.get("Name") or "")
              for t in root.iterfind("COLLECTION/TRACK")}
    nodes = {n: [p for p in root.iterfind(".//PLAYLISTS//NODE[@Type='1']") if p.get("Name") == n]
             for n in names}
    for name, found in nodes.items():
        if len(found) != 1:
            raise ValueError(f"Rekordbox playlist {name!r}: {len(found)} found, need exactly one")
    return {key_of[t.get("Key")] for found in nodes.values() for t in found[0].iterfind("TRACK")
            if t.get("Key") in key_of and key_of[t.get("Key")][1]}


def playlist_names(xml_path: str | Path) -> list[dict]:
    """Every playlist of the XML export: {"name", "folder", "tracks"}, in Rekordbox order."""
    try:
        root = ET.parse(xml_path).getroot()
    except (ET.ParseError, OSError) as exc:
        raise ValueError(f"Cannot read Rekordbox XML {xml_path}: {exc}") from exc
    out = []

    def walk(node, folders):
        for child in node.findall("NODE"):
            if child.get("Type") == "1":
                out.append({"name": child.get("Name", ""), "folder": " / ".join(folders),
                            "tracks": len(child.findall("TRACK"))})
            else:
                walk(child, folders + [child.get("Name", "")])

    for top in root.iterfind("PLAYLISTS/NODE"):  # ROOT
        walk(top, [])
    return out


def load_rekordbox_paths(xml_path: str | Path | None) -> frozenset[str]:
    """Files referenced in Rekordbox (never pruned, preferred as best copy). Empty without XML."""
    return frozenset(load_rekordbox_ids(xml_path)) if xml_path else frozenset()


def rekordbox_track(path: Path, track_id: str) -> dict[str, str]:
    """TRACK attributes for the XML: tags and stream info read from the file."""
    title = artist = album = ""
    seconds = bitrate = rate = 0
    try:
        audio = MutagenFile(path, easy=True)
        if audio is not None:
            if audio.tags:
                title = (audio.tags.get("title") or [""])[0]
                artist = (audio.tags.get("artist") or [""])[0]
                album = (audio.tags.get("album") or [""])[0]
            seconds = int(getattr(audio.info, "length", 0) or 0)
            bitrate = int(getattr(audio.info, "bitrate", 0) or 0) // 1000
            rate = int(getattr(audio.info, "sample_rate", 0) or 0)
    except Exception as exc:  # unreadable tags must not stop the export
        logger.debug("Cannot read tags of %s: %s", path, exc)
    return {
        "TrackID": track_id,
        "Name": title or ID_IN_NAME.sub("", path.stem).strip(),
        "Artist": artist,
        "Album": album,
        "Kind": KIND_BY_EXT.get(path.suffix.lower(), "Audio File"),
        "Size": str(path.stat().st_size),
        "TotalTime": str(seconds),
        "BitRate": str(bitrate),
        "SampleRate": str(rate),
        "Location": "file://localhost" + quote(nfc(path), safe="/()!"),
    }


def write_rekordbox_xml(dest: Path, tracks: list[dict[str, str]],
                        playlists: list[tuple[str, list[str]]]) -> None:
    root = ET.Element("DJ_PLAYLISTS", Version="1.0.0")
    ET.SubElement(root, "PRODUCT", Name="rekordbox", Version="7.2.19", Company="AlphaTheta")
    collection = ET.SubElement(root, "COLLECTION", Entries=str(len(tracks)))
    for attrs in tracks:
        ET.SubElement(collection, "TRACK", attrs)
    top = ET.SubElement(ET.SubElement(root, "PLAYLISTS"), "NODE", Type="0", Name="ROOT", Count="1")
    folder = ET.SubElement(top, "NODE", Type="0", Name=REKORDBOX_FOLDER, Count=str(len(playlists)))
    for name, track_ids in playlists:
        node = ET.SubElement(folder, "NODE", Name=name, Type="1", KeyType="0",
                             Entries=str(len(track_ids)))
        for track_id in track_ids:
            ET.SubElement(node, "TRACK", Key=track_id)
    ET.indent(root)
    tmp = dest.with_suffix(".tmp")
    ET.ElementTree(root).write(tmp, encoding="utf-8", xml_declaration=True)
    tmp.replace(dest)


def export_xml(config: dict, dry_run: bool) -> int:
    """Every synced playlist as a Rekordbox XML; tracks known to Rekordbox keep their ID.
    Exit code: 0 ok, 2 nothing synced yet."""
    xml_path = config["rekordbox"]["xml_path"]
    known = load_rekordbox_ids(xml_path) if xml_path else {}
    numeric = [int(v) for v in known.values() if v.isdigit()]
    next_id = max(numeric, default=0) + 1
    ids: dict[str, str] = {}
    tracks: list[dict[str, str]] = []
    playlists: list[tuple[str, list[str]]] = []
    reused = 0
    rows = list(db.Playlist.select().order_by(db.Playlist.name))
    if not rows:
        logger.error("No playlist in the DB yet: run a sync first")
        return 2
    for row in rows:
        keys: list[str] = []
        for path in playlist_files(row.playlist_id):
            if not path.exists():
                continue
            key = nfc(path)
            if key not in ids:
                if known.get(key):
                    ids[key] = known[key]
                    reused += 1
                else:
                    ids[key] = str(next_id)
                    next_id += 1
                tracks.append(rekordbox_track(path, ids[key]))
            keys.append(ids[key])
        playlists.append((row.name, keys))
        logger.info("Playlist '%s': %d track(s)", row.name, len(keys))
    logger.info("%d playlist(s), %d distinct track(s): %d already in your Rekordbox, %d new",
                len(playlists), len(tracks), reused, len(tracks) - reused)
    dest = Path(config["library"]["path"]) / PLAYLISTS_DIR / REKORDBOX_XML_NAME
    if dry_run:
        logger.info("Dry run: %s not written", dest)
        return 0
    dest.parent.mkdir(exist_ok=True)
    write_rekordbox_xml(dest, tracks, playlists)
    logger.info("Wrote %s", dest)
    return 0
