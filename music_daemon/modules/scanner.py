# music_daemon/modules/scanner.py
"""Library scan (cached in the files table), duplicate detection, prune and undo."""
import difflib
import json
import logging
import os
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from peewee import chunked

from music_daemon import db
from music_daemon.utils.audio import (
    AUDIO_EXTS,
    FP_MIN_SIMILARITY,
    AudioFile,
    decode_fingerprint,
    matching_pairs,
    pair_similarity,
    read_audio_file,
)
from music_daemon.utils.tags import (
    HEX_DUMP_RE,
    clean_stem,
    nfc,
    normalize,
    strip_featuring,
    strip_original_mix,
    variant_words,
    words,
)

logger = logging.getLogger(__name__)

TRACKS_DIR = "_tracks"
PLAYLISTS_DIR = "_playlists"
DUPLICATES_DIR = "_duplicates"
LOGS_DIR = "_logs"
SKIPPED_DIRS = (DUPLICATES_DIR, PLAYLISTS_DIR, LOGS_DIR)

TITLE_DUP_SECONDS = 3  # same artist and title count as the same track within this duration gap
GENERIC_ARTISTS = {"various", "variousartists", "va", "unknown", "unknownartist", "artist"}
GENERIC_TITLES = {"untitled", "intro", "outro", "track", "unknown", "unknowntrack", "audiotrack"}
BITRATE_TOLERANCE = 0.10  # bitrates closer than this (relative) count as the same encode
MTIME_TOLERANCE_S = 60  # modification times closer than this count as the same age
CUTOFF_TOLERANCE_HZ = 1000  # cutoffs closer than this count as the same quality
REVIEW_CUTOFF = 0.6  # title similarity to suggest a local file in review (a human decides)
REVIEW_MAX = 5
INSTRUMENTAL_WORDS = {"instrumental", "instru", "inst", "acapella", "acappella"}
MASTER_WORDS = {"master", "mastered"}
PREMASTER_WORDS = {"mix", "premaster", "6db"}  # a mixdown, or its -6 dB headroom export


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #
def _from_row(path: Path, row: db.File) -> AudioFile:
    return AudioFile(
        path=path,
        video_id=row.video_id,
        bitrate=row.bitrate,
        title_keys=frozenset(json.loads(row.title_keys)),
        cutoff_hz=row.cutoff_hz or None,
        mtime_ns=row.mtime_ns,
        size=row.size,
        artist_key=row.artist_key or "",
        tag_title_key=row.tag_title_key or "",
        duration=row.duration or 0.0,
        fingerprint=decode_fingerprint(row.fingerprint),
    )


def _upsert_file(f: AudioFile, mtime_ns: int, size: int) -> None:
    """A changed file loses its cached analysis (cutoff and fingerprint)."""
    values = {
        db.File.mtime_ns: mtime_ns, db.File.size: size, db.File.video_id: f.video_id,
        db.File.bitrate: f.bitrate, db.File.title_keys: json.dumps(sorted(f.title_keys)),
        db.File.artist_key: f.artist_key, db.File.tag_title_key: f.tag_title_key,
        db.File.duration: f.duration,
    }
    (db.File.insert({db.File.path: str(f.path), **values})
     .on_conflict(conflict_target=[db.File.path],
                  update={**values, db.File.cutoff_hz: None, db.File.fingerprint: None})
     .execute())


def delete_files(paths) -> None:
    for batch in chunked(list(paths), 500):
        db.File.delete().where(db.File.path.in_(batch)).execute()


def scan_library(library_dir: Path) -> list[AudioFile]:
    """Walk the library. Only files whose mtime/size changed are re-read (cache in DB)."""
    cached = {row.path: row for row in db.File.select()}
    seen: set[str] = set()
    files: list[AudioFile] = []
    with db.database.atomic():
        for path in sorted(library_dir.rglob("*")):
            rel_parts = path.relative_to(library_dir).parts
            if (
                not path.is_file()
                or path.suffix.lower() not in AUDIO_EXTS
                or path.name.startswith(".")
                or rel_parts[0] in SKIPPED_DIRS
            ):
                continue
            stat = path.stat()
            key = str(path)
            seen.add(key)
            row = cached.get(key)
            if (
                row and row.mtime_ns == stat.st_mtime_ns and row.size == stat.st_size
                and row.duration is not None  # rows from before the tag columns are read again once
            ):
                files.append(_from_row(path, row))
            else:
                f = read_audio_file(path)
                _upsert_file(f, stat.st_mtime_ns, stat.st_size)
                files.append(replace(f, mtime_ns=stat.st_mtime_ns, size=stat.st_size))
        delete_files(set(cached) - seen)
    return files


# --------------------------------------------------------------------------- #
# Index: best copy per video ID, same track detection
# --------------------------------------------------------------------------- #
def make_rank(library_dir: Path, priority: list[str]) -> Callable[[Path], int]:
    """Lower rank wins ties: index of the first keep_priority folder containing the file."""
    prefixes = [library_dir / p for p in priority]

    def rank(path: Path) -> int:
        for i, prefix in enumerate(prefixes):
            if path == prefix or prefix in path.parents:
                return i
        return len(prefixes)

    return rank


def _is_instrumental(f: AudioFile) -> bool:
    """Instrumental / acapella from the file name, or from a (truncated name's) title tag."""
    return bool(words(f.path.stem) & INSTRUMENTAL_WORDS) or any(
        w in k for k in f.title_keys for w in ("instrumental", "acapella", "acappella"))


def _master_over_mix(a: AudioFile, b: AudioFile) -> bool:
    """A master beats its premaster (mix, -6db), whatever their bitrates (24 bit is no better)."""
    wa, wb = words(a.path.stem), words(b.path.stem)
    return bool(wa & MASTER_WORDS) and bool(wb & PREMASTER_WORDS) and not wb & MASTER_WORDS


def _hex_dump(f: AudioFile) -> bool:
    return bool(HEX_DUMP_RE.match(f.path.name))


class LibraryIndex:
    """Best copy per video ID, plus a title fallback.

    Order of criteria: spectral cutoff (when both copies were analyzed and clearly differ),
    then container bitrate (only when it differs by more than BITRATE_TOLERANCE), then the copy
    referenced in Rekordbox, then keep_priority folders, then the oldest file, then bitrate
    (identical size and age: any copy).

    Copies without a shared video ID are the same track when they share artist, title tag and
    duration (title_duplicates), or their audio fingerprint and duration (audio_duplicates).
    Two fingerprinted copies whose prints differ are never the same track (other version).
    """

    def __init__(
        self,
        files: list[AudioFile],
        rank: Callable[[Path], int] | None = None,
        pinned: frozenset[str] = frozenset(),
    ) -> None:
        self.rank: Callable[[Path], int] = rank or (lambda _path: 0)
        self.pinned = pinned
        self.title_duplicates: list[tuple[AudioFile, AudioFile]] = []  # (loser, winner)
        self.audio_duplicates: list[tuple[AudioFile, AudioFile]] = []  # (loser, winner)
        self.other_versions: list[tuple[AudioFile, AudioFile]] = []  # same tags, other print
        self.by_id: dict[str, AudioFile] = {}
        self.by_key: dict[str, AudioFile] = {}
        self.duplicates: list[AudioFile] = []

        for f in files:
            if f.video_id:
                current = self.by_id.get(f.video_id)
                if current is None:
                    self.by_id[f.video_id] = f
                elif self._better(f, current):
                    self.by_id[f.video_id] = f
                    self.duplicates.append(current)
                else:
                    self.duplicates.append(f)
            for key in f.title_keys:
                current = self.by_key.get(key)
                if current is None or self._better(f, current):
                    self.by_key[key] = f
        candidates = [f for f in files if not f.video_id] + list(self.by_id.values())
        self._find_title_duplicates(candidates)
        self._find_audio_duplicates(candidates)

    def _find_title_duplicates(self, candidates: list[AudioFile]) -> None:
        """Same artist, same title tag and nearly the same duration."""
        groups: dict[tuple[str, str], list[AudioFile]] = {}
        for f in candidates:
            if (
                len(f.artist_key) >= 2 and len(f.tag_title_key) >= 4 and f.duration > 0
                and f.artist_key not in GENERIC_ARTISTS and f.tag_title_key not in GENERIC_TITLES
            ):
                groups.setdefault((f.artist_key, f.tag_title_key), []).append(f)
        for members in groups.values():
            members.sort(key=lambda f: (f.duration, str(f.path)))
            cluster = [members[0]]
            for f in members[1:]:
                if f.duration - cluster[-1].duration <= TITLE_DUP_SECONDS:
                    cluster.append(f)
                else:
                    self._close_cluster(cluster, self.title_duplicates)
                    cluster = [f]
            self._close_cluster(cluster, self.title_duplicates)

    def _find_audio_duplicates(self, candidates: list[AudioFile]) -> None:
        """Same fingerprint, nearly the same duration, not already found by title."""
        taken = {id(f) for pair in self.title_duplicates for f in pair}
        prints = [f for f in candidates if f.fingerprint and f.duration > 0 and id(f) not in taken]
        parent = list(range(len(prints)))

        def root(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i, j, _score in matching_pairs([f.fingerprint for f in prints]):
            if (abs(prints[i].duration - prints[j].duration) <= TITLE_DUP_SECONDS
                    and _is_instrumental(prints[i]) == _is_instrumental(prints[j])):
                parent[root(i)] = root(j)
        clusters: dict[int, list[AudioFile]] = {}
        for i, f in enumerate(prints):
            clusters.setdefault(root(i), []).append(f)
        for cluster in clusters.values():
            self._close_cluster(sorted(cluster, key=lambda f: str(f.path)), self.audio_duplicates)

    @staticmethod
    def _other_version(a: AudioFile, b: AudioFile) -> bool:
        """Instrumental vs vocal (prints alike, songs not), or fingerprints that differ."""
        if _is_instrumental(a) != _is_instrumental(b):
            return True
        return bool(a.fingerprint and b.fingerprint) and (
            pair_similarity(a.fingerprint, b.fingerprint) < FP_MIN_SIMILARITY
        )

    def _close_cluster(self, cluster: list[AudioFile], out: list[tuple[AudioFile, AudioFile]]) -> None:
        if len(cluster) < 2:
            return
        best = cluster[0]
        for f in cluster[1:]:
            if self._better(f, best):
                best = f
        for f in cluster:
            if f is best:
                continue
            if self._other_version(f, best):
                self.other_versions.append((f, best))
            else:
                out.append((f, best))

    def _tie(self, a: AudioFile, b: AudioFile) -> bool:
        """Nothing decides between the two copies."""
        return (
            not (_master_over_mix(a, b) or _master_over_mix(b, a))
            and not self._cutoff_gap(a, b)
            and a.bitrate == b.bitrate
            and _hex_dump(a) == _hex_dump(b)
            and self.is_pinned(a.path) == self.is_pinned(b.path)
            and self.rank(a.path) == self.rank(b.path)
            and not self._age_gap(a, b)
            and not (a.size and a.size == b.size)
        )

    def _movable(self, pairs: list[tuple[AudioFile, AudioFile]]) -> list[tuple[AudioFile, AudioFile]]:
        """Safe to move: no YouTube ID to keep linked, not referenced in Rekordbox, decided."""
        return [
            (loser, winner) for loser, winner in pairs
            if not loser.video_id and not self.is_pinned(loser.path) and not self._tie(loser, winner)
        ]

    def movable_title_duplicates(self) -> list[tuple[AudioFile, AudioFile]]:
        return self._movable(self.title_duplicates)

    def movable_audio_duplicates(self) -> list[tuple[AudioFile, AudioFile]]:
        return self._movable(self.audio_duplicates)

    @staticmethod
    def _cutoff_gap(a: AudioFile, b: AudioFile) -> bool:
        """True when both copies were analyzed and their spectral cutoffs clearly differ."""
        return (
            a.cutoff_hz is not None
            and b.cutoff_hz is not None
            and abs(a.cutoff_hz - b.cutoff_hz) >= CUTOFF_TOLERANCE_HZ
        )

    @staticmethod
    def _bitrate_gap(a: AudioFile, b: AudioFile) -> bool:
        top = max(a.bitrate, b.bitrate)
        return top > 0 and abs(a.bitrate - b.bitrate) / top > BITRATE_TOLERANCE

    @staticmethod
    def _age_gap(a: AudioFile, b: AudioFile) -> bool:
        return abs(a.mtime_ns - b.mtime_ns) > MTIME_TOLERANCE_S * 1_000_000_000

    def is_pinned(self, path: Path) -> bool:
        return nfc(path) in self.pinned

    def _better(self, a: AudioFile, b: AudioFile) -> bool:
        if _master_over_mix(a, b) or _master_over_mix(b, a):
            return _master_over_mix(a, b)
        if self._cutoff_gap(a, b):
            return a.cutoff_hz > b.cutoff_hz
        if self._bitrate_gap(a, b):
            return a.bitrate > b.bitrate
        pin_a, pin_b = not self.is_pinned(a.path), not self.is_pinned(b.path)  # False (pinned) wins
        if pin_a != pin_b:
            return pin_b
        if _hex_dump(a) != _hex_dump(b):
            return _hex_dump(b)
        rank_a, rank_b = self.rank(a.path), self.rank(b.path)
        if rank_a != rank_b:
            return rank_a < rank_b
        if self._age_gap(a, b):
            return a.mtime_ns < b.mtime_ns
        if a.size and a.size == b.size and a.bitrate == b.bitrate:
            return str(a.path) < str(b.path)  # identical copies, any pick is fine
        return a.bitrate > b.bitrate

    def ambiguous_duplicates(self) -> list[AudioFile]:
        """Duplicates nothing decides: same quality, same pin and rank, same age, same bitrate."""
        return [dup for dup in self.duplicates if self._tie(dup, self.by_id[dup.video_id])]

    def candidates(self, title: str, artist: str = "") -> list[tuple[float, AudioFile, bool]]:
        """Local files whose name or title tag is close to title (or artist + title), best first:
        (similarity, file, other_variant). Only suggestions for review, never linked as is."""
        title = strip_original_mix(title)  # shared "(Original Mix)" suffixes are not a match
        short = strip_featuring(title)
        keys = {normalize(t) for t in (title, short, f"{artist} {title}", f"{artist} {short}")} - {""}
        if not keys:
            return []
        wanted = variant_words(title)
        best: dict[Path, tuple[float, AudioFile]] = {}
        for key, f in self.by_key.items():
            score = 0.0
            for k in keys:
                matcher = difflib.SequenceMatcher(None, k, key)
                if matcher.real_quick_ratio() >= REVIEW_CUTOFF and matcher.quick_ratio() >= REVIEW_CUTOFF:
                    score = max(score, matcher.ratio())
            if score >= REVIEW_CUTOFF and score > best.get(f.path, (0.0, f))[0]:
                best[f.path] = (score, f)
        ranked = sorted(best.values(), key=lambda sf: (-sf[0], str(sf[1].path)))[:REVIEW_MAX]
        return [(score, f, variant_words(f.path.stem) != wanted) for score, f in ranked]

    def resolve(self, video_id: str, title: str) -> AudioFile | None:
        found = self.by_id.get(video_id)
        if found is None and title:
            found = self.by_key.get(normalize(title))
        return found


# --------------------------------------------------------------------------- #
# Prune / undo (every move is journaled first)
# --------------------------------------------------------------------------- #
def prune_duplicates(index: LibraryIndex, library_dir: Path, run_id: str) -> int:
    """Move lower quality copies to _duplicates, journaling every move. Returns the count."""
    dest_dir = library_dir / DUPLICATES_DIR
    dest_dir.mkdir(exist_ok=True)
    pairs = [(dup, index.by_id[dup.video_id], "same video ID") for dup in index.duplicates]
    pairs += [(lo, win, "same artist, title, duration") for lo, win in index.movable_title_duplicates()]
    pairs += [(lo, win, "same audio fingerprint") for lo, win in index.movable_audio_duplicates()]
    moved = 0
    moved_for: dict[Path, list[AudioFile]] = {}
    for dup, best, why in pairs:
        if index.is_pinned(dup.path):
            logger.warning("Kept (referenced in Rekordbox, relink needed to use %s): %s",
                           best.path.name, dup.path)
            continue
        dest = dest_dir / dup.path.name
        n = 1
        while dest.exists():
            dest = dest_dir / f"{dup.path.stem} ({n}){dup.path.suffix}"
            n += 1
        # journal first: a crash leaves a harmless entry, never an untracked move
        move = db.Move.create(run_id=run_id, src=str(dup.path), dest=str(dest),
                              reason="duplicate", moved_at=now_iso())
        try:
            shutil.move(str(dup.path), str(dest))
        except OSError as exc:
            move.delete_instance()
            logger.error("Cannot move %s: %s", dup.path, exc)
            continue
        delete_files([str(dup.path)])
        moved += 1
        moved_for.setdefault(best.path, []).append(dup)
        logger.debug("duplicate moved (%s, %d kb/s): %s -> %s (kept %s)",
                     why, dup.bitrate // 1000, dup.path, dest, best.path)
    for kept, losers in moved_for.items():
        new_name = better_name(kept, losers, index)
        if new_name:
            _rename(kept, kept.with_name(new_name), run_id)
    return moved


def better_name(kept: Path, losers: list[AudioFile], index: LibraryIndex) -> str | None:
    """A dump-named copy that won loses its prefix, and takes the full name of a copy it
    replaced when that name holds all its words (dump names are cut at about 30 characters).
    Never for a file Rekordbox references: its cues would be lost."""
    if not HEX_DUMP_RE.match(kept.name) or index.is_pinned(kept):
        return None
    stem = clean_stem(kept.stem)
    needed = {w for w in words(stem) if not w.isdigit()}  # track numbers differ between sources
    fuller = [clean_stem(lo.path.stem) for lo in losers
              if not HEX_DUMP_RE.match(lo.path.name) and needed <= words(lo.path.stem)]
    stem = max(fuller, key=len, default=stem)
    return f"{stem}{kept.suffix}" if stem else None


def _rename(src: Path, dest: Path, run_id: str) -> None:
    if dest.exists():
        logger.warning("Not renamed, %s already exists: %s", dest.name, src)
        return
    move = db.Move.create(run_id=run_id, src=str(src), dest=str(dest), reason="rename",
                          moved_at=now_iso())
    try:
        os.rename(src, dest)
    except OSError as exc:
        move.delete_instance()
        logger.error("Cannot rename %s: %s", src, exc)
        return
    delete_files([str(src)])
    db.YtTrack.update(path=str(dest)).where(db.YtTrack.path == str(src)).execute()
    logger.info("renamed: %s -> %s", src.name, dest.name)


def last_prune_moves() -> list[db.Move]:
    """Moves and renames of the last prune run, last first (renames are undone before moves)."""
    prune = db.Move.reason.in_(("duplicate", "rename"))
    last = (db.Move.select().where(prune & db.Move.undone_at.is_null())
            .order_by(db.Move.id.desc()).first())
    if last is None:
        return []
    return list(db.Move.select()
                .where((db.Move.run_id == last.run_id) & prune & db.Move.undone_at.is_null())
                .order_by(db.Move.id.desc()))


def undo_last_prune(dry_run: bool) -> int:
    """Put the files of the most recent prune run back where they came from."""
    moves = last_prune_moves()
    if not moves:
        logger.info("No prune to undo")
        return 0
    restored = 0
    for m in moves:
        src, dest = Path(m.src), Path(m.dest)
        if not dest.exists():
            logger.warning("Cannot restore, file gone from %s: %s", DUPLICATES_DIR, dest.name)
            if not dry_run:
                m.undone_at = now_iso()
                m.save()
            continue
        if src.exists():
            logger.warning("Cannot restore, original location occupied: %s", src)
            continue
        if dry_run:
            logger.info("would restore: %s", src)
            restored += 1
            continue
        src.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dest), str(src))
        m.undone_at = now_iso()
        m.save()
        restored += 1
        logger.debug("restored: %s", src)
    logger.info("%s %d/%d file(s) from prune run %s", "Would restore" if dry_run else "Restored",
                restored, len(moves), moves[0].run_id)
    return restored


# --------------------------------------------------------------------------- #
# Scan + report + optional prune (shared by the scan and sync commands)
# --------------------------------------------------------------------------- #
def report(index: LibraryIndex, files: list[AudioFile]) -> None:
    ambiguous = index.ambiguous_duplicates()
    logger.info(
        "%d audio file(s), %d video ID(s) indexed, %d duplicate copie(s) "
        "(%d ambiguous: nothing decides which to keep)",
        len(files), len(index.by_id), len(index.duplicates), len(ambiguous),
    )
    for label, pairs, movable in (
        ("same artist, title, duration", index.title_duplicates, index.movable_title_duplicates()),
        ("same audio fingerprint", index.audio_duplicates, index.movable_audio_duplicates()),
    ):
        logger.info(
            "%d copie(s) of the same track without shared ID (%s): %d movable, "
            "%d kept (YouTube ID, referenced in Rekordbox, or undecided)",
            len(pairs), label, len(movable), len(pairs) - len(movable),
        )
        for loser, winner in pairs:
            logger.debug("same track (%s): %s (%d kb/s) < %s (%d kb/s)", label, loser.path,
                         loser.bitrate // 1000, winner.path, winner.bitrate // 1000)
    if index.other_versions:
        logger.info("%d copie(s) share artist, title and duration but not the audio: kept as "
                    "other versions", len(index.other_versions))
        for a, b in index.other_versions:
            logger.debug("other version: %s <> %s", a.path, b.path)
    unknown = sum(1 for f in files if f.bitrate == 0)
    if unknown:
        logger.info("%d file(s) without readable bitrate (they never win a dedup, see log file)",
                    unknown)
    for dup in index.duplicates:
        best = index.by_id[dup.video_id]
        logger.debug("duplicate: %s (%d kb/s, cutoff %s) < %s (%d kb/s, cutoff %s)",
                     dup.path, dup.bitrate // 1000, dup.cutoff_hz or "?",
                     best.path, best.bitrate // 1000, best.cutoff_hz or "?")
    for dup in ambiguous:
        logger.debug("ambiguous duplicate (nothing decides which copy to keep): %s", dup.path)
    unanalyzed = sum(1 for dup in index.duplicates
                     if dup.cutoff_hz is None or index.by_id[dup.video_id].cutoff_hz is None)
    if unanalyzed:
        logger.info("%d duplicate(s) have no spectral analysis: run analyze for a quality "
                    "based pick", unanalyzed)


def prune_step(index: LibraryIndex, library_dir: Path, dry_run: bool, run_id: str) -> bool:
    """Prune when nothing is ambiguous. Returns False when it refused."""
    ambiguous = index.ambiguous_duplicates()
    if ambiguous:
        logger.error(
            "Refusing to prune: %d duplicate(s) are ambiguous. Set rekordbox.xml_path or "
            "sync.keep_priority in the config; the list is in the log file (-v to print it).",
            len(ambiguous),
        )
        return False
    moves = index.movable_title_duplicates() + index.movable_audio_duplicates()
    if not (index.duplicates or moves):
        return True
    if dry_run:
        movable = [x for x in index.duplicates if not index.is_pinned(x.path)]
        logger.info(
            "Would move %d duplicate(s) to %s: %d by YouTube ID, %d by tags or fingerprint; "
            "%d kept in place (referenced in Rekordbox)",
            len(movable) + len(moves), DUPLICATES_DIR, len(movable), len(moves),
            len(index.duplicates) - len(movable),
        )
        for dup in movable:
            logger.debug("would move: %s (kept %s)", dup.path, index.by_id[dup.video_id].path)
        for loser, winner in moves:
            logger.debug("would move (same track): %s (kept %s)", loser.path, winner.path)
        losers_of: dict[Path, list[AudioFile]] = {}
        for loser, winner in moves:
            if not index.is_pinned(loser.path):
                losers_of.setdefault(winner.path, []).append(loser)
        for kept, losers in losers_of.items():
            new_name = better_name(kept, losers, index)
            if new_name:
                logger.info("would rename: %s -> %s", kept.name, new_name)
        for dup in index.duplicates:
            if index.is_pinned(dup.path):
                logger.warning("Would keep (referenced in Rekordbox): %s", dup.path)
        return True
    moved = prune_duplicates(index, library_dir, run_id)
    logger.info("%d duplicate(s) moved to %s (undo with undo-prune)", moved, DUPLICATES_DIR)
    return True


def build_index(config: dict, pinned: frozenset[str]) -> tuple[LibraryIndex, list[AudioFile]]:
    library_dir = Path(config["library"]["path"])
    rank = make_rank(library_dir, config["sync"]["keep_priority"])
    logger.info("Scanning %s", library_dir)
    files = scan_library(library_dir)
    return LibraryIndex(files, rank, pinned), files


def run_scan(config: dict, pinned: frozenset[str], dry_run: bool, prune: bool) -> int:
    """Scan, report duplicates, prune them if asked. Exit code: 0 ok, 2 prune refused."""
    index, files = build_index(config, pinned)
    report(index, files)
    if prune and not prune_step(index, Path(config["library"]["path"]), dry_run, now_iso()):
        return 2
    return 0
