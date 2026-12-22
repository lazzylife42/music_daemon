# music_daemon/cli.py
"""Command line: one group, the config and the database opened once for every command."""
import logging
import logging.handlers
import re
import sys
from pathlib import Path
from urllib.parse import quote_plus

import click

from music_daemon import db
from music_daemon.config import DEFAULT_CONFIG_PATH, load_config
from music_daemon.modules import analyzer, discogs, downloader, rekordbox, scanner

logger = logging.getLogger("music_daemon")
LOG_FORMAT = "%(asctime)s [%(threadName)s] %(levelname)s %(message)s"


def setup_logging(log_dir: Path | None, verbose: bool) -> None:
    """Console: INFO (DEBUG with -v). Log file in the library: always DEBUG."""
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter(LOG_FORMAT, "%H:%M:%S"))
    logger.addHandler(console)
    if log_dir is not None:
        log_dir.mkdir(exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_dir / "music_daemon.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter(LOG_FORMAT, "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(file_handler)


def _pinned(ctx: click.Context) -> frozenset[str]:
    try:
        return rekordbox.load_rekordbox_paths(ctx.obj["config"]["rekordbox"]["xml_path"])
    except ValueError as exc:
        logger.error("%s", exc)
        ctx.exit(2)


@click.group()
@click.option("--config", "config_path", type=click.Path(dir_okay=False),
              help=f"YAML config (default {DEFAULT_CONFIG_PATH}).")
@click.option("-v", "--verbose", is_flag=True, help="Print per-file details on the console too.")
@click.pass_context
def main(ctx: click.Context, config_path: str | None, verbose: bool) -> None:
    setup_logging(None, verbose)
    try:
        config = load_config(config_path)
    except (ValueError, FileNotFoundError) as exc:
        logger.error("%s", exc)
        ctx.exit(2)
    library = Path(config["library"]["path"])
    setup_logging(library / scanner.LOGS_DIR, verbose)
    logger.debug("run: %s", " ".join(sys.argv[1:]) or "(no argument)")
    db.init_db(library / db.DB_NAME)
    ctx.call_on_close(db.close_db)
    ctx.obj = {"config": config}


dry_run_option = click.option("--dry-run", is_flag=True, help="Report only: move, download and write nothing.")
prune_option = click.option("--prune-duplicates", is_flag=True,
                            help="Move lower quality copies to _duplicates (journaled, see undo-prune).")


@main.command()
@dry_run_option
@prune_option
@click.pass_context
def scan(ctx: click.Context, dry_run: bool, prune_duplicates: bool) -> None:
    """Scan the library and report duplicates."""
    ctx.exit(scanner.run_scan(ctx.obj["config"], _pinned(ctx), dry_run, prune_duplicates))


@main.group()
def sync() -> None:
    """Sync YouTube playlists into the library, or the library into Rekordbox."""


@sync.command("yt")
@click.argument("urls", nargs=-1)
@dry_run_option
@prune_option
@click.option("--retry-failed", is_flag=True, help="Retry tracks skipped as unavailable or failed 3 times.")
@click.pass_context
def sync_yt(ctx: click.Context, urls: tuple[str, ...], dry_run: bool, prune_duplicates: bool,
            retry_failed: bool) -> None:
    """Download what the playlists (config + URLS) are missing, write one m3u8 per playlist."""
    ctx.exit(downloader.sync(ctx.obj["config"], _pinned(ctx), list(urls),
                             dry_run, prune_duplicates, retry_failed))


@sync.command("rekordbox")
@dry_run_option
@click.pass_context
def sync_rekordbox(ctx: click.Context, dry_run: bool) -> None:
    """Write _playlists/rekordbox_yt.xml (all playlists, for a Rekordbox XML import)."""
    ctx.exit(rekordbox.export_xml(ctx.obj["config"], dry_run))


@main.command("import-rekordbox")
@click.argument("xml", required=False, type=click.Path(exists=True, dir_okay=False))
@click.pass_context
def import_rekordbox(ctx: click.Context, xml: str | None) -> None:
    """Fill the songs table from a Rekordbox XML export (default: rekordbox.xml_path)."""
    xml = xml or ctx.obj["config"]["rekordbox"]["xml_path"]
    if not xml:
        logger.error("No XML given and rekordbox.xml_path is not set")
        ctx.exit(2)
    try:
        stats = rekordbox.import_xml(xml)
    except ValueError as exc:
        logger.error("%s", exc)
        ctx.exit(2)
    click.echo(f"{stats['tracks']} tracks -> {stats['songs']} songs "
               f"({stats['played']} played, {stats['rated']} rated)")


@main.command("undo-prune")
@dry_run_option
def undo_prune(dry_run: bool) -> None:
    """Put the files of the last prune back where they were."""
    scanner.undo_last_prune(dry_run)


@main.command()
@dry_run_option
@click.pass_context
def analyze(ctx: click.Context, dry_run: bool) -> None:
    """Spectral cutoff (ffmpeg + numpy) and audio fingerprint (fpcalc) of every file."""
    ctx.exit(analyzer.analyze(ctx.obj["config"], dry_run))


@main.command()
@click.pass_context
def stats(ctx: click.Context) -> None:
    """Summary of what the database knows."""
    print_stats(Path(ctx.obj["config"]["library"]["path"]))


@main.command()
def todo() -> None:
    """What is left to do by hand (unavailable tracks, titles to verify)."""
    print_todo()


@main.command()
@click.option("--all", "include_answered", is_flag=True, help="Ask again for tracks answered 'none'.")
@click.pass_context
def review(ctx: click.Context, include_answered: bool) -> None:
    """Match tracks YouTube will not give us with local files, one by one."""
    tracks = downloader.to_review(include_answered)
    if not tracks:
        click.echo("Nothing to review")
        return
    index, _files = scanner.build_index(ctx.obj["config"], frozenset())
    library = Path(ctx.obj["config"]["library"]["path"])
    linked = answered = 0
    for n, t in enumerate(tracks, start=1):
        artist = re.sub(r"\s*-\s*Topic$", "", t.uploader or "")
        title = t.title if t.title and t.title != t.video_id else ""
        length = f"  {t.duration // 60}:{t.duration % 60:02d}" if t.duration else ""
        click.echo(f"\n[{n}/{len(tracks)}] {artist + ' - ' if artist else ''}{title or t.video_id}{length}"
                   f"  https://www.youtube.com/watch?v={t.video_id}")
        found = index.candidates(title, artist) if title else []
        for i, (score, f, other_variant) in enumerate(found, start=1):
            seconds = int(f.duration)
            mark = "  (other variant)" if other_variant else ""
            click.echo(f"  {i}. {f.path.relative_to(library)}  {seconds // 60}:{seconds % 60:02d}  "
                       f"{f.bitrate // 1000} kb/s  {score:.0%}{mark}")
        if not found:
            click.echo("  no local file with a close title")
        choices = [str(i) for i in range(1, len(found) + 1)] + ["n", "s", "q"]
        answer = click.prompt("  number = this file, n = none, s = skip, q = quit",
                              type=click.Choice(choices), show_choices=False)
        if answer == "q":
            break
        if answer == "n":
            downloader.mark_no_local_copy(t.video_id)
            answered += 1
        elif answer != "s":
            downloader.link_reviewed(t.video_id, found[int(answer) - 1][1])
            linked += 1
    click.echo(f"\n{linked} linked, {answered} without local copy"
               + ("" if not linked else " (m3u8 updated on the next sync yt)"))


@main.group("discogs")
def discogs_group() -> None:
    """Vinyl pressings of the songs in discogs.playlists (token from DISCOGS_TOKEN)."""


@discogs_group.command("match")
@click.option("--limit", type=click.IntRange(1), help="Search at most this many new songs.")
@click.option("--retry-none", is_flag=True, help="Search again the songs found nowhere.")
@click.pass_context
def discogs_match(ctx: click.Context, limit: int | None, retry_none: bool) -> None:
    """Find each song's master and its cheapest vinyl pressings (reads Discogs only)."""
    ctx.exit(discogs.match(ctx.obj["config"], limit, retry_none))


@discogs_group.command("review")
@click.pass_context
def discogs_review(ctx: click.Context) -> None:
    """Pick the record of songs found on several (or never on vinyl), then link the songs
    found nowhere by pasting a Discogs link."""
    config = ctx.obj["config"]
    client = discogs.client_from_config(config)
    todo = list(db.DiscogsMatch.select().where(db.DiscogsMatch.status.in_(("ambiguous", "none")))
                .order_by(db.DiscogsMatch.status, db.DiscogsMatch.id))  # ambiguous first
    if not todo:
        click.echo("Nothing to review")
        return
    for n, m in enumerate(todo, start=1):
        click.echo(f"\n[{n}/{len(todo)}] {m.song.artist} - {m.song.title}")
        # songs found nowhere are not searched again: the search would find nothing again
        results = discogs.search(client, m.song) if m.status == "ambiguous" else []
        if not results:
            query = quote_plus(f"{m.song.artist} {m.song.title}".strip())
            click.echo(f"  not found, search by hand: https://www.discogs.com/search/?q={query}")
        for i, r in enumerate(results, start=1):
            click.echo(f"  {i}. {r['title']} ({r['kind']}, {r.get('year') or '?'}, "
                       f"{', '.join(r.get('format', [])[:2])})  https://www.discogs.com{r['uri']}")
        choices = [str(i) for i in range(1, len(results) + 1)] + ["n", "s", "q"]
        while True:
            answer = click.prompt("  number, or a Discogs master/release link, "
                                  "n = no vinyl wanted, s = skip, q = quit").strip()
            if answer in choices or discogs.parse_discogs_url(answer):
                break
            click.echo("  not a choice nor a Discogs link")
        if answer == "q":
            break
        if answer == "s":
            continue
        group = (None if answer == "n" else results[int(answer) - 1] if answer.isdigit()
                 else discogs.parse_discogs_url(answer))
        best = discogs.choose_group(client, m, group, config["discogs"]["max_candidates"])
        if group:
            click.echo("  " + (", ".join(f"{p.lowest_price:.2f} EUR" for p in best)
                               or "no vinyl for sale now"))


@discogs_group.command("web")
@click.option("--port", type=click.IntRange(1024, 65535), default=8765, show_default=True)
@click.option("--no-browser", is_flag=True, help="Do not open the page.")
@click.pass_context
def discogs_web(ctx: click.Context, port: int, no_browser: bool) -> None:
    """Review in the browser (local page on 127.0.0.1, Ctrl-C to stop)."""
    from music_daemon.modules import review_web
    ctx.exit(review_web.serve(ctx.obj["config"], port, not no_browser))


@discogs_group.command("want")
@dry_run_option
@click.pass_context
def discogs_want(ctx: click.Context, dry_run: bool) -> None:
    """Add the candidates of songs not owned yet to your Discogs wantlist."""
    ctx.exit(discogs.want(ctx.obj["config"], dry_run))


@discogs_group.command("budget")
@click.argument("amount", type=click.FloatRange(0, min_open=True))
@click.option("--shipping", type=click.FloatRange(0), default=12.0, show_default=True,
              help="Estimated shipping per record (the API does not give it).")
@click.option("--currency", default="CHF", show_default=True,
              type=click.Choice(["CHF", "EUR", "USD", "GBP"]))
@click.option("--refresh", is_flag=True, help="Reprice the basket's records first (1 s each).")
@click.pass_context
def discogs_budget(ctx: click.Context, amount: float, shipping: float, currency: str,
                   refresh: bool) -> None:
    """Best basket for AMOUNT: most played songs per franc, an album counts once."""
    ctx.exit(discogs.budget(ctx.obj["config"], amount, shipping, currency, refresh))


@discogs_group.command("owned")
@dry_run_option
@click.pass_context
def discogs_owned(ctx: click.Context, dry_run: bool) -> None:
    """Read your collection: bought songs drop the other pressings from the wantlist."""
    ctx.exit(discogs.owned(ctx.obj["config"], dry_run))


@main.command()
@click.pass_context
def tui(ctx):
    ...


# --------------------------------------------------------------------------- #
# Reports (read only)
# --------------------------------------------------------------------------- #
def _rows(sql: str, *params) -> list[dict]:
    cursor = db.database.execute_sql(sql, params)
    names = [c[0] for c in cursor.description]
    return [dict(zip(names, r)) for r in cursor.fetchall()]


def print_stats(library: Path) -> None:
    by_status = {r["status"]: r["n"] for r in _rows("SELECT status, COUNT(*) AS n FROM tracks GROUP BY status")}
    by_origin = {r["o"]: r["n"] for r in _rows(
        "SELECT COALESCE(origin, '?') AS o, COUNT(*) AS n FROM tracks WHERE status = 'ok' GROUP BY origin")}
    click.echo(f"Library : {library}")
    click.echo(f"Log     : {library / scanner.LOGS_DIR / 'music_daemon.log'}")
    click.echo(f"Tracks  : {sum(by_status.values())} in DB")
    for status in ("ok", "pending", "failed", "unavailable", "missing"):
        if by_status.get(status):
            extra = ""
            if status == "ok":
                extra = "  (" + ", ".join(f"{n} {o}" for o, n in sorted(by_origin.items())) + ")"
            click.echo(f"  {status:<12}{by_status[status]:>5}{extra}")

    streams = _rows(
        "SELECT source_format, source_codec, ROUND(source_abr) AS abr, COUNT(*) AS n FROM tracks "
        "WHERE origin = 'download' AND source_abr IS NOT NULL "
        "GROUP BY source_format, source_codec, ROUND(source_abr) ORDER BY n DESC")
    if streams:
        click.echo("Downloaded streams (real source quality):")
        for r in streams:
            click.echo(f"  format {r['source_format'] or '?':<6}{r['source_codec'] or '?':<14}"
                       f"{int(r['abr'] or 0):>4} kb/s  x{r['n']}")
    total_files = db.File.select().count()
    analyzed = db.File.select().where(db.File.cutoff_hz > 0).count()
    printed = db.File.select().where(db.File.fingerprint.is_null(False) & (db.File.fingerprint != "")).count()
    click.echo(f"Spectral analysis: {analyzed}/{total_files} file(s) analyzed (analyze)")
    click.echo(f"Fingerprints     : {printed}/{total_files} file(s)")
    songs = db.Song.select().count()
    if songs:
        click.echo(f"Songs (Rekordbox): {songs}, {db.Song.select().where(db.Song.play_count > 0).count()} played")
    matches = {r["status"]: r["n"] for r in _rows(
        "SELECT status, COUNT(*) AS n FROM discogs_matches GROUP BY status")}
    if matches:
        wanted = db.DiscogsCandidate.select().where(db.DiscogsCandidate.wantlist_added_at.is_null(False)).count()
        owned = db.DiscogsCandidate.select().where(db.DiscogsCandidate.owned_at.is_null(False)).count()
        click.echo("Discogs: " + ", ".join(f"{n} {s}" for s, n in sorted(matches.items()))
                   + f"; {wanted} in wantlist, {owned} owned")

    playlists = _rows(
        "SELECT p.name, p.last_synced, "
        "COALESCE(SUM(pt.removed_at IS NULL), 0) AS active, "
        "COALESCE(SUM(pt.removed_at IS NOT NULL), 0) AS removed "
        "FROM playlists p LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.playlist_id "
        "GROUP BY p.playlist_id ORDER BY p.name")
    click.echo(f"Playlists: {len(playlists)}")
    for p in playlists:
        removed = f", {p['removed']} removed upstream" if p["removed"] else ""
        synced = (p["last_synced"] or "never")[:10]
        click.echo(f"  {p['name']:<32}{p['active']:>5} tracks{removed}  (synced {synced})")

    prunes = _rows(
        "SELECT run_id, COUNT(*) AS n, COALESCE(SUM(undone_at IS NOT NULL), 0) AS undone "
        "FROM moves WHERE reason = 'duplicate' GROUP BY run_id ORDER BY MAX(id) DESC LIMIT 3")
    if prunes:
        click.echo("Last prunes:")
        for r in prunes:
            click.echo(f"  {r['run_id']}  {r['n']} moved, {r['undone']} restored")

    problems = _rows(
        "SELECT video_id, title, status, attempts, last_error FROM tracks "
        "WHERE status IN ('failed', 'unavailable') ORDER BY status, title LIMIT 20")
    if problems:
        click.echo("Problem tracks (first 20, sync yt --retry-failed to retry):")
        for r in problems:
            reason = (r["last_error"] or "").splitlines()[0][:80] if r["last_error"] else ""
            click.echo(f"  {r['status']:<12}{r['video_id']}  {r['title'] or '?'}  "
                       f"[{r['attempts']}x] {reason}")


def print_todo() -> None:
    """What is left to do by hand, with ready made search links."""
    rows = _rows(
        "SELECT t.video_id, t.title, t.uploader, t.status, t.attempts, t.last_error, "
        "(SELECT GROUP_CONCAT(p.name, ', ') FROM playlist_tracks pt "
        " JOIN playlists p ON p.playlist_id = pt.playlist_id "
        " WHERE pt.video_id = t.video_id AND pt.removed_at IS NULL) AS playlists "
        "FROM tracks t WHERE t.status IN ('failed', 'unavailable') ORDER BY t.status, t.title")
    retry, by_hand = [], []
    for r in rows:
        error = r["last_error"] or ""
        if "Premium" in error:
            by_hand.append(("Premium only", r))
        elif r["status"] == "failed" and r["attempts"] < downloader.MAX_ATTEMPTS:
            retry.append(r)
        elif r["status"] == "failed":
            by_hand.append((f"failed {r['attempts']}x", r))
        else:
            by_hand.append(("unavailable", r))

    click.echo(f"To search by hand ({len(by_hand)})")
    for reason, r in by_hand:
        artist = re.sub(r"\s*-\s*Topic$", "", r["uploader"] or "")
        label = r["title"] if r["title"] and r["title"] != r["video_id"] else None
        click.echo(f"  [{reason}] {artist + ' - ' if artist and label else ''}{label or r['video_id']}"
                   f"  ({r['playlists'] or 'no playlist'})")
        if label:
            query = quote_plus(f"{artist} {label}".strip())
            click.echo(f"      YouTube   : https://www.youtube.com/results?search_query={query}")
            click.echo(f"      SoundCloud: https://soundcloud.com/search?q={query}")
            click.echo(f"      Bandcamp  : https://bandcamp.com/search?q={query}")
        else:
            click.echo(f"      https://www.youtube.com/watch?v={r['video_id']}  "
                       "(no title known, probably deleted)")
    if retry:
        click.echo(f"Will retry on the next run ({len(retry)}): "
                   + ", ".join(r["title"] or r["video_id"] for r in retry))
    pending = len(downloader.to_review())
    if pending:
        click.echo(f"{pending} track(s) not reviewed yet: review may find them in the library")
