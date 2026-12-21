# music_daemon/config.py
import copy
import logging
import os

import yaml

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "~/.config/music_daemon/config.yaml"
DISCOGS_CONDITIONS = ("M", "NM", "VG+", "VG", "G+", "G", "F", "P")

DEFAULTS = {
    "library": {
        "path": "~/Music",
        "trash_dir": "~/Music/_trash",
    },
    "sync": {
        "threads": 2,
        "sleep_interval": 5,
        "cookies_from_browser": None,
        "cookies_file": None,
        "strip_emoji_filenames": False,
        "keep_priority": [],
        "playlists": [],
    },
    "rekordbox": {
        "xml_path": None,
    },
    "scanner": {
        "fuzzy_threshold": 0.82,
        "duplicate_strategy": "metadata_then_fuzzy",
    },
    "analyzer": {
        "bpm": True,
        "key": True,
        "engine": "librosa",
    },
    "discogs": {
        "username": None,
        "token_env": "DISCOGS_TOKEN",  # the token itself never lives in the config file
        "min_play_count": 1,
        "max_candidates": 4,
        "min_condition": "VG",
    },
}


def _resolve_path(path=None) -> str:
    """Return the expanded path"""
    if path:
        logger.info(f"Using path \"{path}\"")
    else:
        path = DEFAULT_CONFIG_PATH
        logger.warning(f"Using default path : \"{DEFAULT_CONFIG_PATH}\"")
    return os.path.expanduser(path)


def _require_int(section: str, key: str, value, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{section}.{key} must be an integer, got {value!r}")
    if value < minimum or (maximum is not None and value > maximum):
        bound = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ValueError(f"{section}.{key} must be {bound}, got {value}")
    return value


def _validate_playlists(items) -> None:
    if not isinstance(items, list):
        raise ValueError("sync.playlists must be a list")
    for item in items:
        if isinstance(item, str) and item:
            continue
        if isinstance(item, dict) and item.get("url"):
            continue
        raise ValueError(f"Invalid sync.playlists entry: {item!r}")


def _validate_raw(config) -> None:
    """Fields the user must set explicitly: no default may stand in for them."""
    if not isinstance(config, dict):
        raise ValueError("Config file must contain a YAML mapping")
    if not isinstance(config.get("library"), dict):
        raise ValueError("Missing required field: library")
    if not config["library"].get("path"):
        raise ValueError("Missing required field: library.path")


def _validate_library(config: dict) -> None:
    library = os.path.expanduser(config["library"]["path"])
    if not os.path.isdir(library):
        raise ValueError(f"library.path is not a directory: {library}")


def _validate_sync(config: dict) -> None:
    sync = config["sync"]
    _require_int("sync", "threads", sync["threads"], 1)
    _require_int("sync", "sleep_interval", sync["sleep_interval"], 0)

    browser, cookies_file = sync["cookies_from_browser"], sync["cookies_file"]
    if browser is not None and not isinstance(browser, str):
        raise ValueError(f"sync.cookies_from_browser must be a string or null, got {browser!r}")
    if cookies_file is not None:
        if not os.path.isfile(os.path.expanduser(str(cookies_file))):
            raise ValueError(f"sync.cookies_file not found: {cookies_file}")
        if browser:
            raise ValueError("Set either sync.cookies_from_browser or sync.cookies_file, not both")

    if not isinstance(sync["strip_emoji_filenames"], bool):
        raise ValueError("sync.strip_emoji_filenames must be true or false")

    priority = sync["keep_priority"]
    if not isinstance(priority, list) or not all(isinstance(p, str) for p in priority):
        raise ValueError("sync.keep_priority must be a list of folder names")
    library = os.path.expanduser(config["library"]["path"])
    for folder in priority:
        if not os.path.isdir(os.path.join(library, folder)):
            raise ValueError(f"sync.keep_priority folder not found in library: {folder}")

    _validate_playlists(sync["playlists"])


def _validate_discogs(config: dict) -> None:
    discogs = config["discogs"]
    _require_int("discogs", "min_play_count", discogs["min_play_count"], 0)
    _require_int("discogs", "max_candidates", discogs["max_candidates"], 1, 10)
    if discogs["min_condition"] not in DISCOGS_CONDITIONS:
        raise ValueError(
            f"discogs.min_condition must be one of {', '.join(DISCOGS_CONDITIONS)}, "
            f"got {discogs['min_condition']!r}"
        )
    if not discogs["token_env"] or not isinstance(discogs["token_env"], str):
        raise ValueError("discogs.token_env must be the name of an environment variable")


def _validate(config) -> None:
    """Raise ValueError on any invalid field. Expects defaults already applied."""
    _validate_library(config)
    _validate_sync(config)
    _validate_discogs(config)


def _apply_defaults(config: dict) -> dict:
    merged = copy.deepcopy(DEFAULTS)
    for key, value in config.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _resolve_paths(config: dict, config_path: str) -> None:
    """Expand ~ and anchor relative rekordbox.xml_path to the config file folder."""
    config["library"]["path"] = os.path.expanduser(config["library"]["path"])
    xml_path = config["rekordbox"]["xml_path"]
    if xml_path:
        xml_path = os.path.expanduser(xml_path)
        if not os.path.isabs(xml_path):
            xml_path = os.path.join(os.path.dirname(config_path), xml_path)
        if not os.path.isfile(xml_path):
            raise ValueError(f"rekordbox.xml_path not found: {xml_path}")
        config["rekordbox"]["xml_path"] = xml_path
    cookies_file = config["sync"]["cookies_file"]
    if cookies_file:
        config["sync"]["cookies_file"] = os.path.expanduser(cookies_file)


def load_config(path=None) -> dict:
    """Load config from path, or generate default if not found."""
    explicit_path = path is not None
    path = _resolve_path(path=path)

    try:
        with open(path, 'r') as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        if explicit_path:
            raise FileNotFoundError(f"No config file found at {path}")
        logger.warning("No config found, generating default...")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            yaml.dump(DEFAULTS, f, default_flow_style=False)
        config = copy.deepcopy(DEFAULTS)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}: {exc}") from exc

    _validate_raw(config)
    config = _apply_defaults(config)
    _validate(config)
    _resolve_paths(config, path)
    logger.debug(f"Config loaded from {path}")
    return config
