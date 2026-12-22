"""Shared fixtures: a temporary library with its database, a fake YouTube, synthetic audio."""
import logging
import wave
from pathlib import Path

import pytest
import yaml
import yt_dlp

from music_daemon import db
from music_daemon.config import load_config
from music_daemon.modules import downloader as dl
from music_daemon.modules.scanner import TRACKS_DIR

URL = "https://music.youtube.com/playlist?list=PLtest1"
A, L, N, M, B, U, F, W, D_ID = (c * 11 for c in "ALNMBUFWD")


def make_wav(path: Path, rate: int, tenths: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * (rate * tenths // 10))


@pytest.fixture(autouse=True)
def fake_keychain(monkeypatch):
    """Tests never read nor write the real keychain."""
    from music_daemon import keychain
    store: dict[str, str] = {}
    monkeypatch.setattr(keychain, "get", store.get)
    monkeypatch.setattr(keychain, "put", store.__setitem__)
    monkeypatch.setattr(keychain, "delete", lambda service: store.pop(service, None))
    return store


@pytest.fixture(autouse=True)
def _reset_logging():
    """CLI tests attach handlers to captured streams that pytest closes afterwards."""
    yield
    logger = logging.getLogger("music_daemon")
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)
    logger.propagate = True


@pytest.fixture
def lib(tmp_path):
    """Empty library folder with its database open."""
    library = tmp_path / "lib"
    library.mkdir()
    db.init_db(library / db.DB_NAME)
    yield library
    db.close_db()


@pytest.fixture
def make_config(tmp_path):
    """Write a YAML config and load it through the real validation."""
    def make(library: Path, **sections) -> dict:
        raw = {"library": {"path": str(library)}, **sections}
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        return load_config(str(path))
    return make


class FakeYouTube:
    """Replaces fetch_playlist and download_one: entries are set by the test."""

    def __init__(self) -> None:
        self.entries = [dl.Entry(A, "Song A", "chanA", 200), dl.Entry(L, "Legacy Track", "chanL", 180),
                        dl.Entry(N, "New Song", "chanN", 210)]
        self.downloads: list[str] = []

    def fetch(self, source, config):
        return dl.Playlist("PLtest1", source.name or "House \U0001F3E0 Set", source.url, list(self.entries))

    def download(self, video_id, title, config):
        self.downloads.append(video_id)
        if video_id in (U, W):
            raise yt_dlp.utils.DownloadError(f"ERROR: [youtube] {U}: Video unavailable")
        if video_id == F:
            raise RuntimeError("HTTP Error 500")
        path = Path(config["library"]["path"]) / TRACKS_DIR / f"{title} [{video_id}].wav"
        make_wav(path, 22050)
        return dl.Downloaded(video_id, path, title, "chan", 123, 129.5, "mp4a.40.2", "140")


@pytest.fixture
def youtube(monkeypatch):
    fake = FakeYouTube()
    monkeypatch.setattr(dl, "fetch_playlist", fake.fetch)
    monkeypatch.setattr(dl, "download_one", fake.download)
    return fake


def q(sql: str, *params) -> list[tuple]:
    return db.database.execute_sql(sql, params).fetchall()