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
