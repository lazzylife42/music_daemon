# music_daemon/modules/analyzer.py
"""Real quality (spectral cutoff, numpy + ffmpeg) and audio fingerprint (chromaprint fpcalc)."""
import json
import logging
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from music_daemon import db
from music_daemon.modules.scanner import scan_library
from music_daemon.utils.audio import encode_fingerprint
from music_daemon.utils.tags import first_line

logger = logging.getLogger(__name__)

MIN_CUTOFF_DROP_DB = 15  # smaller high frequency drops are not a low pass
ANALYSIS_FLOOR_DB = 70  # dynamic range considered when looking for the cliff
ANALYSIS_SAMPLE_RATE = 44100
ANALYSIS_SECONDS = 30
FINGERPRINT_SECONDS = 120
CUTOFF_CLASSES = (
    ("up to 17.5 kHz (about the 128 kb/s class)", 1, 17500),
    ("17.5 to 19.2 kHz (about the 160-192 kb/s class)", 17500, 19200),
    ("19.2 to 20.8 kHz (about 256 kb/s and above)", 19200, 20800),
    ("above 20.8 kHz (no low pass found)", 20800, 10**6),
)


def cutoff_from_samples(samples, sample_rate: int, n_fft: int = 4096) -> int | None:
    """Frequency (Hz) of the steepest high frequency drop, or the top of the band if none.

    Lossy encoders low pass the signal, and where the spectrum falls off a cliff tells the
    quality class of the encode (roughly 16 kHz is the 128 kb/s class, 19-20 kHz is 192 kb/s
    and above). Only meaningful to compare copies of the same track.
    """
    import numpy as np

    n_frames = samples.size // n_fft
    if n_frames < 8:
        return None
    frames = samples[: n_frames * n_fft].reshape(n_frames, n_fft)
    spectrum = np.abs(np.fft.rfft(frames * np.hanning(n_fft).astype(np.float32), axis=1)) ** 2
    energy = spectrum.sum(axis=1)
    keep = energy > energy.max() * 1e-4  # ignore near silent frames
    if keep.sum() < 8:
        return None
    level = 10 * np.log10(spectrum[keep].mean(axis=0) + 1e-20)
    freqs = np.fft.rfftfreq(n_fft, 1 / sample_rate)
    # Clip at a floor relative to the mid band: below it we only see numerical noise of
    # an already empty band, which would produce fake "cliffs".
    reference = level[(freqs >= 1000) & (freqs <= 5000)].mean()
    level = np.maximum(level, reference - ANALYSIS_FLOOR_DB)
    band = 500  # Hz, window on each side of the candidate cutoff
    best_drop, best_freq = 0.0, None
    for f in range(8000, int(sample_rate / 2) - band, 100):
        below = level[(freqs >= f - band) & (freqs < f)].mean()
        above = level[(freqs >= f) & (freqs < f + band)].mean()
        drop = below - above
        if drop > best_drop:
            best_drop, best_freq = drop, f
    if best_freq is None or best_drop < MIN_CUTOFF_DROP_DB:
        return int(sample_rate / 2)  # no low pass found: full band
    return int(best_freq)


def estimate_cutoff_hz(path: Path, ffmpeg: str) -> int | None:
    """Decode 30 s (from 45 s in, else from the start) and measure the spectral cutoff."""
    import numpy as np

    for start in (45, 0):
        cmd = [
            ffmpeg, "-v", "error", "-ss", str(start), "-t", str(ANALYSIS_SECONDS), "-i", str(path),
            "-vn", "-ac", "1", "-ar", str(ANALYSIS_SAMPLE_RATE), "-f", "f32le", "pipe:1",
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=180, check=False)
        if proc.returncode != 0:
            raise RuntimeError(first_line(proc.stderr.decode("utf-8", "replace"))
                               or f"ffmpeg exit {proc.returncode}")
        samples = np.frombuffer(proc.stdout, dtype=np.float32)
        if samples.size >= ANALYSIS_SAMPLE_RATE * 5:
            return cutoff_from_samples(samples, ANALYSIS_SAMPLE_RATE)
    return None


def fingerprint_file(path: Path, fpcalc: str) -> list[int]:
    """Raw chromaprint items of the first FINGERPRINT_SECONDS."""
    cmd = [fpcalc, "-raw", "-json", "-length", str(FINGERPRINT_SECONDS), str(path)]
    proc = subprocess.run(cmd, capture_output=True, timeout=180, check=False)
    if proc.returncode != 0:
        raise RuntimeError(first_line(proc.stderr.decode("utf-8", "replace"))
                           or f"fpcalc exit {proc.returncode}")
    items = json.loads(proc.stdout).get("fingerprint") or []
    if not items:
        raise RuntimeError("fpcalc returned an empty fingerprint")
    return [int(x) & 0xFFFFFFFF for x in items]


def _analyze_one(path: Path, ffmpeg: str | None, fpcalc: str | None) -> tuple[int | None, str | None]:
    """(cutoff, fingerprint) to store; None means not asked. Failures become 0 / "" (no retry)."""
    cutoff = fingerprint = None
    if ffmpeg:
        try:
            cutoff = estimate_cutoff_hz(path, ffmpeg) or 0
        except Exception as exc:
            logger.warning("analysis failed for %s: %s", path, first_line(str(exc)))
            cutoff = 0
    if fpcalc:
        try:
            fingerprint = encode_fingerprint(fingerprint_file(path, fpcalc))
        except Exception as exc:
            logger.warning("fingerprint failed for %s: %s", path, first_line(str(exc)))
            fingerprint = ""
    return cutoff, fingerprint


def _tools() -> tuple[str | None, str | None]:
    """ffmpeg (with numpy) for the cutoff, fpcalc for the fingerprint: each optional, not both."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        logger.warning("ffmpeg not found in PATH (brew install ffmpeg): no spectral analysis")
    else:
        try:
            import numpy  # noqa: F401
        except ImportError:
            logger.warning("numpy is missing (pip install -e '.[analyze]'): no spectral analysis")
            ffmpeg = None
    fpcalc = shutil.which("fpcalc")
    if fpcalc is None:
        logger.warning("fpcalc not found in PATH (brew install chromaprint): no fingerprint")
    return ffmpeg, fpcalc


def analyze(config: dict, dry_run: bool) -> int:
    """Measure what is missing for every file. Exit code: 0 ok, 2 no tool available."""
    ffmpeg, fpcalc = _tools()
    if not ffmpeg and not fpcalc:
        logger.error("Nothing to analyze with: install ffmpeg + numpy and/or chromaprint")
        return 2

    library_dir = Path(config["library"]["path"])
    logger.info("Scanning %s", library_dir)
    files = scan_library(library_dir)
    rows = db.File.select(db.File.path, db.File.cutoff_hz, db.File.fingerprint).order_by(db.File.path)
    todo = {
        r.path: (ffmpeg if r.cutoff_hz is None else None, fpcalc if r.fingerprint is None else None)
        for r in rows
    }
    todo = {p: tools for p, tools in todo.items() if any(tools)}
    logger.info("%d audio file(s), %d to analyze", len(files), len(todo))
    if dry_run or not todo:
        return 0

    workers = max(2, min(4, os.cpu_count() or 2))
    done = failed = 0
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="A") as pool:
        futures = {pool.submit(_analyze_one, Path(p), *tools): p for p, tools in todo.items()}
        for fut in as_completed(futures):
            path = futures[fut]
            cutoff, fingerprint = fut.result()  # _analyze_one never raises
            values = {}
            if cutoff is not None:
                values[db.File.cutoff_hz] = cutoff
            if fingerprint is not None:
                values[db.File.fingerprint] = fingerprint
            failed += cutoff == 0 or fingerprint == ""
            db.File.update(values).where(db.File.path == path).execute()  # one commit per file
            done += 1
            if done % 25 == 0:
                logger.info("analyzed %d/%d", done, len(todo))
    logger.info("Analysis done: %d file(s), %d without full result (see log file)", done, failed)
    for label, low, high in CUTOFF_CLASSES:
        count = db.File.select().where((db.File.cutoff_hz >= low) & (db.File.cutoff_hz < high)).count()
        logger.info("  %5d file(s) with a cutoff %s", count, label)
    printed = db.File.select().where(db.File.fingerprint.is_null(False) & (db.File.fingerprint != "")).count()
    logger.info("  %5d file(s) fingerprinted", printed)
    return 0
