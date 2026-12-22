import pytest
import json

from music_daemon import db
from music_daemon.modules import discogs as dg
from music_daemon.web import server

from .test_discogs import setup  # noqa: F401 (fixture)


def test_stats_api_on_an_empty_library(lib, make_config):
    api = server.Api(make_config(lib))
    status, data = api.handle("GET", "/api/stats")
    assert status == 200
    assert data["songs"] == {"total": 0, "played": 0}
    assert data["tracks"]["ok"] == 0 and len(data["files"]["cutoff"]) == 4
    assert api.handle("GET", "/api/nope")[0] == 404


def test_only_the_listed_static_files_exist():
    for name, _kind in server.FILES.values():
        assert (server.STATIC / name).is_file()


def test_discogs_review_api(setup, monkeypatch):  # noqa: F811
    config, fake = setup
    api = server.Api(config)
    chord = db.Song.get(db.Song.title == "Chord Memory")
    poison = db.Song.get(db.Song.title == "Bell Biv DeVoe - Poison")
    a = db.DiscogsMatch.create(song=chord, status="ambiguous")
    n = db.DiscogsMatch.create(song=poison, status="none")

    status, queue = api.handle("GET", "/api/discogs/queue")
    assert status == 200 and [q["id"] for q in queue] == [a.id, n.id]  # ambiguous first
    status, opts = api.handle("GET", f"/api/discogs/options/{a.id}")
    assert [o["url"] for o in opts] == ["https://www.discogs.com/master/10", "https://www.discogs.com/master/11"]
    assert api.handle("GET", f"/api/discogs/options/{n.id}") == (200, [])  # none: not searched again

    choose = f"/api/discogs/choose/{a.id}"
    assert api.handle("POST", choose, b'{"pick": 7}')[0] == 400
    assert api.handle("POST", choose, b"[1]")[0] == 400
    assert api.handle("POST", choose, b"{nope")[0] == 400
    assert api.handle("POST", f"/api/discogs/choose/{n.id}", b'{"link": "nope"}')[0] == 400
    assert api.handle("POST", "/api/discogs/choose/999", b'{"none": true}')[0] == 400
    assert api.handle("POST", choose, b'{"pick": 0}') == (200, {"status": "matched"})
    link = json.dumps({"link": "https://www.discogs.com/fr/release/201-Poison"}).encode()
    assert api.handle("POST", f"/api/discogs/choose/{n.id}", link) == (200, {"status": "matched"})
    assert not list(db.DiscogsCandidate.select())  # prices wait for the next match run
    assert api.handle("POST", f"/api/discogs/choose/{n.id}", b'{"none": true}')[0] == 400  # done
    assert api.handle("GET", "/api/discogs/queue") == (200, [])
    dg.match(config)  # prices the choices, never regroups nor searches them again
    priced = {m.song.title: sorted(c.release_id for c in m.candidates) for m in db.DiscogsMatch.select()}
    assert priced == {"Chord Memory": [101, 103], "Bell Biv DeVoe - Poison": [201]}


def test_discogs_review_without_token_explains(lib, make_config, monkeypatch):
    monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
    api = server.Api(make_config(lib))
    assert api.handle("GET", "/api/discogs/queue") == (200, [])  # no token needed to list
    song = db.Song.create(artist="A", title="B", artist_key="a", title_key="b")
    m = db.DiscogsMatch.create(song=song, status="ambiguous")
    status, body = api.handle("GET", f"/api/discogs/options/{m.id}")
    assert status == 400 and "token" in body["error"]


def test_settings_read_and_save(setup):  # noqa: F811
    config, _fake = setup
    api = server.Api(config)
    status, s = api.handle("GET", "/api/settings")
    assert status == 200 and s["token"] is None
    assert {"name": "House", "folder": "2K26", "tracks": 2} in s["rekordbox_playlists"]
    path = config["config_path"]
    before = open(path, encoding="utf-8").read()

    form = {**s, "max_candidates": 0}
    assert api.handle("POST", "/api/settings", json.dumps(form).encode())[0] == 400
    form = {**s, "discogs_playlists": ["Nope"]}
    status, body = api.handle("POST", "/api/settings", json.dumps(form).encode())
    assert status == 400 and "Nope" in body["error"]
    assert open(path, encoding="utf-8").read() == before  # refused: file untouched

    form = {**s, "max_candidates": "3", "discogs_playlists": ["House", "Trap"],
            "yt_playlists": "https://youtube.com/playlist?list=A\n\nhttps://youtube.com/playlist?list=B | Set"}
    assert api.handle("POST", "/api/settings", json.dumps(form).encode()) == (200, {"saved": True, "restart": False})
    assert config["discogs"]["max_candidates"] == 3  # the running page sees it at once
    assert config["sync"]["playlists"] == ["https://youtube.com/playlist?list=A",
                                           {"url": "https://youtube.com/playlist?list=B", "name": "Set"}]
    reloaded = api.handle("GET", "/api/settings")[1]
    assert reloaded["discogs_playlists"] == ["House", "Trap"]
    assert reloaded["yt_playlists"].endswith("list=B | Set")


def test_token_is_checked_stored_and_never_returned(lib, make_config, monkeypatch, fake_keychain):
    from music_daemon.web import settings
    monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
    api = server.Api(make_config(lib))

    def identity(token):
        if token != "good":
            raise ValueError("Discogs refused this token (HTTP 401)")
        return "me"

    monkeypatch.setattr(settings, "discogs_identity", identity)
    assert api.handle("POST", "/api/settings/token", b'{"token": "bad"}')[0] == 400
    assert fake_keychain == {}  # refused: nothing stored
    assert api.handle("POST", "/api/settings/token", b'{"token": " good "}') == (
        200, {"token": "keychain", "username": "me"})
    assert fake_keychain == {"discogs-token": "good"}
    assert "good" not in json.dumps(api.handle("GET", "/api/settings")[1])
    assert api.handle("POST", "/api/settings/token", b'{"remove": true}') == (200, {"token": None})
    assert fake_keychain == {}


def test_yt_review_api(tmp_path, youtube):
    from click.testing import CliRunner

    from music_daemon import cli, db
    from music_daemon.config import load_config
    from music_daemon.modules import downloader as dl
    from tests.conftest import U, W, make_wav
    from tests.test_cli import write_config

    lib = tmp_path / "lib"
    make_wav(lib / "old" / "Midnight Express.wav", 8000)
    youtube.entries = [dl.Entry(U, "Midnight Expresss", "chanU"), dl.Entry(W, "Midnight Express (Dub)", "chanW")]
    cfg = write_config(tmp_path / "c.yaml", lib)
    assert CliRunner().invoke(cli.main, ["--config", str(cfg), "sync", "yt"]).exit_code == 0
    db.close_db()
    db.init_db(lib / db.DB_NAME)
    api = server.Api(load_config(str(cfg)))

    status, queue = api.handle("GET", "/api/yt/queue")
    assert status == 200 and [t["id"] for t in queue] == [W, U]  # sorted by title: the Dub first
    assert api.handle("POST", f"/api/yt/choose/{U}", b'{"pick": 1}')[0] == 400  # options not shown yet
    status, options = api.handle("GET", f"/api/yt/options/{W}")
    assert status == 200 and options[0]["path"] == "old/Midnight Express.wav" and options[0]["other_variant"]
    assert api.handle("POST", f"/api/yt/choose/{W}", b'{"none": true}') == (200, {"done": "none"})
    assert len(api.handle("GET", f"/api/yt/options/{U}")[1]) == 1
    assert api.handle("POST", f"/api/yt/choose/{U}", b'{"pick": 9}')[0] == 400
    assert api.handle("POST", f"/api/yt/choose/{U}", b'{"pick": true}')[0] == 400
    assert api.handle("POST", f"/api/yt/choose/{U}", b'{"pick": 1}')[1]["done"] == "linked"
    assert api.handle("POST", "/api/yt/choose/nope", b'{"none": true}')[0] == 400

    assert api.handle("GET", "/api/yt/queue") == (200, [])
    assert [t["id"] for t in api.handle("GET", "/api/yt/queue/all")[1]] == [W]
    rows = dict(db.database.execute_sql("SELECT video_id, origin FROM tracks").fetchall())
    db.close_db()
    assert rows == {U: "review", W: None}


def test_finder_picker(monkeypatch, tmp_path):
    import subprocess
    import sys

    from music_daemon.web import settings
    cmd = settings.picker_command("xml", str(tmp_path))
    assert cmd[0] == "osascript" and cmd[-1] == str(tmp_path)  # paths are arguments, not script text
    assert str(tmp_path) not in " ".join(cmd[1:-1])
    with pytest.raises(ValueError):
        settings.picker_command("anything", "")

    monkeypatch.setattr(sys, "platform", "darwin")
    answers = iter([subprocess.CompletedProcess([], 0, "/Volumes/USB/Library/\n", ""),
                    subprocess.CompletedProcess([], 1, "", "execution error: User canceled. (-128)")])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: next(answers))
    assert settings.pick_path("library", str(tmp_path)) == "/Volumes/USB/Library"
    assert settings.pick_path("library", str(tmp_path)) is None
