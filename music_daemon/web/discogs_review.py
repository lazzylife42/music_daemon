# music_daemon/web/discogs_review.py
"""Discogs review API: songs found on several records or nowhere, picked by hand."""
from urllib.parse import quote_plus

from music_daemon import db
from music_daemon.modules import discogs


class DiscogsReview:
    """State of one review session: the Discogs client (made on first need, so the page works
    without a token) and the options already fetched."""

    def __init__(self, config: dict):
        self.config = config
        self._client: discogs.DiscogsClient | None = None
        self._options: dict[int, list[dict]] = {}

    @property
    def client(self) -> discogs.DiscogsClient:
        if self._client is None:
            self._client = discogs.client_from_config(self.config)  # ValueError without token
        return self._client

    def forget_client(self) -> None:
        """The token changed: the next search makes a client with the new one."""
        self._client = None

    def queue(self) -> list[dict]:
        rows = (db.DiscogsMatch.select().where(db.DiscogsMatch.status.in_(("ambiguous", "none")))
                .order_by(db.DiscogsMatch.status, db.DiscogsMatch.id))  # ambiguous first
        return [{"id": m.id, "artist": m.song.artist, "title": m.song.title, "status": m.status,
                 "plays": m.song.play_count,
                 "search_url": "https://www.discogs.com/search/?q="
                               + quote_plus(f"{m.song.artist} {m.song.title}".strip())}
                for m in rows]

    def options(self, match_id: int) -> list[dict]:
        if match_id not in self._options:
            m = db.DiscogsMatch.get_by_id(match_id)
            found = discogs.search(self.client, m.song) if m.status == "ambiguous" else []
            self._options[match_id] = [{
                "kind": g["kind"], "id": g["id"], "title": g["title"], "year": g.get("year"),
                "format": ", ".join(g.get("format", [])[:3]), "thumb": g.get("thumb") or None,
                "url": f"https://www.discogs.com/{g['kind']}/{g['id']}",
            } for g in found]
        return self._options[match_id]

    def choose(self, match_id: int, body: dict) -> dict:
        """body: {"pick": option index} | {"link": Discogs URL} | {"none": true}."""
        m = db.DiscogsMatch.get_or_none(db.DiscogsMatch.id == match_id)
        if m is None or m.status not in ("ambiguous", "none"):
            raise ValueError("this song is not waiting for a review")
        if body.get("none") is True:
            group = None
        elif "link" in body:
            group = discogs.parse_discogs_url(str(body["link"]))
            if group is None:
                raise ValueError("not a Discogs master or release link")
        elif isinstance(body.get("pick"), int):
            opts = self.options(match_id)
            if not 0 <= body["pick"] < len(opts):
                raise ValueError("no such option")
            group = opts[body["pick"]]
        else:
            raise ValueError("expected pick, link or none")
        # prices wait for the next discogs match: no Discogs call here, the choice is instant
        discogs.choose_group(None, m, group, self.config["discogs"]["max_candidates"], price=False)
        self._options.pop(match_id, None)
        return {"status": m.status}

    def handle(self, method: str, parts: list[str], body: dict | None) -> tuple[int, dict | list]:
        """parts: the path after /api/discogs/."""
        if method == "GET" and parts == ["queue"]:
            return 200, self.queue()
        if method == "GET" and len(parts) == 2 and parts[0] == "options":
            return 200, self.options(int(parts[1]))
        if method == "POST" and len(parts) == 2 and parts[0] == "choose":
            return 200, self.choose(int(parts[1]), body)
        return 404, {"error": "not found"}
