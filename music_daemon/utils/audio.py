# music_daemon/utils/audio.py
"""Audio file metadata (mutagen) and chromaprint fingerprint comparison (pure)."""
import base64
import logging
import struct
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from mutagen import File as MutagenFile

from music_daemon.utils.tags import ID_IN_NAME, ID_IN_TEXT, normalize

logger = logging.getLogger(__name__)

AUDIO_EXTS = {".mp3", ".m4a", ".flac", ".wav", ".aiff", ".aif", ".ogg", ".opus"}

FP_BITS = 32
FP_MIN_SIMILARITY = 0.83  # bit agreement at the best offset; other mixes of a song stay under 0.82
FP_MIN_SHARED = 10  # identical 32 bit items needed before two prints are compared at all
FP_MAX_ITEM_FILES = 30  # items found in more files than this (silence...) carry no signal


@dataclass(frozen=True)
class AudioFile:
    path: Path
    video_id: str | None
    bitrate: int
    title_keys: frozenset[str]
    cutoff_hz: int | None = None  # spectral cutoff, None until analyze has run
    mtime_ns: int = 0
    size: int = 0
    artist_key: str = ""  # normalized tag artist and title, with the duration: same track detection
    tag_title_key: str = ""
    duration: float = 0.0
    fingerprint: tuple[int, ...] | None = None  # chromaprint raw items, None until analyze has run


def tag_text(tags) -> str:
    """Flatten tags to text, skipping embedded cover art."""
    return " ".join(str(tags[k]) for k in tags.keys() if not str(k).startswith(("covr", "APIC")))


def read_audio_file(path: Path) -> AudioFile:
    stem = path.stem
    id_match = ID_IN_NAME.search(stem)
    video_id = id_match.group(1) if id_match else None
    bitrate = 0
    keys = {normalize(ID_IN_NAME.sub("", stem))}
    artist_key = tag_title_key = ""
    duration = 0.0

    try:
        audio = MutagenFile(path)
        if audio is not None:
            bitrate = int(getattr(audio.info, "bitrate", 0) or 0)
            duration = float(getattr(audio.info, "length", 0) or 0)
            if audio.tags is not None:
                if video_id is None:
                    # yt-dlp --embed-metadata stores the source URL in the tags
                    url_match = ID_IN_TEXT.search(tag_text(audio.tags))
                    video_id = url_match.group(1) if url_match else None
                easy = MutagenFile(path, easy=True)
                if easy is not None and easy.tags:
                    titles, artists = easy.tags.get("title", []), easy.tags.get("artist", [])
                    keys.update(normalize(t) for t in titles)
                    tag_title_key = normalize(titles[0]) if titles else ""
                    artist_key = normalize(artists[0]) if artists else ""
    except Exception as exc:  # corrupt tags must not stop the scan
        logger.debug("Cannot read tags of %s: %s", path, exc)

    keys.discard("")
    return AudioFile(
        path=path, video_id=video_id, bitrate=bitrate, title_keys=frozenset(keys),
        artist_key=artist_key, tag_title_key=tag_title_key, duration=duration,
    )


# --------------------------------------------------------------------------- #
# Fingerprints
# --------------------------------------------------------------------------- #
def encode_fingerprint(items: list[int]) -> str:
    return base64.b64encode(struct.pack(f"<{len(items)}I", *items)).decode("ascii")


def decode_fingerprint(text: str | None) -> tuple[int, ...] | None:
    if not text:
        return None
    raw = base64.b64decode(text)
    return struct.unpack(f"<{len(raw) // 4}I", raw)


def similarity(a: tuple[int, ...], b: tuple[int, ...], offset: int) -> float:
    """Share of equal bits when b is shifted by offset items against a."""
    pairs = list(zip(a[max(offset, 0):], b[max(-offset, 0):]))
    if not pairs:
        return 0.0
    diff = sum((x ^ y).bit_count() for x, y in pairs)
    return 1 - diff / (FP_BITS * len(pairs))


def pair_similarity(a: tuple[int, ...], b: tuple[int, ...]) -> float:
    """Similarity of two prints at the offset where their identical items line up, 0 if none."""
    positions: dict[int, list[int]] = defaultdict(list)
    for pos, item in enumerate(a):
        positions[item].append(pos)
    counter = Counter(pa - pb for pb, item in enumerate(b) for pa in positions.get(item, ()))
    if not counter:
        return 0.0
    offset, shared = counter.most_common(1)[0]
    return similarity(a, b, offset) if shared >= FP_MIN_SHARED else 0.0


def matching_pairs(prints: list[tuple[int, ...]]) -> list[tuple[int, int, float]]:
    """(i, j, similarity) for every pair of fingerprints of the same recording.

    An inverted index of the 32 bit items keeps this near linear: only prints sharing
    many identical items are compared, at the offset where those items line up.
    """
    index: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for i, fp in enumerate(prints):
        for pos, item in enumerate(fp):
            index[item].append((i, pos))

    offsets: dict[tuple[int, int], Counter] = defaultdict(Counter)
    for hits in index.values():
        if len({i for i, _ in hits}) > FP_MAX_ITEM_FILES:
            continue
        for n, (i, pos_i) in enumerate(hits):
            for j, pos_j in hits[n + 1:]:
                if i != j:
                    pair = (i, j) if i < j else (j, i)
                    offset = pos_i - pos_j if i < j else pos_j - pos_i
                    offsets[pair][offset] += 1

    out = []
    for (i, j), counter in offsets.items():
        offset, shared = counter.most_common(1)[0]
        if shared < FP_MIN_SHARED:
            continue
        score = similarity(prints[i], prints[j], offset)
        if score >= FP_MIN_SIMILARITY:
            out.append((i, j, score))
    return out
