# music_daemon/launchd.py
"""The daemon part: a macOS LaunchAgent that runs sync yt then sync rekordbox once a day
(at wake if the Mac was asleep at that hour)."""
import os
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path

LABEL = "com.music_daemon.sync"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"


def plist(hour: int, config_path: str, log: Path) -> dict:
    exe = shlex.quote(str(Path(sys.executable).parent / "music_daemon"))
    cfg = shlex.quote(config_path)
    return {
        "Label": LABEL,
        # rekordbox runs even when one download failed (sync yt then exits 1)
        "ProgramArguments": ["/bin/sh", "-c",
                             f"{exe} --config {cfg} sync yt; {exe} --config {cfg} sync rekordbox"],
        "StartCalendarInterval": {"Hour": hour, "Minute": 0},
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},  # ffmpeg
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }


def _launchctl(*args: str, check: bool = True) -> None:
    subprocess.run(["launchctl", *args], check=check, capture_output=True)


def install(hour: int, config_path: str, log: Path) -> Path:
    path = AGENTS_DIR / f"{LABEL}.plist"
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{LABEL}", check=False)  # reinstall: drop the old one
    path.write_bytes(plistlib.dumps(plist(hour, config_path, log)))
    _launchctl("bootstrap", domain, str(path))
    return path


def uninstall() -> Path | None:
    path = AGENTS_DIR / f"{LABEL}.plist"
    _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}", check=False)  # not loaded: fine
    if not path.exists():
        return None
    path.unlink()
    return path
