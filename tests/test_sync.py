"""YouTube sync flow with a fake YouTube (ported from dj_sync tests 1-9)."""
import pytest
import yt_dlp

from music_daemon.modules import downloader as dl
from music_daemon.modules import scanner
from tests.conftest import A, B, F, L, M, N, U, URL, W, make_wav, q


def sync(config, dry_run=False, prune=False, retry=False, pinned=frozenset()):
    return dl.sync(config, pinned, [], dry_run, prune, retry)


@pytest.fixture
def library(lib):
    make_wav(lib / "old" / f"Song A [{A}].wav", 8000)
    make_wav(lib / "old2" / f"Song A [{A}].wav", 16000)  # same id, better quality
    make_wav(lib / "old" / "Legacy Track.wav", 8000)  # no id, matched by title
    make_wav(lib / "x" / f"Tie [{B}].wav", 8000)  # same id, same bitrate
    make_wav(lib / "y" / f"Tie [{B}].wav", 8000, tenths=2)  # same bitrate, different size
    return lib


def test_full_sync_scenario(library, make_config, youtube):
    lib = library
    cfg0 = make_config(lib, sync={"playlists": [URL]})
    cfg1 = make_config(lib, sync={"playlists": [URL], "keep_priority": ["y"]})

    # 1. dry run leaves tracks/playlists untouched
    assert sync(cfg0, dry_run=True) == 0
    assert q("SELECT COUNT(*) FROM tracks")[0][0] == 0
    assert q("SELECT COUNT(*) FROM playlists")[0][0] == 0
    assert youtube.downloads == []

    # 2. real run: only N is downloaded, with its real source stream recorded
    assert sync(cfg0) == 0
    assert youtube.downloads == [N]
    rows = {r[0]: r for r in q("SELECT video_id, status, origin, path FROM tracks")}
    assert rows[A][1] == "ok" and "old2" in rows[A][3]
    assert rows[L][1] == "ok" and "Legacy" in rows[L][3]
    assert rows[N][2] == "download"
    assert q("SELECT source_abr, source_codec, source_format FROM tracks WHERE video_id = ?", N) == [
        (129.5, "mp4a.40.2", "140")]
    assert q("SELECT source_abr FROM tracks WHERE video_id = ?", A)[0][0] is None  # library file
    m3u = lib / scanner.PLAYLISTS_DIR / "House \U0001F3E0 Set.m3u8"
    assert m3u.exists()

    # 3. idempotent
    youtube.downloads.clear()
    assert sync(cfg0) == 0 and youtube.downloads == []

    # 4. N removed upstream, M added: N stays in the m3u8, flagged removed
    youtube.entries = [dl.Entry(A, "Song A"), dl.Entry(L, "Legacy Track"), dl.Entry(M, "Another One")]
    assert sync(cfg0) == 0 and youtube.downloads == [M]
    removed = dict(q("SELECT video_id, removed_at FROM playlist_tracks"))
    assert removed[N] is not None and removed[M] is None
    paths = [p for p in m3u.read_text().splitlines() if not p.startswith("#")]
    assert len(paths) == 4 and "New Song" in paths[-1]

    # 5. ambiguous duplicates: prune refuses without keep_priority, nothing moves
    assert sync(cfg0, prune=True) == 2
    assert sync(cfg0, prune=True, dry_run=True) == 2
    assert (lib / "x" / f"Tie [{B}].wav").exists() and (lib / "old" / f"Song A [{A}].wav").exists()
    assert q("SELECT COUNT(*) FROM moves")[0][0] == 0

    # 6. keep_priority decides the tie, journal records every move
    assert sync(cfg1, prune=True) == 0
    assert not (lib / "x" / f"Tie [{B}].wav").exists() and (lib / "y" / f"Tie [{B}].wav").exists()
    assert not (lib / "old" / f"Song A [{A}].wav").exists() and (lib / "old2" / f"Song A [{A}].wav").exists()
    assert (lib / scanner.DUPLICATES_DIR / f"Tie [{B}].wav").exists()
    journal = q("SELECT src, undone_at FROM moves ORDER BY id")
    assert len(journal) == 2 and all(r[1] is None for r in journal)
    assert q("SELECT path FROM tracks WHERE video_id = ?", B)[0][0].endswith(f"y/Tie [{B}].wav")

    # 7. undo (dry-run first), everything goes back where it was
    assert scanner.undo_last_prune(dry_run=True) == 2
    assert not (lib / "x" / f"Tie [{B}].wav").exists()
    assert scanner.undo_last_prune(dry_run=False) == 2
    assert (lib / "x" / f"Tie [{B}].wav").exists() and (lib / "old" / f"Song A [{A}].wav").exists()
    assert not list((lib / scanner.DUPLICATES_DIR).iterdir())
    assert all(r[0] is not None for r in q("SELECT undone_at FROM moves"))
    assert scanner.undo_last_prune(dry_run=False) == 0  # nothing left to undo, no crash

    # 8. unavailable vs failed: unavailable is skipped at once, failed after 3 attempts
    youtube.entries += [dl.Entry(U, ""), dl.Entry(F, "")]
    youtube.downloads.clear()
    assert sync(cfg0) == 1  # F failed
    assert set(youtube.downloads) == {U, F}
    st = {r[0]: (r[1], r[2]) for r in q("SELECT video_id, status, attempts FROM tracks")}
    assert st[U] == ("unavailable", 1) and st[F] == ("failed", 1)
    for _ in range(2):
        youtube.downloads.clear()
        sync(cfg0)
        assert youtube.downloads == [F]  # U skipped, F retried
    assert q("SELECT attempts FROM tracks WHERE video_id = ?", F)[0][0] == 3
    youtube.downloads.clear()
    assert sync(cfg0) == 0 and youtube.downloads == []  # F now blocked too
    assert sync(cfg0, retry=True, dry_run=True) == 0 and youtube.downloads == []
    assert q("SELECT status FROM tracks WHERE video_id = ?", F)[0][0] == "failed"  # dry run did not reset
    sync(cfg0, retry=True)
    assert set(youtube.downloads) == {U, F}
    assert q("SELECT attempts FROM tracks WHERE video_id = ?", F)[0][0] == 1


def test_music_youtube_fallback(lib, make_config, monkeypatch):
    cfg = make_config(lib)
    calls = []

    def fake_from(host, vid, title, config):
        calls.append(host)
        if host == "www.youtube.com":
            raise yt_dlp.utils.DownloadError("ERROR: Video unavailable")
        return dl.Downloaded(vid, lib / "x.wav", title, None, None)

    monkeypatch.setattr(dl, "download_from", fake_from)
    assert dl.download_one("ZZZZZZZZZZZ", "t", cfg).video_id == "ZZZZZZZZZZZ"
    assert calls == ["www.youtube.com", "music.youtube.com"]


def test_other_errors_do_not_fall_back(lib, make_config, monkeypatch):
    cfg = make_config(lib)
    calls = []

    def fake_from(host, vid, title, config):
        calls.append(host)
        raise yt_dlp.utils.DownloadError("ERROR: HTTP Error 403")

    monkeypatch.setattr(dl, "download_from", fake_from)
    with pytest.raises(yt_dlp.utils.DownloadError):
        dl.download_one("ZZZZZZZZZZZ", "t", cfg)
    assert calls == ["www.youtube.com"]


def test_no_source_refuses(lib, make_config):
    assert sync(make_config(lib)) == 2


def test_unavailable_goes_to_the_list_never_to_a_similar_file(lib, make_config, youtube):
    make_wav(lib / "old" / "Midnight Express.wav", 8000)
    youtube.entries = [dl.Entry(U, "Midnight Expresss", "chanU", 200)]
    cfg = make_config(lib, sync={"playlists": [URL]})
    assert sync(cfg) == 0 and youtube.downloads == [U]
    assert q("SELECT status, origin, path FROM tracks WHERE video_id = ?", U) == [("unavailable", None, None)]
    youtube.downloads.clear()
    assert sync(cfg) == 0 and youtube.downloads == []  # not retried


def test_old_fuzzy_links_go_back_to_the_list(lib, make_config, youtube):
    from music_daemon import db
    make_wav(lib / "old" / "Midnight Express.wav", 8000)
    db.YtTrack.create(video_id=U, title="Midnight Expresss", status="ok", origin="fuzzy",
                      path=str(lib / "old" / "Midnight Express.wav"), first_seen="2025-01-01")
    youtube.entries = [dl.Entry(U, "Midnight Expresss")]
    cfg = make_config(lib, sync={"playlists": [URL]})
    assert sync(cfg, dry_run=True) == 0
    assert q("SELECT origin FROM tracks WHERE video_id = ?", U) == [("fuzzy",)]  # dry run: untouched
    assert sync(cfg) == 0 and youtube.downloads == []  # unavailable: not downloaded again
    assert q("SELECT status, origin, path FROM tracks WHERE video_id = ?", U) == [("unavailable", None, None)]
    m3u = next((lib / scanner.PLAYLISTS_DIR).glob("*.m3u8")).read_text(encoding="utf-8")
    assert "Midnight Express.wav" not in m3u


def test_reviewed_link_is_kept_and_not_downloaded(lib, make_config, youtube):
    from music_daemon.utils.audio import read_audio_file
    local = lib / "old" / "Midnight Express.wav"
    make_wav(local, 8000)
    youtube.entries = [dl.Entry(U, "Midnight Expresss", "chanU", 200)]
    cfg = make_config(lib, sync={"playlists": [URL]})
    sync(cfg)
    assert [t.video_id for t in dl.to_review()] == [U]
    dl.link_reviewed(U, read_audio_file(local))
    assert dl.to_review() == [] and dl.to_review(include_answered=True) == []
    youtube.downloads.clear()
    assert sync(cfg) == 0 and youtube.downloads == []
    assert q("SELECT status, origin, path FROM tracks WHERE video_id = ?", U) == [("ok", "review", str(local))]
    m3u = next((lib / scanner.PLAYLISTS_DIR).glob("*.m3u8")).read_text(encoding="utf-8")
    assert "Midnight Express.wav" in m3u


def test_no_local_copy_answer_is_not_asked_again(lib, make_config, youtube):
    youtube.entries = [dl.Entry(U, "Midnight Expresss")]
    sync(make_config(lib, sync={"playlists": [URL]}))
    dl.mark_no_local_copy(U)
    assert dl.to_review() == [] and [t.video_id for t in dl.to_review(include_answered=True)] == [U]
