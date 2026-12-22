# music_daemon/web/yt_review.py
"""YouTube review API: tracks YouTube will not give us, matched by hand with a local file.
The page picks a file by its number in the proposed list, never by a path it sends."""
import re
from pathlib import Path

from music_daemon import db
from music_daemon.modules import downloader, scanner


class YtReview:
    def __init__(self, config: dict):
        self.config = config
        self._index: scanner.LibraryIndex | None = None
        self._found: dict[str, list] = {}  # video_id -> candidates, as shown to the page

    @property
    def index(self) -> scanner.LibraryIndex:
        if self._index is None:  # one scan per page session: files cached in the DB, so quick
            self._index, _files = scanner.build_index(self.config, frozenset())
        return self._index

    @staticmethod
    def _names(t: db.YtTrack) -> tuple[str, str]:
        artist = re.sub(r"\s*-\s*Topic$", "", t.uploader or "")
        return artist, (t.title if t.title and t.title != t.video_id else "")

    def queue(self, include_answered: bool = False) -> list[dict]:
        out = []
        for t in downloader.to_review(include_answered):
            artist, title = self._names(t)
            reason = re.sub(r"^ERROR: \[\w+\] [\w-]+: ", "", t.last_error or "")
            out.append({"id": t.video_id, "artist": artist, "title": title, "duration": t.duration,
                        "status": t.status, "reason": reason, "answered": t.reviewed_at is not None,
                        "url": f"https://www.youtube.com/watch?v={t.video_id}"})
        out.sort(key=lambda t: not t["title"])  # titles first: nothing to search without one
        return out

    def options(self, video_id: str) -> list[dict]:
        t = db.YtTrack.get_by_id(video_id)
        artist, title = self._names(t)
        found = self.index.candidates(title, artist) if title else []
        self._found[video_id] = found
        library = Path(self.config["library"]["path"])
        return [{"n": n, "path": str(f.path.relative_to(library)), "duration": int(f.duration or 0),
                 "kbps": (f.bitrate or 0) // 1000, "score": round(score, 2), "other_variant": other}
                for n, (score, f, other) in enumerate(found, start=1)]

    def choose(self, video_id: str, body: dict) -> dict:
        """body: {"pick": n} (n from options) or {"none": true}."""
        db.YtTrack.get_by_id(video_id)  # DoesNotExist: 400
        if body.get("none") is True:
            downloader.mark_no_local_copy(video_id)
            return {"done": "none"}
        pick = body.get("pick")
        found = self._found.get(video_id)
        if found is None:
            raise ValueError("ask the options of this track first")
        if not isinstance(pick, int) or isinstance(pick, bool) or not 1 <= pick <= len(found):
            raise ValueError(f"pick must be a number from 1 to {len(found)}")
        downloader.link_reviewed(video_id, found[pick - 1][1])
        return {"done": "linked", "path": str(found[pick - 1][1].path)}

    def handle(self, method: str, parts: list[str], body: dict) -> tuple[int, dict | list]:
        """parts: the path after /api/yt. queue/all: answered "none" tracks too."""
        if method == "GET" and parts in (["queue"], ["queue", "all"]):
            return 200, self.queue(parts == ["queue", "all"])
        if method == "GET" and len(parts) == 2 and parts[0] == "options":
            return 200, self.options(parts[1])
        if method == "POST" and len(parts) == 2 and parts[0] == "choose":
            return 200, self.choose(parts[1], body)
        return 404, {"error": "not found"}
