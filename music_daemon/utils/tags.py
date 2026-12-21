# music_daemon/utils/tags.py
"""Pure text helpers shared by the scanner and the Rekordbox import (no I/O)."""
import re
import unicodedata

ORIGINAL_MIX_RE = re.compile(r"\s*[(\[]\s*original(?:\s+mix)?\s*[)\]]", re.IGNORECASE)
FEATURING_RE = re.compile(r"\s*[(\[]?\s*\b(?:feat|ft|featuring)\b\.?\s.*$", re.IGNORECASE)


def normalize(text: str) -> str:
    """Lowercase ASCII letters and digits only (same rule as dj_sync.normalize)."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", text.lower())


def strip_original_mix(title: str) -> str:
    """'Track (Original Mix)' and 'Track' are the same song."""
    return ORIGINAL_MIX_RE.sub("", title).strip()


def _has_non_latin_letters(text: str) -> bool:
    """True when normalize would drop letters, not just accents (Cyrillic, kana...)."""
    stripped = "".join(c for c in unicodedata.normalize("NFKD", text).casefold()
                       if not unicodedata.combining(c))
    return any(c.isalpha() and not c.isascii() for c in stripped)


def _key(text: str) -> str:
    # Latin text keeps the dj_sync key; other scripts keep their letters (NFKC keeps kana whole)
    if _has_non_latin_letters(text):
        return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", text).casefold())
    return normalize(text)


def strip_featuring(title: str) -> str:
    """'Song (feat. X)' -> 'Song', when something is left before the featuring."""
    return FEATURING_RE.sub("", title).strip() or title


def song_key(artist: str, title: str) -> tuple[str, str]:
    """(artist_key, title_key) identifying a Song."""
    return _key(artist), _key(strip_original_mix(title))


# --------------------------------------------------------------------------- #
# Ported from dj_sync (file names, title matching)
# --------------------------------------------------------------------------- #
ID_IN_NAME = re.compile(r"\[([\w-]{11})\]$")
ID_IN_TEXT = re.compile(r"(?:v=|youtu\.be/|/vi/)([\w-]{11})")
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF⌀-⏿☀-➿⬀-⯿️‍⃣]")
# shown in review when a suggested file is another variant than the wanted title
VARIANT_WORDS = (
    "remix", "edit", "mix", "dub", "vip", "version", "live", "instrumental", "acapella", "radio",
    "extended", "remaster", "bootleg", "rework", "demo", "cover", "flip", "reprise", "club",
)


def nfc(path) -> str:
    """Paths compared as NFC: macOS file names are NFD, the Rekordbox XML is NFC."""
    return unicodedata.normalize("NFC", str(path))


def safe_name(name: str, strip_emoji: bool = False) -> str:
    if strip_emoji:
        name = EMOJI_RE.sub("", name)
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name or "untitled"


HEX_DUMP_RE = re.compile(r"^[0-9A-Fa-f]{8}_")  # names from an old USB key dump
NAME_JUNK_RE = re.compile(r"\s*(?:my-free-mp3s\.com|4clubbers\.pl)\s*|\s*\(\d\)$", re.IGNORECASE)


def clean_stem(stem: str) -> str:
    """File name without the dump prefix, download site tags and ' (1)' copies."""
    return re.sub(r"\s+", " ", NAME_JUNK_RE.sub(" ", HEX_DUMP_RE.sub("", stem))).strip()


def words(text: str) -> set[str]:
    """Lowercase words of a raw name ('Vladimir Dubyshkin' has no 'dub' in it)."""
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def variant_words(text: str) -> frozenset[str]:
    """Which variant words (remix, edit, vip...) a raw title carries, as whole words."""
    found = words(text)
    return frozenset(w for w in VARIANT_WORDS if found & {w, w + "s", w + "ed"})


def first_line(text: str, limit: int = 200) -> str:
    lines = text.strip().splitlines()
    return (lines[0] if lines else "")[:limit]
