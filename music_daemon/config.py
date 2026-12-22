# music_daemon/config.py
import copy
import logging
import os

import yaml
from ruamel.yaml import YAML, CommentedMap

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "~/.config/music_daemon/config.yaml"

DEFAULTS = {
    "library": {
        "path": "~/Music",
        "trash_dir": "~/Music/_trash",
    },
    "sync": {
        "threads": 2,
        "sleep_interval": 5,
        "strip_emoji_filenames": False,
        "keep_priority": [],
        "playlists": [],
    },
    "rekordbox": {
        "xml_path": None,
    },
    "discogs": {
        "playlists": [],  # Rekordbox playlist names whose songs are looked up
        "token_env": "DISCOGS_TOKEN",  # the token itself never lives in the config file
        "max_candidates": 4,
    },
}


def _resolve_path(path=None) -> str:
    """Return the expanded path"""
    if path:
        logger.info(f"Using path \"{path}\"")
    else:
        path = DEFAULT_CONFIG_PATH
        logger.warning(f"Using default path : \"{DEFAULT_CONFIG_PATH}\"")
    return os.path.abspath(os.path.expanduser(path))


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

    for key in ("cookies_from_browser", "cookies_file"):
        if sync.get(key) is not None:
            raise ValueError(f"sync.{key} is not supported: YouTube is never called with an account")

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
    names = discogs["playlists"]
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        raise ValueError("discogs.playlists must be a list of Rekordbox playlist names")
    _require_int("discogs", "max_candidates", discogs["max_candidates"], 1, 10)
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


SETTINGS = ("library.path", "rekordbox.xml_path", "sync.playlists", "discogs.playlists",
            "discogs.max_candidates")  # what the web page may change


def _check(raw, path: str) -> dict:
    """The loaded config for a raw YAML mapping, or ValueError on any invalid field."""
    _validate_raw(raw)
    config = _apply_defaults(raw)
    _validate(config)
    _resolve_paths(config, path)
    config["config_path"] = path
    return config


def save_settings(path: str, changes: dict) -> dict:
    """Apply {"section.key": value} to the YAML file, only if the result is valid. The file is
    replaced in one step (no half written config), its comments and order kept. Returns the new
    loaded config."""
    unknown = set(changes) - set(SETTINGS)
    if unknown:
        raise ValueError(f"Not a setting: {', '.join(sorted(unknown))}")
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    for dotted, value in changes.items():
        section, key = dotted.split(".")
        if not isinstance(raw.get(section), dict):
            raw[section] = {}
        raw[section][key] = value
    config = _check(copy.deepcopy(raw), path)
    # valid: write the same changes through ruamel, which keeps the comments of the file
    rt = YAML()
    rt.width = 4096  # no line folding of long paths or URLs
    with open(path, encoding="utf-8") as f:
        doc = rt.load(f) or CommentedMap()
    for dotted, value in changes.items():
        section, key = dotted.split(".")
        if not isinstance(doc.get(section), dict):
            doc[section] = CommentedMap()
        doc[section][key] = value
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        rt.dump(doc, f)
    os.replace(tmp, path)
    logger.info("Config saved: %s", ", ".join(sorted(changes)))
    return config


def load_config(path=None) -> dict:
    """Load config from path. The default path, when missing, gets a default file to edit."""
    explicit_path = path is not None
    path = _resolve_path(path=path)

    try:
        with open(path, 'r') as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        if explicit_path:
            raise FileNotFoundError(f"No config file found at {path}")
        # first run: never go on with a guessed library (prune would move files in it)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            yaml.dump({**DEFAULTS, "library": {**DEFAULTS["library"], "path": None}}, f,
                      default_flow_style=False, allow_unicode=True)
        raise FileNotFoundError(f"No config found: wrote a default one at {path}. "
                                "Set library.path in it, then run the command again")
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}: {exc}") from exc

    config = _check(config, path)
    logger.debug(f"Config loaded from {path}")
    return config
