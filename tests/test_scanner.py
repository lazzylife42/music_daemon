"""Duplicate ranking, same track detection, prune/undo (dj_sync tests 11, 13, 15, 19)."""
import os
import shutil
import subprocess
import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest

from music_daemon.modules import scanner as sc
from music_daemon.utils.audio import AudioFile, encode_fingerprint, read_audio_file
from music_daemon.utils.tags import nfc, normalize, safe_name
from tests.conftest import make_wav

V, D = "V" * 11, "D" * 11
DAY = 86_400 * 10**9


def af(path, bitrate, cutoff):
    return AudioFile(Path(path), V, bitrate, frozenset({"k"}), cutoff)


def af2(path, bitrate, mtime_days):
    return AudioFile(Path(path), D, bitrate, frozenset({"k"}), None, mtime_days * DAY)


def tagged(path, artist="koolartist", title="goodsong", dur=200.0, bitrate=250000, days=100,
           vid=None, size=None, fp=None):
    return AudioFile(Path(path), vid, bitrate, frozenset({title}), None, days * DAY,
                     size if size is not None else abs(hash(str(path))) % 10**6 + 1,
                     normalize(artist), normalize(title), dur, fp)


def test_safe_name():
    assert safe_name("\U0001F3E0 House prime", True) == "House prime"
    assert safe_name("Lover ❤️", True) == "Lover"
    assert safe_name("\U0001F976", True) == "untitled"
    assert safe_name("a/b:c") == "a_b_c"
    assert safe_name("\U0001F3E0 House prime") == "\U0001F3E0 House prime"


def test_cutoff_then_bitrate():
    idx = sc.LibraryIndex([af("/a/big_lowpassed.mp3", 256000, 16000), af("/b/small_fullband.m4a", 128000, 20000)])
    assert idx.by_id[V].path.name == "small_fullband.m4a" and not idx.ambiguous_duplicates()
    idx = sc.LibraryIndex([af("/a/x.mp3", 128000, 16000), af("/b/y.mp3", 128000, 16400)])
    assert len(idx.ambiguous_duplicates()) == 1  # within tolerance and same bitrate: nothing decides
    idx = sc.LibraryIndex([af("/a/x.mp3", 128000, None), af("/b/y.mp3", 256000, 20000)])
    assert idx.by_id[V].path.name == "y.mp3"  # one side not analyzed: bitrate decides


def test_rekordbox_aware_ranking():
    # within 10%: not the bitrate, the oldest wins
    idx = sc.LibraryIndex([af2("/new/a.mp3", 234207, 900), af2("/old/a.mp3", 234198, 100)])
    assert str(idx.by_id[D].path) == "/old/a.mp3" and not idx.ambiguous_duplicates()
    # clear gap: quality wins even against an older or pinned copy
    idx = sc.LibraryIndex([af2("/old/a.mp3", 109000, 100), af2("/new/a.mp3", 231000, 900)], None,
                          frozenset({"/old/a.mp3"}))
    assert str(idx.by_id[D].path) == "/new/a.mp3"
    # pinned beats older
    idx = sc.LibraryIndex([af2("/old/a.mp3", 234000, 100), af2("/new/a.mp3", 234000, 900)], None,
                          frozenset({"/new/a.mp3"}))
    assert str(idx.by_id[D].path) == "/new/a.mp3" and not idx.ambiguous_duplicates()
    # same age, same bitrate, different size: ambiguous
    idx = sc.LibraryIndex([replace(af2("/x/a.mp3", 234000, 100), size=5), replace(af2("/y/a.mp3", 234000, 100), size=6)])
    assert len(idx.ambiguous_duplicates()) == 1
    # same age, same bitrate, same size: identical copies, deterministic pick, not ambiguous
    idx = sc.LibraryIndex([replace(af2("/y/a.mp3", 234000, 100), size=5), replace(af2("/x/a.mp3", 234000, 100), size=5)])
    assert not idx.ambiguous_duplicates() and str(idx.by_id[D].path) == "/x/a.mp3"
    # unicode: NFD on disk vs NFC in the XML still matches
    name = "/lib/caf\u00e9 \u2764\ufe0f/a.mp3"
    idx = sc.LibraryIndex([], None, frozenset({nfc(name)}))
    assert idx.is_pinned(Path(unicodedata.normalize("NFD", name)))


def test_pinned_copy_kept_and_never_moved(lib, make_config):
    old, new = lib / "old pool" / f"Song [{D}].wav", lib / "new" / f"Song [{D}].wav"
    make_wav(old, 8000)
    make_wav(new, 8000)
    os.utime(old, (1_000_000_000, 1_000_000_000))
    os.utime(new, (1_700_000_000, 1_700_000_000))
    cfg = make_config(lib)
    assert sc.run_scan(cfg, frozenset({str(old)}), dry_run=False, prune=True) == 0
    assert old.exists() and not new.exists() and (lib / sc.DUPLICATES_DIR / new.name).exists()
    assert sc.undo_last_prune(dry_run=False) == 1 and new.exists()
    # both referenced: relink needed, nothing moves
    sc.run_scan(cfg, frozenset({str(old), str(new)}), dry_run=False, prune=True)
    assert old.exists() and new.exists()


def test_title_duplicates():
    idx = sc.LibraryIndex([tagged("/old/a.mp3", days=100), tagged("/new/b.mp3", days=900)])
    assert [(a.path.name, b.path.name) for a, b in idx.movable_title_duplicates()] == [("b.mp3", "a.mp3")]
    assert not sc.LibraryIndex([tagged("/a/a.mp3", artist="one"), tagged("/b/b.mp3", artist="two")]).title_duplicates
    assert not sc.LibraryIndex([tagged("/a/a.mp3", dur=200), tagged("/b/b.mp3", dur=215)]).title_duplicates
    assert not sc.LibraryIndex([tagged("/a/a.mp3", artist="Various Artists"),
                                tagged("/b/b.mp3", artist="Various Artists")]).title_duplicates
    assert not sc.LibraryIndex([tagged("/a/a.mp3", title="Intro"), tagged("/b/b.mp3", title="Intro")]).title_duplicates
    idx = sc.LibraryIndex([tagged("/a/a.mp3", bitrate=125000, days=100), tagged("/b/b.mp3", bitrate=320000, days=900)])
    assert [w.path.name for _, w in idx.movable_title_duplicates()] == ["b.mp3"]  # quality beats age
    # a copy with a YouTube ID is never moved (the playlist link would break)
    idx = sc.LibraryIndex([tagged("/a/a.mp3", days=100, vid="I" * 11), tagged("/b/b.mp3", days=900),
                           tagged("/c/c.mp3", days=950, vid="J" * 11)])
    assert len(idx.title_duplicates) == 2
    assert [lo.path.name for lo, _ in idx.movable_title_duplicates()] == ["b.mp3"]
    # referenced in Rekordbox: never moved; identical size and age: nothing decides
    idx = sc.LibraryIndex([tagged("/a/a.mp3", days=100), tagged("/b/b.mp3", days=900)], None, frozenset({"/b/b.mp3"}))
    assert [(lo.path.name, w.path.name) for lo, w in idx.movable_title_duplicates()] == [("a.mp3", "b.mp3")]
    idx = sc.LibraryIndex([tagged("/a/a.mp3", bitrate=125000), tagged("/b/b.mp3", bitrate=320000)], None,
                          frozenset({"/a/a.mp3"}))
    assert len(idx.title_duplicates) == 1 and not idx.movable_title_duplicates()
    idx = sc.LibraryIndex([tagged("/a/a.mp3", days=100, size=7), tagged("/b/b.mp3", days=100, size=8)])
    assert idx.title_duplicates and not idx.movable_title_duplicates()


# Synthetic prints: a random song, the same song with a few flipped bits (another encode,
# shifted by 3 items), and an unrelated song.
def _prints():
    import random
    rng = random.Random(7)
    song = tuple(rng.getrandbits(32) for _ in range(900))
    encode = tuple(x ^ (1 << rng.randrange(32)) if rng.random() < 0.3 else x for x in song[3:])
    other = tuple(rng.getrandbits(32) for _ in range(900))
    return song, encode, other


def test_fingerprint_finds_untagged_copies():
    song, encode, other = _prints()
    idx = sc.LibraryIndex([
        tagged("/a/rip.wav", artist="", title="x1", days=100, fp=song),
        tagged("/b/track01.mp3", artist="", title="x2", days=900, bitrate=128000, fp=encode),
        tagged("/c/other.mp3", artist="", title="x3", fp=other),
    ])
    assert [(lo.path.name, w.path.name) for lo, w in idx.movable_audio_duplicates()] == [("track01.mp3", "rip.wav")]
    assert not idx.title_duplicates


def test_fingerprint_splits_same_tags_other_audio():
    song, encode, other = _prints()
    idx = sc.LibraryIndex([tagged("/a/a.mp3", days=100, fp=song), tagged("/b/b.mp3", days=900, fp=other)])
    assert not idx.title_duplicates and len(idx.other_versions) == 1
    idx = sc.LibraryIndex([tagged("/a/a.mp3", days=100, fp=song), tagged("/b/b.mp3", days=900, fp=encode)])
    assert len(idx.title_duplicates) == 1 and not idx.audio_duplicates  # found once, by title


def test_fingerprint_needs_same_variant_words_to_move():
    song, encode, _ = _prints()
    idx = sc.LibraryIndex([
        tagged("/a/a.wav", artist="", title=normalize("Ease Back Boi [Precise Master]"), days=100, fp=song),
        tagged("/b/b.wav", artist="", title=normalize("Ease Back Boi _MIX_"), days=900, fp=encode),
    ])
    assert len(idx.audio_duplicates) == 1 and not idx.movable_audio_duplicates()  # reported, not moved


def test_fingerprint_duplicates_are_pruned_and_undone(lib, make_config):
    song, encode, _ = _prints()
    keep, lose = lib / "old" / "Rip.wav", lib / "new" / "Track01.wav"
    for f in (keep, lose):
        make_wav(f, 8000)
    idx = sc.LibraryIndex([tagged(keep, artist="", title="a", days=100, fp=song),
                           tagged(lose, artist="", title="b", days=900, fp=encode)])
    assert sc.prune_duplicates(idx, lib, "run1") == 1
    assert keep.exists() and not lose.exists()
    assert sc.undo_last_prune(False) == 1 and lose.exists()


def test_prune_and_undo_title_duplicates(lib):
    keep, lose, other = lib / "old" / "Good.wav", lib / "new" / "Good.wav", lib / "x" / "Other.wav"
    for f in (keep, lose, other):
        make_wav(f, 8000)
    idx = sc.LibraryIndex([tagged(keep, days=100, size=1), tagged(lose, days=900, size=2),
                           tagged(other, title="other song")])
    assert sc.prune_duplicates(idx, lib, "run1") == 1
    assert keep.exists() and other.exists() and not lose.exists()
    assert (lib / sc.DUPLICATES_DIR / "Good.wav").exists()
    assert sc.undo_last_prune(False) == 1 and lose.exists()


def test_scan_cache_invalidates_changed_file(lib):
    wav = lib / "a.wav"
    make_wav(wav, 8000)
    sc.scan_library(lib)
    from music_daemon import db
    db.File.update(cutoff_hz=20000, fingerprint=encode_fingerprint([1, 2])).execute()
    assert sc.scan_library(lib)[0].cutoff_hz == 20000  # unchanged: cache used
    make_wav(wav, 11025)
    sc.scan_library(lib)
    row = db.File.get()
    assert row.cutoff_hz is None and row.fingerprint is None
    wav.unlink()
    sc.scan_library(lib)
    assert db.File.select().count() == 0


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
def test_tags_and_duration_are_read(tmp_path):
    wav = tmp_path / "src.wav"
    make_wav(wav, 22050, tenths=20)
    out = tmp_path / "Tagged.mp3"
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-metadata", "artist=Kool Artist",
                        "-metadata", "title=Good Song (Dub)", "-c:a", "libmp3lame", "-b:a", "128k", str(out)],
                       capture_output=True)
    if r.returncode != 0:
        pytest.skip("ffmpeg without libmp3lame")
    f = read_audio_file(out)
    assert f.artist_key == "koolartist" and f.tag_title_key == "goodsongdub"
    assert 1.5 < f.duration < 2.5


def test_review_candidates():
    files = [
        replace(af("/a/Midnight Express.wav", 128000, None), video_id=None,
                title_keys=frozenset({normalize("Midnight Express")})),
        replace(af("/a/Midnight Express (VIP).wav", 128000, None), video_id=None,
                title_keys=frozenset({normalize("Midnight Express (VIP)")})),
        replace(af("/a/Kool Artist - Good Song.mp3", 128000, None), video_id=None,
                title_keys=frozenset({normalize("Kool Artist - Good Song")})),
        replace(af("/a/Other.mp3", 128000, None), video_id=None, title_keys=frozenset({"other"})),
    ]
    idx = sc.LibraryIndex(files)
    found = idx.candidates("Midnight Expresss")
    assert [f.path.name for _, f, _ in found] == ["Midnight Express.wav", "Midnight Express (VIP).wav"]
    assert [other for _, _, other in found] == [False, True]  # the VIP is flagged, still shown
    assert idx.candidates("Good Song", "Kool Artist")[0][1].path.name == "Kool Artist - Good Song.mp3"
    assert idx.candidates("Completely Unrelated") == []
    assert idx.candidates("Good Song (feat. Somebody Else)")[0][1].path.name == "Kool Artist - Good Song.mp3"
    assert idx.candidates("Other (Original Mix)")[0][1].path.name == "Other.mp3"
