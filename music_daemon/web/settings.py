# music_daemon/web/settings.py
"""Settings API: the config fields a person may change from the page, and the Discogs token.
The token goes to the keychain only after Discogs accepted it, and is never sent back."""
import logging
import os
import subprocess
import sys
from collections.abc import Callable

from music_daemon import config as cfg
from music_daemon import keychain
from music_daemon.modules import discogs, rekordbox


def parse_yt_lines(text: str) -> list:
    """One YouTube playlist per line: "URL" or "URL | name". Blank lines are dropped."""
    out = []
    for line in text.splitlines():
        url, _, name = (part.strip() for part in line.partition("|"))
        if url:
            out.append({"url": url, "name": name} if name else url)
    return out


def yt_lines(items: list) -> str:
    return "\n".join(i if isinstance(i, str) else f"{i['url']} | {i['name']}" if i.get("name")
                     else i["url"] for i in items)


logger = logging.getLogger(__name__)

# The browser never gives a page the real path of a folder: the server, on this Mac, opens
# the Finder's own dialog. Values go in as arguments, never into the script text.
PICKERS = {
    "library": "choose folder with prompt (item 1 of argv)",
    "xml": 'choose file with prompt (item 1 of argv) of type {"public.xml"}',
}
PROMPTS = {"library": "Dossier de la bibliothèque", "xml": "Export XML de Rekordbox"}


def picker_command(kind: str, start: str) -> list[str]:
    """osascript command for the Finder dialog, opened at start when it is a folder."""
    if kind not in PICKERS:
        raise ValueError(f"nothing to pick for {kind!r}")
    choose = PICKERS[kind]
    if os.path.isdir(start):
        choose += " default location (POSIX file (item 2 of argv))"
    script = ["on run argv", "activate", f"return POSIX path of ({choose})", "end run"]
    return ["osascript", *(a for line in script for a in ("-e", line)), PROMPTS[kind], start]


def pick_path(kind: str, start: str = "") -> str | None:
    """The path chosen in the Finder dialog, None when cancelled."""
    if sys.platform != "darwin":  # shortcut: Finder only, add a picker per OS if someone needs it
        raise ValueError("the file dialog exists on macOS only: type the path")
    start = os.path.expanduser(start)
    if not os.path.isdir(start):
        start = os.path.dirname(start)
    try:
        done = subprocess.run(picker_command(kind, start), capture_output=True, text=True,
                              timeout=600)
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0:
        if "-128" in done.stderr:  # the person pressed Cancel
            return None
        logger.error("Finder dialog failed: %s", done.stderr.strip())
        raise RuntimeError(f"the Finder dialog failed: {done.stderr.strip()}")
    path = done.stdout.strip()
    return path.rstrip("/") or path


def discogs_identity(token: str) -> str:
    """Discogs username of a token; ValueError when Discogs refuses it."""
    try:
        return discogs.DiscogsClient(token).get("/oauth/identity")["username"]
    except (RuntimeError, KeyError) as exc:
        raise ValueError(f"Discogs refused this token ({exc})") from exc


class Settings:
    def __init__(self, config: dict, on_token_change: Callable[[], None]):
        self.config = config  # shared with the rest of the API: updated in place on save
        self.on_token_change = on_token_change

    def get(self) -> dict:
        c = self.config
        xml = c["rekordbox"]["xml_path"]
        try:
            playlists = rekordbox.playlist_names(xml) if xml else []
            xml_error = None
        except ValueError as exc:
            playlists, xml_error = [], str(exc)
        return {
            "config_path": c["config_path"],
            "library_path": c["library"]["path"],
            "xml_path": xml or "",
            "xml_error": xml_error,
            "rekordbox_playlists": playlists,
            "discogs_playlists": c["discogs"]["playlists"],
            "max_candidates": c["discogs"]["max_candidates"],
            "yt_playlists": yt_lines(c["sync"]["playlists"]),
            "token": discogs.token_source(c),  # "env" | "keychain" | None, never the value
        }

    def save(self, body: dict) -> dict:
        """body: the form fields; the config file changes only if the whole result is valid."""
        try:
            max_candidates = int(body.get("max_candidates", self.config["discogs"]["max_candidates"]))
        except (TypeError, ValueError):
            raise ValueError("discogs.max_candidates must be a whole number") from None
        names = body.get("discogs_playlists", [])
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("discogs.playlists must be a list of playlist names")
        changes = {
            "library.path": str(body.get("library_path", "")).strip(),
            "rekordbox.xml_path": str(body.get("xml_path", "")).strip() or None,
            "sync.playlists": parse_yt_lines(str(body.get("yt_playlists", ""))),
            "discogs.playlists": names,
            "discogs.max_candidates": max_candidates,
        }
        xml = changes["rekordbox.xml_path"]
        if names and xml:  # a name Rekordbox does not have would only fail at the next match
            path = os.path.join(os.path.dirname(self.config["config_path"]), os.path.expanduser(xml))
            known = [p["name"] for p in rekordbox.playlist_names(path)]
            missing = [n for n in names if n not in known]
            if missing:
                raise ValueError(f"Not in the Rekordbox XML: {', '.join(missing)}")
        old_library = self.config["library"]["path"]
        new = cfg.save_settings(self.config["config_path"], changes)
        self.config.clear()
        self.config.update(new)
        return {"saved": True, "restart": new["library"]["path"] != old_library}

    def token(self, body: dict) -> dict:
        """{"token": "..."}: checked with Discogs, then stored. {"remove": true}: deleted."""
        if body.get("remove") is True:
            keychain.delete(keychain.DISCOGS_TOKEN)
            self.on_token_change()
            return {"token": discogs.token_source(self.config)}
        token = str(body.get("token", "")).strip()
        if not token:
            raise ValueError("paste a Discogs token first")
        username = discogs_identity(token)
        keychain.put(keychain.DISCOGS_TOKEN, token)
        self.on_token_change()
        return {"token": discogs.token_source(self.config), "username": username}

    def handle(self, method: str, parts: list[str], body: dict) -> tuple[int, dict]:
        """parts: the path after /api/settings."""
        if method == "GET" and parts == []:
            return 200, self.get()
        if method == "POST" and parts == []:
            return 200, self.save(body)
        if method == "POST" and parts == ["pick"]:
            return 200, {"path": pick_path(str(body.get("kind")), str(body.get("start", "")))}
        if method == "POST" and parts == ["token"]:
            return 200, self.token(body)
        return 404, {"error": "not found"}
