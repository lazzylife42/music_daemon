import pytest
import yaml

from music_daemon import config as cfg


def write(tmp_path, data):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return str(path)


@pytest.fixture
def lib(tmp_path):
    folder = tmp_path / "Library"
    (folder / "old").mkdir(parents=True)
    return folder


def test_defaults_are_filled_in(tmp_path, lib):
    config = cfg.load_config(write(tmp_path, {"library": {"path": str(lib)}}))
    assert config["sync"]["threads"] == 2
    assert config["discogs"]["min_condition"] == "VG"
    assert config["library"]["path"] == str(lib)


def test_defaults_are_not_shared_between_loads(tmp_path, lib):
    path = write(tmp_path, {"library": {"path": str(lib)}})
    first = cfg.load_config(path)
    first["sync"]["keep_priority"].append("mutated")
    assert cfg.load_config(path)["sync"]["keep_priority"] == []


def test_relative_rekordbox_xml_is_resolved_next_to_the_config(tmp_path, lib):
    (tmp_path / "rb.xml").write_text("<x/>")
    config = cfg.load_config(write(tmp_path, {"library": {"path": str(lib)}, "rekordbox": {"xml_path": "rb.xml"}}))
    assert config["rekordbox"]["xml_path"] == str(tmp_path / "rb.xml")


def test_explicit_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        cfg.load_config(str(tmp_path / "nope.yaml"))


@pytest.mark.parametrize("content", ["", "- a\n- b\n", "just text"])
def test_non_mapping_config_raises(tmp_path, content):
    path = tmp_path / "config.yaml"
    path.write_text(content)
    with pytest.raises(ValueError, match="mapping"):
        cfg.load_config(str(path))


def test_library_path_is_required_without_a_default(tmp_path):
    with pytest.raises(ValueError, match="library"):
        cfg.load_config(write(tmp_path, {"sync": {"threads": 2}}))
    with pytest.raises(ValueError, match="library.path"):
        cfg.load_config(write(tmp_path, {"library": {}}))


def test_library_path_must_exist(tmp_path):
    with pytest.raises(ValueError, match="not a directory"):
        cfg.load_config(write(tmp_path, {"library": {"path": str(tmp_path / "nope")}}))


@pytest.mark.parametrize(
    "section, patch, message",
    [
        ("sync", {"threads": 0}, "sync.threads"),
        ("sync", {"threads": "2"}, "sync.threads"),
        ("sync", {"threads": True}, "sync.threads"),
        ("sync", {"sleep_interval": -1}, "sync.sleep_interval"),
        ("sync", {"cookies_from_browser": 3}, "cookies_from_browser"),
        ("sync", {"cookies_file": "/nope.txt"}, "cookies_file not found"),
        ("sync", {"strip_emoji_filenames": "yes"}, "strip_emoji_filenames"),
        ("sync", {"keep_priority": ["nope"]}, "keep_priority folder not found"),
        ("sync", {"keep_priority": "old"}, "keep_priority must be a list"),
        ("sync", {"playlists": "url"}, "sync.playlists must be a list"),
        ("sync", {"playlists": [{"name": "no url"}]}, "Invalid sync.playlists entry"),
        ("rekordbox", {"xml_path": "/nope.xml"}, "xml_path not found"),
        ("discogs", {"min_condition": "Good"}, "min_condition"),
        ("discogs", {"max_candidates": 0}, "max_candidates"),
        ("discogs", {"max_candidates": 11}, "max_candidates"),
        ("discogs", {"min_play_count": -1}, "min_play_count"),
        ("discogs", {"token_env": ""}, "token_env"),
    ],
)
def test_invalid_values_raise(tmp_path, lib, section, patch, message):
    data = {"library": {"path": str(lib)}, section: patch}
    with pytest.raises(ValueError, match=message):
        cfg.load_config(write(tmp_path, data))


def test_cookies_browser_and_file_are_exclusive(tmp_path, lib):
    cookies = tmp_path / "c.txt"
    cookies.write_text("x")
    data = {"library": {"path": str(lib)}, "sync": {"cookies_from_browser": "chrome", "cookies_file": str(cookies)}}
    with pytest.raises(ValueError, match="not both"):
        cfg.load_config(write(tmp_path, data))


def test_valid_keep_priority_and_playlists(tmp_path, lib):
    data = {
        "library": {"path": str(lib)},
        "sync": {"keep_priority": ["old"], "playlists": ["https://x", {"url": "https://y", "name": "Y"}]},
    }
    config = cfg.load_config(write(tmp_path, data))
    assert config["sync"]["keep_priority"] == ["old"] and len(config["sync"]["playlists"]) == 2
