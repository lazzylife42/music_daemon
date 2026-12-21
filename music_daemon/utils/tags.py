# music_daemon/utils/tags.py
"""Pure text helpers shared by the scanner and the Rekordbox import (no I/O)."""
import re
import unicodedata

ORIGINAL_MIX_RE = re.compile(r"\s*[(\[]\s*original(?:\s+mix)?\s*[)\]]", re.IGNORECASE)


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


def song_key(artist: str, title: str) -> tuple[str, str]:
    """(artist_key, title_key) identifying a Song."""
    return _key(artist), _key(strip_original_mix(title))


# --------------------------------------------------------------------------- #
# Ported from dj_sync (file names, title matching)
# --------------------------------------------------------------------------- #
ID_IN_NAME = re.compile(r"\[([\w-]{11})\]$")
ID_IN_TEXT = re.compile(r"(?:v=|youtu\.be/|/vi/)([\w-]{11})")
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF⌀-⏿☀-➿⬀-⯿️‍⃣]")
FUZZY_MIN_LEN = 5  # shorter normalized titles are never matched approximately
# a title carrying one of these (remix, edit, vip...) only matches a title carrying the same ones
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


def variant_signature(key: str) -> frozenset[str]:
    """Which variant words (remix, edit, vip...) a normalized title contains."""
    return frozenset(w for w in VARIANT_WORDS if w in key)


def drop_featuring(key: str) -> str:
    """Cut a normalized title at 'feat' (feat., featuring) when enough title is left before it."""
    head = key.split("feat", 1)[0]
    return head if len(head) >= FUZZY_MIN_LEN else key


def first_line(text: str, limit: int = 200) -> str:
    lines = text.strip().splitlines()
    return (lines[0] if lines else "")[:limit]
