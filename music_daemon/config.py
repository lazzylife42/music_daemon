# music_daemon/config.py
import os
import yaml
import logging

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "~/.config/music_daemon/config.yaml"
DEFAULTS = {
    "library": {
        "path": "~/Music",
        "trash_dir": "~/Music/_trash",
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
}

def _resolve_path(path=None) -> str:
    """Return the expanded path"""
    if path:
        logger.info(f"Using path \"{path}\"")
    else:
        path = DEFAULT_CONFIG_PATH
        logger.warning(f"Using default path : \"{DEFAULT_CONFIG_PATH}\"")
    return os.path.expanduser(path)

def _validate(config: dict) -> None:
    """Check if config contain at least a music path"""
    if "library" not in config:
        raise ValueError("Missing required field: library")
    if not config["library"].get("path"):
        raise ValueError("Missing required field: library.path")
    
def _apply_defaults(config: dict) -> dict:
    merged = DEFAULTS.copy()
    for key, value in config.items():
        if isinstance(value, dict) and key in merged:
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged
    

def load_config(path=None) -> dict:
    """Load config from path, or generate default if not found."""
    explicit_path = path is not None
    path = _resolve_path(path=path)

    if explicit_path:
        try:
            with open(path, 'r') as f:
                config = yaml.load(f, Loader=yaml.SafeLoader)
        except FileNotFoundError:
            raise FileNotFoundError(f"No config file found at {path}")
    else:
        try:
            with open(path, 'r') as f:
                config = yaml.load(f, Loader=yaml.SafeLoader)
        except FileNotFoundError:
            logger.warning("No config found, generating default...")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as f:
                yaml.dump(DEFAULTS, f, default_flow_style=False)
            config = DEFAULTS

    _validate(config)
    config = _apply_defaults(config)
    logger.debug(f"Config loaded from {path}")
    return config
	
