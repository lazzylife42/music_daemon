# music_daemon/db.py
"""peewee models.

The first five models map onto the tables created by the former dj_sync.py script (same table
and column names), so an existing dj_sync.db opens as is. The Song / Discogs* models are new.
"""
import logging
from pathlib import Path

from peewee import (
    AutoField,
    CharField,
    CompositeKey,
    FloatField,
    ForeignKeyField,
    IntegerField,
    Model,
    SqliteDatabase,
    TextField,
)
from playhouse.migrate import SqliteMigrator, migrate

logger = logging.getLogger(__name__)

DB_NAME = "dj_sync.db"  # kept so the existing library database is reused as is

# Song.state / DiscogsMatch.status values
DISCOGS_STATUSES = ("pending", "matched", "ambiguous", "none", "skipped", "owned")

database = SqliteDatabase(None)


class BaseModel(Model):
    class Meta:
        database = database


# --------------------------------------------------------------------------- #
# Tables inherited from dj_sync
# --------------------------------------------------------------------------- #
class File(BaseModel):
    """One audio file on disk, with the scan cache and the spectral analysis."""

    path = CharField(primary_key=True)
    mtime_ns = IntegerField()
    size = IntegerField()
    video_id = CharField(null=True)
    bitrate = IntegerField()
    title_keys = TextField()  # JSON list of normalized titles
    cutoff_hz = IntegerField(null=True)  # NULL = not analyzed, 0 = analysis failed
    fingerprint = TextField(null=True)  # chromaprint raw, base64 uint32; NULL = not done, "" = failed
    artist_key = TextField(null=True)
    tag_title_key = TextField(null=True)
    duration = FloatField(null=True)

    class Meta:
        table_name = "files"


class YtTrack(BaseModel):
    """A YouTube video known to the sync (status: ok | pending | failed | unavailable | missing)."""

    video_id = CharField(primary_key=True)
    title = TextField(null=True)
    uploader = TextField(null=True)
    duration = IntegerField(null=True)
    path = TextField(null=True)
    bitrate = IntegerField(null=True)
    status = CharField(default="pending")
    origin = CharField(null=True)  # library | download (fuzzy: dj_sync link, released by sync)
    attempts = IntegerField(default=0)
    last_error = TextField(null=True)
    first_seen = CharField()
    downloaded_at = CharField(null=True)
    source_abr = FloatField(null=True)
    source_codec = CharField(null=True)
    source_format = CharField(null=True)
    cutoff_hz = IntegerField(null=True)
    reviewed_at = CharField(null=True)  # set by review: "no local copy" answers are not asked again

    class Meta:
        table_name = "tracks"


class Playlist(BaseModel):
    playlist_id = CharField(primary_key=True)
    name = TextField()
    file_stem = TextField()
    url = TextField()
    last_synced = CharField(null=True)

    class Meta:
        table_name = "playlists"


class PlaylistTrack(BaseModel):
    playlist = ForeignKeyField(Playlist, column_name="playlist_id", backref="entries")
    video = ForeignKeyField(YtTrack, column_name="video_id", backref="memberships")
    position = IntegerField()
    added_at = CharField()
    removed_at = CharField(null=True)

    class Meta:
        table_name = "playlist_tracks"
        primary_key = CompositeKey("playlist", "video")


class Move(BaseModel):
    """Journal of every file move (prune), so a run can be undone."""

    id = AutoField()
    run_id = CharField()
    src = TextField()
    dest = TextField()
    reason = CharField()
    moved_at = CharField()
    undone_at = CharField(null=True)

    class Meta:
        table_name = "moves"


# --------------------------------------------------------------------------- #
# New: one logical track per song, and the Discogs side
# --------------------------------------------------------------------------- #
class Song(BaseModel):
    """A song, whatever the number of files or YouTube sources behind it."""

    artist = TextField()
    title = TextField()
    artist_key = CharField()  # normalized, see utils.tags.song_key
    title_key = CharField()
    rb_track_id = CharField(null=True)
    play_count = IntegerField(default=0)
    rating = IntegerField(default=0)
    best_file = ForeignKeyField(File, null=True, on_delete="SET NULL", backref="songs")

    class Meta:
        table_name = "songs"
        indexes = ((("artist_key", "title_key"), True),)


class DiscogsMatch(BaseModel):
    """Result of looking a song up on Discogs, at master level."""

    song = ForeignKeyField(Song, unique=True, on_delete="CASCADE", backref="discogs")
    master_id = IntegerField(null=True)
    release_id = IntegerField(null=True)  # a vinyl release with no master (many 12" singles)
    status = CharField(default="pending")  # see DISCOGS_STATUSES
    checked_at = CharField(null=True)  # prices fetched
    reviewed_at = CharField(null=True)  # chosen by hand: never regrouped nor searched again

    class Meta:
        table_name = "discogs_matches"


class DiscogsCandidate(BaseModel):
    """A pressing of a matched master that may end up in the wantlist."""

    match = ForeignKeyField(DiscogsMatch, on_delete="CASCADE", backref="candidates")
    release_id = IntegerField()
    num_for_sale = IntegerField(null=True)
    lowest_price = FloatField(null=True)
    wantlist_added_at = CharField(null=True)
    owned_at = CharField(null=True)

    class Meta:
        table_name = "discogs_candidates"
        indexes = ((("match", "release_id"), True),)


class DiscogsHit(BaseModel):
    """A group (master, or release without one) a song search found: finds shared albums."""

    match = ForeignKeyField(DiscogsMatch, on_delete="CASCADE", backref="hits")
    kind = CharField()  # master | release
    group_id = IntegerField()
    title = TextField()

    class Meta:
        table_name = "discogs_hits"
        indexes = ((("match", "kind", "group_id"), True),)


class DiscogsRecord(BaseModel):
    """What Discogs says of a matched group (its main release for a master): for the dataviz.
    labels, styles, genres: JSON lists (read with SQLite json_each)."""

    kind = CharField()  # master | release
    group_id = IntegerField()
    release_id = IntegerField()  # the release described
    title = TextField()
    year = IntegerField(null=True)
    country = CharField(null=True)
    labels = TextField()  # [{"name": ..., "catno": ...}]
    styles = TextField()
    genres = TextField()
    have = IntegerField(null=True)  # community counts of that one release
    want = IntegerField(null=True)
    fetched_at = CharField()

    class Meta:
        table_name = "discogs_records"
        primary_key = CompositeKey("kind", "group_id")


MODELS = [File, YtTrack, Playlist, PlaylistTrack, Move, Song, DiscogsMatch, DiscogsCandidate,
          DiscogsHit, DiscogsRecord]


def _add_missing_columns() -> None:
    """Databases made by an older version lack some nullable columns: add them in place."""
    migrator = SqliteMigrator(database)
    for model in MODELS:
        table = model._meta.table_name
        existing = {c.name for c in database.get_columns(table)}
        for field in model._meta.sorted_fields:
            if field.column_name in existing:
                continue
            if not field.null:
                raise ValueError(
                    f"{table}.{field.column_name} is missing and cannot be added "
                    "automatically (not nullable): migrate the database by hand"
                )
            logger.info("Adding column %s.%s", table, field.column_name)
            migrate(migrator.add_column(table, field.column_name, field))


def init_db(path: str | Path) -> SqliteDatabase:
    """Open (or create) the database, create the missing tables and columns."""
    path = Path(path)
    if not path.parent.is_dir():
        raise ValueError(f"Database folder does not exist: {path.parent}")
    database.init(str(path), pragmas={"foreign_keys": 1})
    database.connect(reuse_if_open=True)
    database.create_tables(MODELS, safe=True)
    _add_missing_columns()
    return database


def close_db() -> None:
    if not database.is_closed():
        database.close()
