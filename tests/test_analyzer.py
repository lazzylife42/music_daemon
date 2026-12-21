"""Spectral cutoff and fingerprint analysis (dj_sync tests 14 and 15, plus fpcalc)."""
import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from music_daemon import db
from music_daemon.modules import analyzer as an
from music_daemon.modules import scanner as sc
from music_daemon.utils.audio import decode_fingerprint, pair_similarity
from tests.conftest import make_wav, q

np = pytest.importorskip("numpy")
FFMPEG = shutil.which("ffmpeg")
HAS_LAME = bool(FFMPEG) and "libmp3lame" in subprocess.run(
    [FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg missing")


@pytest.fixture
def no_fpcalc(monkeypatch):
    """Cutoff only: the flow below is about the spectral analysis."""
    real_which = shutil.which
    monkeypatch.setattr(an.shutil, "which", lambda name: None if name == "fpcalc" else real_which(name))


@needs_ffmpeg
def test_analyze_flow_with_fake_estimator(lib, make_config, monkeypatch, no_fpcalc):
    C = "C" * 11
    hi, lo = lib / "hi" / f"Song [{C}].wav", lib / "lo" / f"Song [{C}].wav"
    make_wav(hi, 8000)  # container bitrate 128k but full band
    make_wav(lo, 16000)  # container bitrate 256k but low passed
    cfg = make_config(lib)
    by_folder = {"hi": 20000, "lo": 16000}
    monkeypatch.setattr(an, "estimate_cutoff_hz", lambda path, ffmpeg: by_folder[Path(path).parent.name])

    assert an.analyze(cfg, dry_run=True) == 0
    assert q("SELECT COUNT(*) FROM files WHERE cutoff_hz IS NOT NULL")[0][0] == 0
    assert an.analyze(cfg, dry_run=False) == 0
    assert dict(q("SELECT path, cutoff_hz FROM files")) == {str(hi): 20000, str(lo): 16000}

    calls = []
    monkeypatch.setattr(an, "estimate_cutoff_hz", lambda path, ffmpeg: calls.append(path) or 0)
    assert an.analyze(cfg, dry_run=False) == 0 and calls == []  # already analyzed

    # prune keeps the full band copy although the other one has the higher container bitrate
    assert sc.run_scan(cfg, frozenset(), dry_run=False, prune=True) == 0
    assert hi.exists() and not lo.exists() and (lib / sc.DUPLICATES_DIR / lo.name).exists()
    assert sc.undo_last_prune(False) == 1 and lo.exists()

    # an analysis that fails is recorded as 0 and not retried forever
    def boom(path, ffmpeg):
        raise RuntimeError("boom")

    monkeypatch.setattr(an, "estimate_cutoff_hz", boom)
    make_wav(lo, 12000)
    assert an.analyze(cfg, dry_run=False) == 0
    assert q("SELECT cutoff_hz FROM files WHERE path = ?", str(lo))[0][0] == 0


def test_nothing_to_analyze_with(lib, make_config, monkeypatch):
    monkeypatch.setattr(an.shutil, "which", lambda name: None)
    assert an.analyze(make_config(lib), dry_run=False) == 2


def _programme(rng, sr, seconds=70):
    n = sr * seconds
    spec = np.fft.rfft(rng.standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1 / sr)
    spec[1:] /= np.sqrt(freqs[1:] / 100.0).clip(1)
    spec /= np.sqrt(1 + (freqs / 12000.0) ** 4)
    sig = np.fft.irfft(spec, n) * (0.6 + 0.4 * np.sin(2 * np.pi * 0.5 * np.arange(n) / sr))
    return (sig / np.abs(sig).max() * 0.7).astype(np.float32)


def _write_stereo(path: Path, seed: int, sr: int = 44100) -> None:
    rng = np.random.default_rng(seed)
    pcm = (np.stack([_programme(rng, sr), _programme(rng, sr)], axis=1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _encode(src: Path, dest: Path, *args: str) -> None:
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(src), *args, str(dest)], check=True)


@pytest.mark.skipif(not HAS_LAME, reason="ffmpeg with libmp3lame missing")
def test_real_estimator_follows_encode_quality(tmp_path):
    src = tmp_path / "src.wav"
    _write_stereo(src, seed=7)
    found = {}
    for label, ext, args in [
        ("flac", "flac", ["-c:a", "flac"]),
        ("mp3_320", "mp3", ["-c:a", "libmp3lame", "-b:a", "320k"]),
        ("mp3_192", "mp3", ["-c:a", "libmp3lame", "-b:a", "192k"]),
        ("mp3_128", "mp3", ["-c:a", "libmp3lame", "-b:a", "128k"]),
    ]:
        out = tmp_path / f"{label}.{ext}"
        _encode(src, out, *args)
        found[label] = an.estimate_cutoff_hz(out, FFMPEG)
    assert found["flac"] >= 21500, found
    assert found["mp3_320"] >= 19800, found
    assert 18000 <= found["mp3_192"] <= 19500, found
    assert 16000 <= found["mp3_128"] <= 17500, found
    assert found["mp3_128"] < found["mp3_192"] < found["mp3_320"] < found["flac"], found


@pytest.mark.skipif(not (HAS_LAME and shutil.which("fpcalc")), reason="fpcalc or libmp3lame missing")
def test_real_fingerprints_match_encodes_not_other_audio(lib, make_config):
    src, other_src = lib / "src.wav", lib / "other.wav"
    _write_stereo(src, seed=7)
    _write_stereo(other_src, seed=8)
    _encode(src, lib / "same.mp3", "-c:a", "libmp3lame", "-b:a", "128k")
    _encode(other_src, lib / "other.mp3", "-c:a", "libmp3lame", "-b:a", "128k")
    other_src.unlink()
    assert an.analyze(make_config(lib), dry_run=False) == 0
    prints = {Path(r.path).name: decode_fingerprint(r.fingerprint) for r in db.File.select()}
    assert all(prints.values()), prints.keys()
    assert pair_similarity(prints["src.wav"], prints["same.mp3"]) >= 0.85
    assert pair_similarity(prints["src.wav"], prints["other.mp3"]) < 0.85
