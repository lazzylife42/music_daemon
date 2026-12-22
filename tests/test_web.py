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
