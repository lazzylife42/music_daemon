# music_daemon/modules/stats.py
"""What the database knows, as plain data: printed by `stats`, drawn by the web page."""
from pathlib import Path

from music_daemon import db
from music_daemon.modules.analyzer import CUTOFF_CLASSES
from music_daemon.modules.scanner import LOGS_DIR

TRACK_STATUSES = ("ok", "pending", "failed", "unavailable", "missing")


def rows(sql: str, *params) -> list[dict]:
    cursor = db.database.execute_sql(sql, params)
    names = [c[0] for c in cursor.description]
    return [dict(zip(names, r)) for r in cursor.fetchall()]


def _count(sql: str, *params) -> int:
    return db.database.execute_sql(sql, params).fetchone()[0] or 0


def collection_stats(library: Path) -> dict:
    by_status = {r["status"]: r["n"] for r in rows(
        "SELECT status, COUNT(*) AS n FROM tracks GROUP BY status")}
    return {
        "library": str(library),
        "log": str(library / LOGS_DIR / "music_daemon.log"),
        "tracks": {s: by_status.get(s, 0) for s in TRACK_STATUSES},
        "origins": {r["o"]: r["n"] for r in rows(
            "SELECT COALESCE(origin, '?') AS o, COUNT(*) AS n FROM tracks WHERE status = 'ok' "
            "GROUP BY origin ORDER BY o")},
        "streams": rows(
            "SELECT source_format AS format, source_codec AS codec, ROUND(source_abr) AS abr, "
            "COUNT(*) AS n FROM tracks WHERE origin = 'download' AND source_abr IS NOT NULL "
            "GROUP BY source_format, source_codec, ROUND(source_abr) ORDER BY n DESC"),
        "files": {
            "total": _count("SELECT COUNT(*) FROM files"),
            "analyzed": _count("SELECT COUNT(*) FROM files WHERE cutoff_hz > 0"),
            "fingerprinted": _count("SELECT COUNT(*) FROM files WHERE fingerprint <> ''"),
            "cutoff": [{"label": label, "n": _count(
                "SELECT COUNT(*) FROM files WHERE cutoff_hz >= ? AND cutoff_hz < ?", low, high)}
                for label, low, high in CUTOFF_CLASSES],
        },
        "songs": {"total": _count("SELECT COUNT(*) FROM songs"),
                  "played": _count("SELECT COUNT(*) FROM songs WHERE play_count > 0")},
        "discogs": {
            "statuses": {r["status"]: r["n"] for r in rows(
                "SELECT status, COUNT(*) AS n FROM discogs_matches GROUP BY status ORDER BY n DESC")},
            "wanted": _count("SELECT COUNT(DISTINCT release_id) FROM discogs_candidates "
                             "WHERE wantlist_added_at IS NOT NULL"),
            "owned": _count("SELECT COUNT(*) FROM discogs_candidates WHERE owned_at IS NOT NULL"),
        },
        "playlists": rows(
            "SELECT p.name, p.last_synced, "
            "COALESCE(SUM(pt.removed_at IS NULL), 0) AS active, "
            "COALESCE(SUM(pt.removed_at IS NOT NULL), 0) AS removed "
            "FROM playlists p LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.playlist_id "
            "GROUP BY p.playlist_id ORDER BY p.name"),
        "prunes": rows(
            "SELECT run_id, COUNT(*) AS n, COALESCE(SUM(undone_at IS NOT NULL), 0) AS undone "
            "FROM moves WHERE reason = 'duplicate' GROUP BY run_id ORDER BY MAX(id) DESC LIMIT 3"),
        "problems": rows(
            "SELECT video_id, title, status, attempts, last_error FROM tracks "
            "WHERE status IN ('failed', 'unavailable') ORDER BY status, title LIMIT 20"),
    }
