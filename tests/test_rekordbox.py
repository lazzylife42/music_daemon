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


def test_strip_featuring():
    from music_daemon.utils.tags import strip_featuring
    assert strip_featuring("College Girl (feat. Quez of Travis Porter)") == "College Girl"
    assert strip_featuring("Neighborhood ft. Yung Gud") == "Neighborhood"
    assert strip_featuring("Featuring") == "Featuring"  # nothing left: kept
    assert strip_featuring("Defeat Me") == "Defeat Me"


def test_clean_stem():
    from music_daemon.utils.tags import clean_stem
    assert clean_stem("000008A9_14 - DKVPZ (LIVE)") == "14 - DKVPZ (LIVE)"
    assert clean_stem("Crooklyn Dodgers - Crooklyn my-free-mp3s.com (1)") == "Crooklyn Dodgers - Crooklyn"
    assert clean_stem("Track (1999 Mix)") == "Track (1999 Mix)"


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


# --------------------------------------------------------------------------- #
# Paths known to Rekordbox, XML export of the YouTube playlists (dj_sync tests 15, 18)
# --------------------------------------------------------------------------- #
def test_load_rekordbox_paths(tmp_path):
    from tests.conftest import D_ID
    xml = tmp_path / "rb.xml"
    xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><DJ_PLAYLISTS><COLLECTION Entries="1">'
        f'<TRACK TrackID="1" Location="file://localhost{tmp_path}/old%20pool/Song%20%5B{D_ID}%5D.wav"/>'
        '</COLLECTION><PLAYLISTS><NODE Type="1" Name="p"><TRACK Key="1"/></NODE></PLAYLISTS></DJ_PLAYLISTS>',
        encoding="utf-8",
    )
    assert rb.load_rekordbox_paths(xml) == frozenset({f"{tmp_path}/old pool/Song [{D_ID}].wav"})
    assert rb.load_rekordbox_paths(None) == frozenset()
    for text in ("<DJ_PLAYLISTS>", "<DJ_PLAYLISTS><COLLECTION/></DJ_PLAYLISTS>"):
        xml.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            rb.load_rekordbox_paths(xml)


def test_export_keeps_known_ids(lib, make_config, youtube):
    import xml.etree.ElementTree as ET

    from music_daemon.modules import downloader as dl
    from music_daemon.modules.scanner import PLAYLISTS_DIR
    from tests.conftest import A, N, URL, make_wav

    youtube.entries = [dl.Entry(N, "New Song", "chanN", 200), dl.Entry(A, "Song A", "chanA", 200)]
    song_a = lib / "old pool" / f"Song A [{A}].wav"
    make_wav(song_a, 8000)
    known = lib / "rb.xml"
    known.write_text(
        '<DJ_PLAYLISTS><COLLECTION><TRACK TrackID="42" Location="file://localhost'
        + str(song_a).replace(" ", "%20").replace("[", "%5B").replace("]", "%5D")
        + '"/></COLLECTION></DJ_PLAYLISTS>',
        encoding="utf-8",
    )
    cfg = make_config(lib, sync={"playlists": [URL]}, rekordbox={"xml_path": str(known)})
    assert rb.export_xml(cfg, dry_run=False) == 2  # nothing synced yet: refuses
    assert dl.sync(cfg, rb.load_rekordbox_paths(known), [], False, False, False) == 0
    dest = lib / PLAYLISTS_DIR / rb.REKORDBOX_XML_NAME
    assert rb.export_xml(cfg, dry_run=True) == 0 and not dest.exists()
    assert rb.export_xml(cfg, dry_run=False) == 0
    root = ET.parse(dest).getroot()
    entries = root.findall("./COLLECTION/TRACK")
    assert len(entries) == 2 and root.find("./COLLECTION").get("Entries") == "2"
    by_name = {e.get("Name"): e for e in entries}
    assert by_name["Song A"].get("TrackID") == "42"  # known id reused
    assert by_name["New Song"].get("TrackID") == "43"
    location = by_name["New Song"].get("Location")
    assert location.startswith("file://localhost/") and " " not in location
    folder = root.find("./PLAYLISTS/NODE/NODE")
    assert folder.get("Name") == rb.REKORDBOX_FOLDER and folder.get("Type") == "0"
    nodes = folder.findall("NODE")
    assert len(nodes) == 1 and nodes[0].get("Type") == "1" and nodes[0].get("Entries") == "2"
    assert [k.get("Key") for k in nodes[0].findall("TRACK")] == ["43", "42"]
    assert rb.load_rekordbox_ids(dest)[str(lib / "_tracks" / f"New Song [{N}].wav")] == "43"
