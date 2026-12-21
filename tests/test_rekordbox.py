import os
import shutil

import pytest

from music_daemon import db as mdb
from music_daemon.modules import rekordbox as rb
from music_daemon.utils.tags import normalize, song_key

# Optional: path to a real Rekordbox export, read only.
REAL_XML = os.environ.get("MUSIC_DAEMON_REAL_XML")

XML = """<?xml version="1.0" encoding="UTF-8"?>
<DJ_PLAYLISTS Version="1.0.0">
  <COLLECTION Entries="4">
    <TRACK TrackID="1" Name="Waisted (Original Mix)" Artist="Hiroko" PlayCount="2" Rating="0"/>
    <TRACK TrackID="2" Name="Waisted" Artist="HIROKO" PlayCount="5" Rating="255"/>
    <TRACK TrackID="3" Name="Café Remix" Artist="Élan" PlayCount="0" Rating="102"/>
    <TRACK TrackID="4" Name="" Artist="Nobody" PlayCount="9" Rating="0"/>
  </COLLECTION>
  <PLAYLISTS><NODE Type="0" Name="ROOT"><NODE Name="Set" Type="1">
    <TRACK Key="1"/>
  </NODE></NODE></PLAYLISTS>
</DJ_PLAYLISTS>
"""


@pytest.fixture
def xml_file(tmp_path):
    path = tmp_path / "rekordbox.xml"
    path.write_text(XML, encoding="utf-8")
    return path


@pytest.fixture
def database(tmp_path):
    mdb.init_db(tmp_path / "test.db")
    yield
    mdb.close_db()


def test_normalize_matches_dj_sync():
    assert normalize("Café Déjà-Vu!") == "cafedejavu"


def test_original_mix_is_ignored_in_key():
    assert song_key("A", "Track (Original Mix)") == song_key("a", "TRACK")
    assert song_key("A", "Track (Thomos Edit)") != song_key("a", "Track")


def test_non_latin_titles_keep_a_key():
    assert song_key("Кино", "Причины") == ("кино", "причины")
    assert song_key("x", "???")[1] == ""
    assert song_key("Shigeo Sekito", "ザ・ワード II")[1] == "ザワードii"  # not just "ii"
    assert song_key("Hawkfell", "Ｉ ｃ ｏ ｎ ｓ")[1] == "icons"  # fullwidth stays Latin
    assert song_key("Élan", "Café")[1] == "cafe"


def test_parse_skips_playlist_entries(xml_file):
    tracks = rb.parse_xml(xml_file)
    assert [t.track_id for t in tracks] == ["1", "2", "3", "4"]
    assert tracks[1].rating == 5 and tracks[2].rating == 2


def test_dedupe_merges_copies(xml_file):
    songs = {s.title_key: s for s in rb.dedupe(rb.parse_xml(xml_file))}
    assert set(songs) == {"waisted", "caferemix"}  # empty title dropped
    waisted = songs["waisted"]
    assert (waisted.play_count, waisted.rating, waisted.rb_track_id) == (7, 5, "2")
    assert waisted.title == "Waisted"


def test_invalid_xml_raises(tmp_path):
    bad = tmp_path / "bad.xml"
    bad.write_text("<DJ_PLAYLISTS><COLLECTION>", encoding="utf-8")
    with pytest.raises(ValueError):
        rb.parse_xml(bad)


def test_import_is_idempotent_and_updates(xml_file, database):
    rb.import_xml(xml_file)
    rb.import_xml(xml_file)
    assert mdb.Song.select().count() == 2
    xml_file.write_text(XML.replace('PlayCount="5"', 'PlayCount="6"'), encoding="utf-8")
    rb.import_xml(xml_file)
    assert mdb.Song.get(title_key="waisted").play_count == 8


@pytest.mark.skipif(not REAL_XML, reason="MUSIC_DAEMON_REAL_XML not set")
def test_real_export(tmp_path):
    xml = tmp_path / "rekordbox.xml"
    shutil.copy(REAL_XML, xml)
    tracks = rb.parse_xml(xml)
    songs = rb.dedupe(tracks)
    assert len(tracks) == 2631
    assert 2500 < len(songs) <= 2616
    assert sum(s.play_count for s in songs) == sum(t.play_count for t in tracks)
