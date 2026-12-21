# music_daemon/modules/downloader.py
"""YouTube playlists -> library: fetch, download missing tracks, link files, write m3u8."""
import logging
import os
import shutil
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yt_dlp
from peewee import fn

from music_daemon import db
from music_daemon.modules.scanner import (
    PLAYLISTS_DIR,
    TRACKS_DIR,
    LibraryIndex,
    build_index,
    make_rank,
    now_iso,
    prune_step,
    report,
    scan_library,
)
from music_daemon.utils.audio import AUDIO_EXTS, AudioFile, read_audio_file
from music_daemon.utils.tags import ID_IN_NAME, first_line, safe_name

logger = logging.getLogger(__name__)

UNAVAILABLE_TITLES = {"[Private video]", "[Deleted video]"}
UNAVAILABLE_MARKERS = (
    "video unavailable",
    "this video is unavailable",
    "private video",
    "has been removed",
    "is not available",
    "no longer available",
    "blocked it",
    "account associated with this video has been terminated",
)
DOWNLOAD_HOSTS = ("www.youtube.com", "music.youtube.com")
MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class Source:
    url: str
    name: str | None = None


@dataclass(frozen=True)
class Entry:
    video_id: str
    title: str
    uploader: str | None = None
    duration: int | None = None


@dataclass(frozen=True)
class Playlist:
    playlist_id: str
    name: str
    url: str
    entries: list[Entry]
    prune_missing: bool = True  # False for single videos (they accumulate)


@dataclass(frozen=True)
class Downloaded:
    video_id: str
    path: Path
    title: str | None
    uploader: str | None
    duration: int | None
    source_abr: float | None = None  # kb/s of the stream yt-dlp picked
    source_codec: str | None = None
    source_format: str | None = None


def is_unavailable_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in UNAVAILABLE_MARKERS)


def sources_from_config(config: dict, extra_urls: list[str]) -> list[Source]:
    """config validation already checked every entry."""
    sources = [Source(url=item) if isinstance(item, str) else Source(item["url"], item.get("name"))
               for item in config["sync"]["playlists"]]
    return sources + [Source(url=u) for u in extra_urls]


# --------------------------------------------------------------------------- #
# DB helpers (tracks, playlists)
# --------------------------------------------------------------------------- #
def record_entry(e: Entry, now: str) -> None:
    db.YtTrack.insert(video_id=e.video_id, title=e.title or None, uploader=e.uploader,
                      duration=e.duration, status="pending", first_seen=now).on_conflict_ignore().execute()
    (db.YtTrack.update(title=fn.COALESCE(e.title or None, db.YtTrack.title),
                       uploader=fn.COALESCE(e.uploader, db.YtTrack.uploader),
                       duration=fn.COALESCE(e.duration, db.YtTrack.duration))
     .where(db.YtTrack.video_id == e.video_id).execute())


def link_track(video_id: str, f: AudioFile) -> None:
    """Point a track at its best file on disk."""
    fallback_title = ID_IN_NAME.sub("", f.path.stem).strip() or None
    T = db.YtTrack
    (T.insert(video_id=video_id, title=fallback_title, path=str(f.path), bitrate=f.bitrate,
              cutoff_hz=f.cutoff_hz, status="ok", origin="library", first_seen=now_iso())
     .on_conflict(conflict_target=[T.video_id], update={
         T.path: str(f.path), T.bitrate: f.bitrate, T.cutoff_hz: f.cutoff_hz,
         T.status: "ok", T.last_error: None,
         T.origin: fn.COALESCE(T.origin, "library"),
         T.title: fn.COALESCE(T.title, fallback_title),
     }).execute())


def link_fuzzy(video_id: str, f: AudioFile) -> None:
    """Use a local file whose title is close to an unavailable track (flagged origin 'fuzzy')."""
    (db.YtTrack.update(path=str(f.path), bitrate=f.bitrate, cutoff_hz=f.cutoff_hz, status="ok",
                       origin="fuzzy", last_error=None)
     .where(db.YtTrack.video_id == video_id).execute())


def fuzzy_ids() -> set[str]:
    rows = db.YtTrack.select(db.YtTrack.video_id).where(
        (db.YtTrack.origin == "fuzzy") & (db.YtTrack.status == "ok"))
    return {r.video_id for r in rows}


def mark_downloaded(d: Downloaded, bitrate: int, now: str) -> None:
    T = db.YtTrack
    (T.insert(video_id=d.video_id, title=d.title, uploader=d.uploader, duration=d.duration,
              path=str(d.path), bitrate=bitrate, status="ok", origin="download", attempts=1,
              first_seen=now, downloaded_at=now, source_abr=d.source_abr,
              source_codec=d.source_codec, source_format=d.source_format)
     .on_conflict(conflict_target=[T.video_id], update={
         T.title: fn.COALESCE(d.title, T.title),
         T.uploader: fn.COALESCE(d.uploader, T.uploader),
         T.duration: fn.COALESCE(d.duration, T.duration),
         T.path: str(d.path), T.bitrate: bitrate, T.status: "ok", T.origin: "download",
         T.attempts: T.attempts + 1, T.last_error: None, T.downloaded_at: now,
         T.source_abr: d.source_abr, T.source_codec: d.source_codec,
         T.source_format: d.source_format,
     }).execute())


def mark_failed(video_id: str, error: str, now: str) -> str:
    """Record a failed download. Returns the resulting status (failed | unavailable)."""
    status = "unavailable" if is_unavailable_error(error) else "failed"
    db.YtTrack.insert(video_id=video_id, status=status, first_seen=now).on_conflict_ignore().execute()
    (db.YtTrack.update(status=status, attempts=db.YtTrack.attempts + 1, last_error=error[:500])
     .where(db.YtTrack.video_id == video_id).execute())
    return status


def blocked_ids(max_attempts: int) -> set[str]:
    """Tracks we stop retrying: unavailable, or failed too many times."""
    T = db.YtTrack
    rows = T.select(T.video_id).where(
        (T.status == "unavailable") | ((T.status == "failed") & (T.attempts >= max_attempts)))
    return {r.video_id for r in rows}


def reset_failed() -> int:
    return (db.YtTrack.update(status="pending", attempts=0, last_error=None)
            .where(db.YtTrack.status.in_(("failed", "unavailable"))).execute())


def flag_missing() -> int:
    """Tracks marked ok whose file vanished from disk."""
    rows = db.YtTrack.select(db.YtTrack.video_id, db.YtTrack.path).where(
        (db.YtTrack.status == "ok") & db.YtTrack.path.is_null(False))
    gone = [r.video_id for r in rows if not Path(r.path).exists()]
    if gone:
        db.YtTrack.update(status="missing", path=None).where(db.YtTrack.video_id.in_(gone)).execute()
    return len(gone)


def sync_playlist(pl: Playlist, now: str, strip_emoji: bool = False) -> str:
    """Upsert the playlist and its membership. Returns the m3u8 file stem."""
    row = db.Playlist.get_or_none(db.Playlist.playlist_id == pl.playlist_id)
    if row:
        stem = row.file_stem
        (db.Playlist.update(name=pl.name, url=pl.url, last_synced=now)
         .where(db.Playlist.playlist_id == pl.playlist_id).execute())
    else:
        stem = safe_name(pl.name, strip_emoji)
        if db.Playlist.select().where(db.Playlist.file_stem == stem).exists():
            stem = f"{stem}-{pl.playlist_id[-6:]}"
        db.Playlist.create(playlist_id=pl.playlist_id, name=pl.name, file_stem=stem, url=pl.url,
                           last_synced=now)

    if not pl.entries:
        logger.warning("Playlist '%s' returned no track, membership left untouched", pl.name)
        return stem

    PT = db.PlaylistTrack
    for position, entry in enumerate(pl.entries, start=1):
        (PT.insert(playlist=pl.playlist_id, video=entry.video_id, position=position, added_at=now)
         .on_conflict(conflict_target=[PT.playlist, PT.video],
                      update={PT.position: position, PT.removed_at: None})
         .execute())

    if pl.prune_missing:
        current = {e.video_id for e in pl.entries}
        active = {vid for (vid,) in PT.select(PT.video).where(
            (PT.playlist == pl.playlist_id) & PT.removed_at.is_null()).tuples()}
        gone = list(active - current)
        if gone:
            (PT.update(removed_at=now)
             .where((PT.playlist == pl.playlist_id) & PT.video.in_(gone)).execute())
    return stem


def playlist_files(playlist_id: str) -> list[Path]:
    """Files of a playlist: current tracks first, then the ones removed upstream."""
    PT, T = db.PlaylistTrack, db.YtTrack
    rows = (PT.select(T.path).join(T, on=(PT.video == T.video_id))
            .where((PT.playlist == playlist_id) & (T.status == "ok") & T.path.is_null(False))
            .order_by(PT.removed_at.is_null(False), PT.position, PT.added_at)
            .tuples())
    seen: set[str] = set()
    paths: list[Path] = []
    for (path,) in rows:
        if path not in seen:
            seen.add(path)
            paths.append(Path(path))
    return paths


# --------------------------------------------------------------------------- #
# YouTube
# --------------------------------------------------------------------------- #
@contextmanager
def ydl_options(sync_cfg: dict, **extra) -> Iterator[dict]:
    """yt-dlp options. A cookies file is copied per call: yt-dlp rewrites it on exit."""
    opts: dict = {"quiet": True, "no_warnings": True, "noprogress": True}
    tmp_name: str | None = None
    try:
        if sync_cfg["cookies_file"]:
            fd, tmp_name = tempfile.mkstemp(suffix=".txt")
            os.close(fd)
            shutil.copyfile(sync_cfg["cookies_file"], tmp_name)
            opts["cookiefile"] = tmp_name
        elif sync_cfg["cookies_from_browser"]:
            opts["cookiesfrombrowser"] = (sync_cfg["cookies_from_browser"],)
        opts.update(extra)
        yield opts
    finally:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)


def fetch_playlist(source: Source, config: dict) -> Playlist:
    url = source.url.replace("music.youtube.com", "www.youtube.com")
    with ydl_options(config["sync"], extract_flat="in_playlist", skip_download=True) as opts:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError(f"No data returned for {source.url}")

    raw_entries = info.get("entries")
    if raw_entries is None:  # single video
        playlist_id = f"single-{datetime.now():%m%Y}"
        name = source.name or playlist_id
        raw_entries = [info]
        prune_missing = False
    else:
        playlist_id = info.get("id")
        if not playlist_id:
            raise RuntimeError(f"No playlist id returned for {source.url}")
        name = source.name or info.get("title") or playlist_id
        prune_missing = True

    entries: list[Entry] = []
    placeholders = 0
    for e in raw_entries:
        if not e or not e.get("id"):
            continue
        title = e.get("title") or ""
        if title in UNAVAILABLE_TITLES or title == e["id"]:
            # not readable on www.youtube.com: still tried later (music.youtube.com fallback)
            placeholders += 1
            title = ""
        duration = e.get("duration")
        entries.append(Entry(video_id=e["id"], title=title,
                             uploader=e.get("uploader") or e.get("channel"),
                             duration=int(duration) if duration else None))
    if placeholders:
        logger.warning("Playlist '%s': %d entr%s without readable title (private, deleted or "
                       "music-only)", name, placeholders, "y" if placeholders == 1 else "ies")
    return Playlist(playlist_id=playlist_id, name=name, url=source.url, entries=entries,
                    prune_missing=prune_missing)


def download_from(host: str, video_id: str, title: str, config: dict) -> Downloaded:
    tracks_dir = Path(config["library"]["path"]) / TRACKS_DIR
    sleep = config["sync"]["sleep_interval"]
    extra: dict = {
        # m4a source is copied as is (no generation loss), anything else gets converted
        "format": "bestaudio[ext=m4a]/bestaudio",
        "outtmpl": str(tracks_dir / "%(title)s [%(id)s].%(ext)s"),
        "writethumbnail": True,
        "retries": 5,
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "0"},
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
            {"key": "FFmpegMetadata", "add_metadata": True},
            {"key": "EmbedThumbnail"},
        ],
    }
    if sleep:
        extra["sleep_interval"] = sleep
        extra["max_sleep_interval"] = sleep * 2

    logger.debug("start: %s (%s) via %s", title or video_id, video_id, host)
    with ydl_options(config["sync"], **extra) as opts:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://{host}/watch?v={video_id}", download=True)
    if not info:
        raise RuntimeError("yt-dlp returned no info")

    path: Path | None = None
    for dl in info.get("requested_downloads") or []:
        if dl.get("filepath"):
            path = Path(dl["filepath"])
    if path is None or not path.exists():
        # glob char class [[] / []] matches the literal brackets around the ID
        candidates = [p for p in tracks_dir.glob(f"*[[]{video_id}[]].*")
                      if p.suffix.lower() in AUDIO_EXTS]
        if not candidates:
            raise RuntimeError("downloaded file not found on disk")
        path = candidates[0]

    duration = info.get("duration")
    stream = (info.get("requested_downloads") or [{}])[0]  # the audio stream yt-dlp picked
    abr = stream.get("abr") or info.get("abr")
    return Downloaded(
        video_id=video_id,
        path=path,
        title=info.get("title"),
        uploader=info.get("uploader") or info.get("channel"),
        duration=int(duration) if duration else None,
        source_abr=round(float(abr), 1) if abr else None,
        source_codec=stream.get("acodec") or info.get("acodec"),
        source_format=str(stream["format_id"]) if stream.get("format_id") else None,
    )


def download_one(video_id: str, title: str, config: dict) -> Downloaded:
    """Try www.youtube.com, then music.youtube.com when the video is reported unavailable."""
    last_exc: Exception | None = None
    for host in DOWNLOAD_HOSTS:
        try:
            result = download_from(host, video_id, title, config)
            src = (f"{result.source_codec or '?'} {result.source_abr or '?'} kb/s, "
                   f"format {result.source_format or '?'}")
            logger.info("done: %s (%s) [%s]", result.title or title or video_id, video_id, src)
            return result
        except yt_dlp.utils.DownloadError as exc:
            last_exc = exc
            if not is_unavailable_error(str(exc)):
                raise
            logger.debug("unavailable on %s: %s", host, video_id)
    if last_exc is None:
        raise RuntimeError("no download host configured")
    raise last_exc


def write_m3u8(path: Path, files: list[Path]) -> None:
    """Generated from the DB, additive: tracks removed upstream stay."""
    lines = ["#EXTM3U"]
    for p in files:
        lines.append(f"#EXTINF:-1,{p.stem}")
        lines.append(str(p))
    tmp = path.with_suffix(".m3u8.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #
def _fetch_all(sources: list[Source], config: dict) -> list[Playlist]:
    playlists: list[Playlist] = []
    seen_ids: set[str] = set()
    for source in sources:
        try:
            pl = fetch_playlist(source, config)
        except Exception as exc:
            logger.error("Cannot fetch %s: %s", source.url, first_line(str(exc)))
            continue
        if pl.prune_missing and pl.playlist_id in seen_ids:
            logger.warning("Playlist '%s' listed twice, skipped", pl.name)
            continue
        seen_ids.add(pl.playlist_id)
        logger.info("Playlist '%s': %d track(s)", pl.name, len(pl.entries))
        playlists.append(pl)
    return playlists


def _download_missing(missing: dict[str, str], config: dict) -> tuple[int, int]:
    """Download in threads, record each result as it lands. Returns (failed, unavailable)."""
    failed = unavailable = 0
    (Path(config["library"]["path"]) / TRACKS_DIR).mkdir(exist_ok=True)
    with ThreadPoolExecutor(max_workers=config["sync"]["threads"], thread_name_prefix="T") as pool:
        futures = {pool.submit(download_one, vid, title, config): vid for vid, title in missing.items()}
        for fut in as_completed(futures):
            vid = futures[fut]
            try:
                downloaded = fut.result()
                bitrate = read_audio_file(downloaded.path).bitrate
                mark_downloaded(downloaded, bitrate, now_iso())  # autocommit: survives a Ctrl-C
            except Exception as exc:
                status = mark_failed(vid, str(exc), now_iso())
                if status == "unavailable":
                    unavailable += 1
                else:
                    failed += 1
                logger.error("%s: %s (%s) %s", status, missing[vid] or vid, vid, first_line(str(exc)))
    return failed, unavailable


def sync(config: dict, pinned: frozenset[str], extra_urls: list[str], dry_run: bool,
         prune: bool, retry_failed: bool) -> int:
    """Exit code: 0 ok, 1 some downloads failed, 2 refused (ambiguous prune, no source)."""
    sources = sources_from_config(config, extra_urls)
    if not sources:
        logger.error("No playlist URL configured (sync.playlists)")
        return 2
    library_dir = Path(config["library"]["path"])
    rank = make_rank(library_dir, config["sync"]["keep_priority"])
    now = now_iso()
    if retry_failed and not dry_run:
        logger.info("%d track(s) reset for retry", reset_failed())

    index, files = build_index(config, pinned)
    report(index, files)
    if prune:
        if not prune_step(index, library_dir, dry_run, now):
            return 2
        if not dry_run:
            index = LibraryIndex(scan_library(library_dir), rank, pinned)

    playlists = _fetch_all(sources, config)
    similar: set[str] = set()

    def link_similar(entry: Entry) -> bool:
        """Reuse a local file with a close title for a track YouTube will not give us."""
        match = index.fuzzy_resolve(entry.title)
        if match is None:
            return False
        if dry_run:
            logger.info("would link by similar title: %s -> %s", entry.title, match.path.name)
        else:
            link_fuzzy(entry.video_id, match)
            logger.info("linked by similar title (check with todo): %s -> %s",
                        entry.title, match.path.name)
        similar.add(entry.video_id)
        return True

    missing: dict[str, str] = {}
    skipped: dict[str, str] = {}
    stems: dict[str, str] = {}
    with db.database.atomic() as txn:  # rolled back on a dry run
        for pl in playlists:
            for entry in pl.entries:
                record_entry(entry, now)
            stems[pl.playlist_id] = sync_playlist(pl, now, config["sync"]["strip_emoji_filenames"])

        blocked = set() if retry_failed else blocked_ids(MAX_ATTEMPTS)
        similar.update(fuzzy_ids())
        for pl in playlists:
            for entry in pl.entries:
                if index.resolve(entry.video_id, entry.title) is not None or entry.video_id in similar:
                    continue
                if entry.video_id in blocked:
                    if link_similar(entry):
                        continue
                    skipped.setdefault(entry.video_id, entry.title)
                else:
                    missing.setdefault(entry.video_id, entry.title)
        if skipped:
            logger.info("%d track(s) skipped (unavailable, or failed %d times): sync --retry-failed "
                        "to retry, stats to list", len(skipped), MAX_ATTEMPTS)
            for vid, title in skipped.items():
                logger.debug("skipped: %s (%s)", title or vid, vid)
        logger.info("%d track(s) to download", len(missing))

        if dry_run:
            for vid, title in missing.items():
                logger.debug("would download: %s (%s)", title or vid, vid)
            logger.info("Dry run: nothing downloaded, DB untouched (details in log file, -v to print them)")
            txn.rollback()
            return 0

    failed = unavailable = 0
    if missing:
        failed, unavailable = _download_missing(missing, config)
        index = LibraryIndex(scan_library(library_dir), rank, pinned)
        unavailable_now = blocked_ids(MAX_ATTEMPTS)
        for pl in playlists:
            for entry in pl.entries:
                if (entry.video_id in unavailable_now and entry.video_id not in similar
                        and index.resolve(entry.video_id, entry.title) is None):
                    link_similar(entry)

    with db.database.atomic():
        for pl in playlists:
            for entry in pl.entries:
                f = index.resolve(entry.video_id, entry.title)
                if f is not None:
                    link_track(entry.video_id, f)
        for vid, f in index.by_id.items():
            link_track(vid, f)
        flagged = flag_missing()
    if flagged:
        logger.warning("%d track(s) in DB have no file on disk anymore", flagged)

    playlists_dir = library_dir / PLAYLISTS_DIR
    playlists_dir.mkdir(exist_ok=True)
    for pl in playlists:
        paths = [p for p in playlist_files(pl.playlist_id) if p.exists()]
        stem = stems[pl.playlist_id]
        write_m3u8(playlists_dir / f"{stem}.m3u8", paths)
        logger.info("Playlist file '%s.m3u8': %d track(s)", stem, len(paths))

    logger.info("Done: %d downloaded, %d failed, %d unavailable",
                len(missing) - failed - unavailable, failed, unavailable)
    return 1 if failed else 0
