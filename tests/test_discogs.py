import pytest

from music_daemon import db
from music_daemon.modules import discogs as dg
from music_daemon.modules import rekordbox as rb

XML = """<?xml version="1.0" encoding="UTF-8"?>
<DJ_PLAYLISTS Version="1.0.0">
  <COLLECTION Entries="3">
    <TRACK TrackID="1" Name="Chord Memory" Artist="Ian Pooley" PlayCount="9"/>
    <TRACK TrackID="2" Name="Bell Biv DeVoe - Poison" Artist="" PlayCount="2"/>
    <TRACK TrackID="3" Name="Not House" Artist="Someone" PlayCount="40"/>
  </COLLECTION>
  <PLAYLISTS><NODE Type="0" Name="ROOT">
    <NODE Type="0" Name="2K26"><NODE Name="House" Type="1"><TRACK Key="1"/><TRACK Key="2"/></NODE></NODE>
    <NODE Name="Trap" Type="1"><TRACK Key="3"/></NODE>
  </NODE></PLAYLISTS>
</DJ_PLAYLISTS>
"""


class FakeDiscogs:
    """Answers the endpoints the module calls, records writes."""

    def __init__(self):
        self.calls = []
        self.collection = []

    def get(self, path, **params):
        if path == "/oauth/identity":
            return {"username": "me"}
        if path == "/database/search":
            if params["artist"] == "Ian Pooley" and params["type"] == "master":
                return {"results": [{"id": 10, "type": "master", "title": "Ian Pooley - Chord Memory", "uri": "/master/10"},
                                    {"id": 11, "type": "master", "title": "Ian Pooley - The Times", "uri": "/master/11"}]}
            if params["artist"] == "Bell Biv DeVoe" and params["type"] == "release":
                return {"results": [{"id": 201, "type": "release", "master_id": 0,
                                     "title": "Bell Biv DeVoe - Poison"}]}
            return {"results": []}
        if path == "/masters/10/versions":
            return {"versions": [{"id": 101}, {"id": 102}, {"id": 103}]}
        if path.startswith("/marketplace/stats/"):
            rid = int(path.rsplit("/", 1)[1])
            return {101: {"num_for_sale": 3, "lowest_price": {"value": 12.0}},
                    102: {"num_for_sale": 0, "lowest_price": None},
                    103: {"num_for_sale": 1, "lowest_price": {"value": 8.5}},
                    201: {"num_for_sale": 2, "lowest_price": {"value": 4.0}}}[rid]
        raise AssertionError(path)

    def pages(self, path, key, **params):
        return self.collection

    def request(self, method, path, **params):
        self.calls.append((method, path, params))
        return {}


@pytest.fixture
def setup(lib, make_config, monkeypatch):
    xml = lib / "rekordbox.xml"
    xml.write_text(XML, encoding="utf-8")
    rb.import_xml(xml)
    fake = FakeDiscogs()
    monkeypatch.setattr(dg, "client_from_config", lambda config: fake)
    config = make_config(lib, rekordbox={"xml_path": str(xml)},
                         discogs={"playlists": ["House"], "max_candidates": 2})
    return config, fake


def test_search_terms():
    assert dg.search_terms("", "Bell Biv DeVoe - Poison") == ("Bell Biv DeVoe", "Poison")
    assert dg.search_terms("Julio Bashmore", "Julio Bashmore - Husk") == ("Julio Bashmore", "Husk")
    assert dg.search_terms("Mr Fingers", "Can You Feel It - Dub") == ("Mr Fingers", "Can You Feel It - Dub")
    assert dg.search_terms("AceMo, John FM", "Where They At (feat. John FM)") == ("AceMo", "Where They At")
    assert dg.search_terms("Mylo", "Drop the Pressure (Original Mix)") == ("Mylo", "Drop the Pressure")


def test_groups_and_pick():
    found = dg.groups([{"id": 5, "type": "release", "master_id": 1, "title": "Madonna - Into The Groove / Holiday"},
                       {"id": 6, "type": "release", "master_id": 1, "title": "Madonna - Into The Groove / Holiday"},
                       {"id": 7, "type": "release", "master_id": 0, "title": "Madonna - Like A Virgin"}])
    assert [(g["kind"], g["id"]) for g in found] == [("master", 1), ("release", 7)]
    assert dg.pick_group([], "X") == ("none", None)
    assert dg.pick_group(found, "Into the Groove")[1]["id"] == 1
    two = found + [{"kind": "master", "id": 3, "title": "Madonna - Into The Groove"}]
    assert dg.pick_group(two, "Into the Groove") == ("ambiguous", None)


def test_search_drops_apostrophes_and_retry_none(lib, make_config, monkeypatch):
    xml = lib / "rekordbox.xml"
    xml.write_text(XML.replace('Name="Chord Memory" Artist="Ian Pooley"',
                               'Name="I&apos;m Lonely" Artist="Hollis P. Monroe"'), encoding="utf-8")
    rb.import_xml(xml)
    fake = FakeDiscogs()
    monkeypatch.setattr(dg, "client_from_config", lambda config: fake)
    config = make_config(lib, rekordbox={"xml_path": str(xml)}, discogs={"playlists": ["House"]})
    seen = []
    base = fake.get
    fake.get = lambda path, **p: (seen.append(p.get("track")), base(path, **p))[1]
    dg.match(config)
    assert "Im Lonely" in seen and "I'm Lonely" not in seen
    assert db.DiscogsMatch.select().where(db.DiscogsMatch.status == "none").count() == 1
    seen.clear()
    dg.match(config)
    assert "Im Lonely" not in seen  # none is kept
    dg.match(config, retry_none=True)
    assert "Im Lonely" in seen


def test_query_variants_fix_youtube_tags():
    assert dg.query_variants("QUONDAM", "Wagon Christ - Hello") == [
        ("QUONDAM", "Wagon Christ - Hello"), ("Wagon Christ", "Hello"), ("Wagon Christ - Hello", "QUONDAM")]
    assert ("Pep-Pill", "Rythmystic") in dg.query_variants("Cristian M.", "Pep-Pill – Rythmystic")
    assert dg.query_variants("Good Life", "Inner City")[1] == ("Inner City", "Good Life")
    assert dg.query_variants("Hollis P. Monroe", "I'm Lonely")[0] == ("Hollis P. Monroe", "Im Lonely")


def test_parse_discogs_url():
    assert dg.parse_discogs_url("https://www.discogs.com/fr/master/703667-Cajmere-Midnight")["id"] == 703667
    assert dg.parse_discogs_url("https://www.discogs.com/release/42-X")["kind"] == "release"
    assert dg.parse_discogs_url("12") is None


def test_group_never_on_vinyl_goes_to_review(setup):
    config, fake = setup
    fake_versions = fake.get
    fake.get = lambda path, **p: {"versions": []} if path == "/masters/10/versions" else fake_versions(path, **p)
    dg.match(config)
    assert db.DiscogsMatch.get(db.DiscogsMatch.master_id == 10).status == "ambiguous"


def test_cheapest_keeps_pressings_for_sale():
    prices = [dg.Price(1, 2, 20.0), dg.Price(2, 0, None), dg.Price(3, 1, 5.0), dg.Price(4, 1, 9.0)]
    assert [p.release_id for p in dg.cheapest(prices, 2)] == [3, 4]


def test_playlist_song_keys_reads_nested_playlists(tmp_path):
    xml = tmp_path / "rb.xml"
    xml.write_text(XML, encoding="utf-8")
    assert len(rb.playlist_song_keys(xml, ["House"])) == 2
    with pytest.raises(ValueError, match="Nope"):
        rb.playlist_song_keys(xml, ["Nope"])


def test_match_want_owned_cycle(setup):
    config, fake = setup
    dg.match(config)
    status = {m.song.title: m.status for m in db.DiscogsMatch.select()}
    assert status == {"Chord Memory": "matched", "Bell Biv DeVoe - Poison": "matched"}  # Trap ignored
    poison = db.DiscogsMatch.get(db.DiscogsMatch.release_id == 201)  # no master: the release
    assert [c.release_id for c in poison.candidates] == [201]
    poison.delete_instance()  # the rest follows the master path
    chord = db.DiscogsMatch.get(db.DiscogsMatch.status == "matched")
    assert [(c.release_id, c.lowest_price) for c in chord.candidates.order_by(db.DiscogsCandidate.lowest_price)] \
        == [(103, 8.5), (101, 12.0)]

    dg.match(config)  # resumes: only the deleted song is searched again
    assert db.DiscogsMatch.select().count() == 2
    db.DiscogsMatch.get(db.DiscogsMatch.release_id == 201).delete_instance()

    dg.want(config, dry_run=True)
    assert fake.calls == []
    dg.want(config, dry_run=False)
    assert sorted(p for m, p, _ in fake.calls) == ["/users/me/wants/101", "/users/me/wants/103"]
    assert all(params["notes"] == f"{dg.WANT_NOTE_PREFIX}{chord.song_id}" for _, _, params in fake.calls)

    fake.calls.clear()
    fake.collection = [{"id": 999, "basic_information": {"master_id": 10}}]  # another pressing
    dg.owned(config, dry_run=True)
    assert fake.calls == []
    dg.owned(config, dry_run=False)
    assert sorted(p for m, p, _ in fake.calls if m == "DELETE") == ["/users/me/wants/101",
                                                                    "/users/me/wants/103"]
    fake.calls.clear()
    dg.want(config, dry_run=False)  # owned: never wanted again
    dg.owned(config, dry_run=False)
    assert fake.calls == []


def test_missing_token_is_an_error(lib, make_config, monkeypatch):
    monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
    with pytest.raises(ValueError, match="DISCOGS_TOKEN"):
        dg.client_from_config(make_config(lib))


def test_empty_playlists_is_an_error(lib, make_config):
    with pytest.raises(ValueError, match="discogs.playlists"):
        dg.target_songs(make_config(lib))


ALBUM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<DJ_PLAYLISTS Version="1.0.0">
  <COLLECTION Entries="3">
    <TRACK TrackID="1" Name="Chord Memory" Artist="Ian Pooley" PlayCount="9"/>
    <TRACK TrackID="4" Name="Coatbridge (Original Mix)" Artist="Ian Pooley" PlayCount="2"/>
    <TRACK TrackID="5" Name="Around The World" Artist="Daft Punk" PlayCount="20"/>
  </COLLECTION>
  <PLAYLISTS><NODE Type="0" Name="ROOT">
    <NODE Name="Album" Type="1"><TRACK Key="1"/><TRACK Key="4"/><TRACK Key="5"/></NODE>
  </NODE></PLAYLISTS>
</DJ_PLAYLISTS>
"""


def test_track_keys_match_discogs_spelling():
    release = {"artists": [{"name": "Daft Punk*"}],
               "tracklist": [{"type_": "heading", "title": "Side A"},
                             {"type_": "track", "title": "Around The World (Edit)"},
                             {"type_": "track", "title": "Pay Me", "artists": [{"name": "Julien (2)"}]}]}
    assert dg.tracklist_keys(release) == {("daftpunk", "aroundtheworld"), ("julien", "payme")}
    assert dg.track_key("Daft Punk", "Around the World (Original Mix)") == ("daftpunk", "aroundtheworld")


def test_bundles_prefers_the_biggest_shared_record():
    hits = {1: {("master", 10), ("master", 11)}, 2: {("master", 11)}, 3: {("master", 11), ("release", 7)},
            4: {("release", 7)}, 5: {("master", 99)}}
    assert dg.bundles(hits) == {1: ("master", 11), 2: ("master", 11), 3: ("master", 11)}  # 4 alone on 7


def test_owned_tracks_skip_search_and_albums_beat_singles(lib, make_config, monkeypatch):
    xml = lib / "rekordbox.xml"
    xml.write_text(ALBUM_XML, encoding="utf-8")
    rb.import_xml(xml)
    fake = FakeDiscogs()
    fake.collection = [{"id": 500, "basic_information": {"master_id": 50}}]
    base = fake.get
    searched = []

    def get(path, **params):
        if path == "/releases/500":
            return {"master_id": 50, "title": "Homework", "artists": [{"name": "Daft Punk"}],
                    "tracklist": [{"type_": "track", "title": "Around The World"}]}
        if path == "/database/search":
            searched.append(params["track"])
            if params["track"] == "Coatbridge" and params["type"] == "master":
                return {"results": [{"id": 11, "type": "master", "title": "Ian Pooley - The Times", "uri": "/master/11"}]}
        if path == "/masters/11/versions":
            return {"versions": [{"id": 111}]}
        if path == "/marketplace/stats/111":
            return {"num_for_sale": 1, "lowest_price": {"value": 20.0}}
        return base(path, **params)

    fake.get = get
    monkeypatch.setattr(dg, "client_from_config", lambda config: fake)
    config = make_config(lib, rekordbox={"xml_path": str(xml)}, discogs={"playlists": ["Album"]})
    dg.match(config)
    by_title = {m.song.title: m for m in db.DiscogsMatch.select()}
    assert by_title["Around The World"].status == "owned" and "Around The World" not in searched
    assert by_title["Chord Memory"].master_id == by_title["Coatbridge"].master_id == 11  # not the single
    dg.want(config, dry_run=False)
    puts = [(p, params["notes"]) for m, p, params in fake.calls if m == "PUT"]
    ids = sorted(str(by_title[t].song_id) for t in ("Chord Memory", "Coatbridge"))
    assert [(p, sorted(n.removeprefix(dg.WANT_NOTE_PREFIX).split(","))) for p, n in puts] \
        == [("/users/me/wants/111", ids)]


def test_old_matches_are_redone_but_reviewed_links_and_owned_stay(setup):
    config, fake = setup
    chord = db.Song.get(db.Song.title == "Chord Memory")
    poison = db.Song.get(db.Song.title == "Bell Biv DeVoe - Poison")
    db.DiscogsMatch.create(song=chord, status="ambiguous")  # from a version without hits
    linked = db.DiscogsMatch.create(song=poison, status="none")
    dg.choose_group(fake, linked, dg.parse_discogs_url("https://www.discogs.com/release/201-x"), 2)
    dg.match(config)
    assert db.DiscogsMatch.get(db.DiscogsMatch.song == chord).status == "matched"  # searched again
    assert db.DiscogsMatch.get(db.DiscogsMatch.song == poison).release_id == 201  # kept

    fake.collection = [{"id": 500, "basic_information": {"master_id": 10}}]
    base = fake.get
    fake.get = lambda path, **p: ({"master_id": 10, "title": "The Times", "artists": [{"name": "Ian Pooley"}],
                                   "tracklist": [{"title": "Chord Memory"}]}
                                  if path == "/releases/500" else base(path, **p))
    dg.match(config)
    m = db.DiscogsMatch.get(db.DiscogsMatch.song == chord)
    assert m.status == "owned" and not list(m.candidates)


def test_web_review_api(setup):
    import json
    from music_daemon.modules.review_web import Review
    config, fake = setup
    chord = db.Song.get(db.Song.title == "Chord Memory")
    poison = db.Song.get(db.Song.title == "Bell Biv DeVoe - Poison")
    a = db.DiscogsMatch.create(song=chord, status="ambiguous")
    n = db.DiscogsMatch.create(song=poison, status="none")
    review = Review(fake, 2)

    status, queue = review.handle("GET", "/api/queue")
    assert status == 200 and [q["id"] for q in queue] == [a.id, n.id]  # ambiguous first
    status, opts = review.handle("GET", f"/api/options/{a.id}")
    assert [o["url"] for o in opts] == ["https://www.discogs.com/master/10", "https://www.discogs.com/master/11"]
    assert review.handle("GET", f"/api/options/{n.id}") == (200, [])  # none: not searched again

    assert review.handle("POST", f"/api/choose/{a.id}", b'{"pick": 7}')[0] == 400
    assert review.handle("POST", f"/api/choose/{a.id}", b"[1]")[0] == 400
    assert review.handle("POST", f"/api/choose/{n.id}", b'{"link": "nope"}')[0] == 400
    assert review.handle("POST", "/api/choose/999", b'{"none": true}')[0] == 400
    assert review.handle("POST", f"/api/choose/{a.id}", b'{"pick": 0}') == (200, {"status": "matched"})
    status, body = review.handle("POST", f"/api/choose/{n.id}",
                                 json.dumps({"link": "https://www.discogs.com/fr/release/201-Poison"}).encode())
    assert (status, body) == (200, {"status": "matched"})
    assert not list(db.DiscogsCandidate.select())  # prices wait for the next match run
    assert review.handle("POST", f"/api/choose/{n.id}", b'{"none": true}')[0] == 400  # done already
    assert review.handle("GET", "/api/queue") == (200, [])
    assert review.handle("GET", "/nope")[0] == 404
    dg.match(config)  # prices the choices, never regroups nor searches them again
    priced = {m.song.title: sorted(c.release_id for c in m.candidates) for m in db.DiscogsMatch.select()}
    assert priced == {"Chord Memory": [101, 103], "Bell Biv DeVoe - Poison": [201]}
    assert db.DiscogsMatch.get_by_id(a.id).master_id == 10


def test_basket_prefers_plays_per_franc_and_counts_an_album_once():
    plays = {1: 9, 2: 9, 3: 0}
    album = dg.Offer(10, 30.0, frozenset({1, 2}))
    single1 = dg.Offer(11, 20.0, frozenset({1}))
    cheap = dg.Offer(12, 5.0, frozenset({3}))
    assert dg.basket([single1, album, cheap], plays, 35.0) == [album, cheap]  # 20/30 > 10/20
    assert dg.basket([single1, album, cheap], plays, 25.0) == [single1, cheap]
    assert dg.basket([album], plays, 10.0) == []


def test_budget_converts_and_refreshes(setup, monkeypatch):
    config, fake = setup
    dg.match(config)
    base = fake.get

    def get(path, **params):  # CHF prices are 0.9 x EUR; 103 sold out since the match
        if path.startswith("/marketplace/stats/"):
            out = base(path, **params)
            if path.endswith("/103"):
                out = {"num_for_sale": 0, "lowest_price": None}
            if params.get("curr_abbr") == "CHF" and out.get("lowest_price"):
                out = {**out, "lowest_price": {"value": out["lowest_price"]["value"] * 0.9}}
            return out
        return base(path, **params)

    monkeypatch.setattr(fake, "get", get)
    baskets = []
    real = dg.basket
    monkeypatch.setattr(dg, "basket", lambda *a: baskets.append(real(*a)) or baskets[-1])
    dg.budget(config, 40.0, 10.0, "CHF", refresh=True)
    first, last = baskets[0], baskets[-1]
    assert [o.release_id for o in first] == [103, 201]  # stored prices: 103 looked cheapest
    assert [(o.release_id, round(o.cost, 2)) for o in last] == [(101, 20.8), (201, 13.6)]
