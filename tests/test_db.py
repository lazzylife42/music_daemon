import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from peewee import fn

from music_daemon import db as mdb

# Optional: path to a real dj_sync.db, to check that the ORM reads it as is.
REAL_DB = os.environ.get("MUSIC_DAEMON_REAL_DB")


@pytest.fixture
def database(tmp_path):
    handle = mdb.init_db(tmp_path / "test.db")
    yield handle
    mdb.close_db()


def test_fresh_database_has_every_table(database):
    tables = set(database.get_tables())
    assert {m._meta.table_name for m in mdb.MODELS} <= tables


def test_song_identity_is_unique(database):
    mdb.Song.create(artist="Armando", title="Don't Take It", artist_key="armando", title_key="donttakeit")
    with pytest.raises(Exception):
        mdb.Song.create(artist="ARMANDO", title="Dont take it", artist_key="armando", title_key="donttakeit")


def test_deleting_a_song_removes_its_discogs_rows(database):
    song = mdb.Song.create(artist="a", title="t", artist_key="a", title_key="t")
    match = mdb.DiscogsMatch.create(song=song, master_id=1, status="matched")
    mdb.DiscogsCandidate.create(match=match, release_id=10)
    song.delete_instance()
    assert mdb.DiscogsMatch.select().count() == 0
    assert mdb.DiscogsCandidate.select().count() == 0


def test_candidate_pair_is_unique(database):
    song = mdb.Song.create(artist="a", title="t", artist_key="a", title_key="t")
    match = mdb.DiscogsMatch.create(song=song)
    mdb.DiscogsCandidate.create(match=match, release_id=10)
    with pytest.raises(Exception):
        mdb.DiscogsCandidate.create(match=match, release_id=10)


def test_playlist_membership_roundtrip(database):
    pl = mdb.Playlist.create(playlist_id="PL1", name="Set", file_stem="Set", url="u")
    yt = mdb.YtTrack.create(video_id="A" * 11, first_seen="2026-01-01")
    mdb.PlaylistTrack.create(playlist=pl, video=yt, position=1, added_at="2026-01-01")
    entry = mdb.PlaylistTrack.get()
    assert entry.playlist.name == "Set" and entry.video.status == "pending"


def test_old_database_is_migrated_in_place(tmp_path):
    old = tmp_path / "old.db"
    con = sqlite3.connect(old)
    con.executescript(
        "CREATE TABLE files (path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, "
        "video_id TEXT, bitrate INTEGER NOT NULL, title_keys TEXT NOT NULL);"
        "CREATE TABLE tracks (video_id TEXT PRIMARY KEY, title TEXT, uploader TEXT, duration INTEGER, "
        "path TEXT, bitrate INTEGER, status TEXT NOT NULL DEFAULT 'pending', origin TEXT, "
        "attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, first_seen TEXT NOT NULL, downloaded_at TEXT);"
    )
    con.execute("INSERT INTO tracks (video_id, first_seen) VALUES ('keepme', 'x')")
    con.commit()
    con.close()

    mdb.init_db(old)
    try:
        tracks = {c.name for c in mdb.database.get_columns("tracks")}
        files = {c.name for c in mdb.database.get_columns("files")}
        assert {"source_abr", "source_codec", "source_format", "cutoff_hz"} <= tracks
        assert {"cutoff_hz", "artist_key", "tag_title_key", "duration"} <= files
        assert mdb.YtTrack.get_by_id("keepme").first_seen == "x"
    finally:
        mdb.close_db()
    mdb.init_db(old)  # opening again is a no-op
    mdb.close_db()


def test_missing_not_nullable_column_is_refused(tmp_path):
    broken = tmp_path / "broken.db"
    con = sqlite3.connect(broken)
    con.execute("CREATE TABLE playlists (playlist_id TEXT PRIMARY KEY, name TEXT NOT NULL)")
    con.commit()
    con.close()
    with pytest.raises(ValueError, match="playlists.file_stem"):
        mdb.init_db(broken)
    mdb.close_db()


def test_missing_database_folder_is_refused(tmp_path):
    with pytest.raises(ValueError, match="does not exist"):
        mdb.init_db(tmp_path / "nope" / "x.db")


@pytest.mark.skipif(not REAL_DB, reason="set MUSIC_DAEMON_REAL_DB to a dj_sync.db to run")
def test_real_dj_sync_database_opens_unchanged(tmp_path):
    copy = tmp_path / "real.db"
    shutil.copyfile(Path(REAL_DB), copy)
    mdb.init_db(copy)
    try:
        assert mdb.File.select().count() == 4321
        assert mdb.YtTrack.select().count() == 747
        assert mdb.Playlist.select().count() == 11
        assert mdb.PlaylistTrack.select().count() == 618
        assert mdb.Move.select().count() == 978
        by_status = {s: n for s, n in mdb.YtTrack.select(mdb.YtTrack.status, fn.COUNT(1))
                     .group_by(mdb.YtTrack.status).tuples()}
        assert by_status == {"ok": 734, "failed": 2, "unavailable": 11}
        assert mdb.File.select().where(mdb.File.cutoff_hz > 0).count() == 4315
        assert mdb.Song.select().count() == 0  # new tables start empty
    finally:
        mdb.close_db()
