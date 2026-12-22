from music_daemon.web import server


def test_stats_api_on_an_empty_library(lib, make_config):
    config = make_config(lib)
    status, data = server.api(config, "GET", "/api/stats")
    assert status == 200
    assert data["songs"] == {"total": 0, "played": 0}
    assert data["tracks"]["ok"] == 0 and len(data["files"]["cutoff"]) == 4
    assert server.api(config, "GET", "/api/nope")[0] == 404


def test_only_the_listed_static_files_exist():
    for name, _kind in server.FILES.values():
        assert (server.STATIC / name).is_file()
