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
from music_daemon.modules import analyzer, discogs, downloader, rekordbox, scanner, stats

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


@main.command("stats")
@click.pass_context
def stats_command(ctx: click.Context) -> None:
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


@main.command("web")
@click.option("--port", type=click.IntRange(1024, 65535), default=8765, show_default=True)
@click.option("--no-browser", is_flag=True, help="Do not open the page.")
@click.pass_context
def web(ctx: click.Context, port: int, no_browser: bool) -> None:
    """The local web page: collection, reviews, settings (127.0.0.1 only, Ctrl-C to stop)."""
    from music_daemon.web import server
    ctx.exit(server.serve(ctx.obj["config"], port, not no_browser))


@discogs_group.command("web")
@click.option("--port", type=click.IntRange(1024, 65535), default=8765, show_default=True)
@click.option("--no-browser", is_flag=True, help="Do not open the page.")
@click.pass_context
def discogs_web(ctx: click.Context, port: int, no_browser: bool) -> None:
    """The web page, opened on the Discogs review (127.0.0.1 only, Ctrl-C to stop)."""
    from music_daemon.web import server
    ctx.exit(server.serve(ctx.obj["config"], port, not no_browser, tab="discogs"))


@discogs_group.command("want")
@dry_run_option
@click.pass_context
def discogs_want(ctx: click.Context, dry_run: bool) -> None:
    """Add the candidates of songs not owned yet to your Discogs wantlist."""
    ctx.exit(discogs.want(ctx.obj["config"], dry_run))


@discogs_group.command("owned")
@dry_run_option
@click.pass_context
def discogs_owned(ctx: click.Context, dry_run: bool) -> None:
    """Read your collection: bought songs drop the other pressings from the wantlist."""
    ctx.exit(discogs.owned(ctx.obj["config"], dry_run))


# --------------------------------------------------------------------------- #
# Reports (read only)
# --------------------------------------------------------------------------- #
def print_stats(library: Path) -> None:
    s = stats.collection_stats(library)
    click.echo(f"Library : {s['library']}")
    click.echo(f"Log     : {s['log']}")
    click.echo(f"Tracks  : {sum(s['tracks'].values())} in DB")
    for status, n in s["tracks"].items():
        if n:
            extra = ""
            if status == "ok":
                extra = "  (" + ", ".join(f"{k} {o}" for o, k in s["origins"].items()) + ")"
            click.echo(f"  {status:<12}{n:>5}{extra}")
    if s["streams"]:
        click.echo("Downloaded streams (real source quality):")
        for r in s["streams"]:
            click.echo(f"  format {r['format'] or '?':<6}{r['codec'] or '?':<14}"
                       f"{int(r['abr'] or 0):>4} kb/s  x{r['n']}")
    files = s["files"]
    click.echo(f"Spectral analysis: {files['analyzed']}/{files['total']} file(s) analyzed (analyze)")
    click.echo(f"Fingerprints     : {files['fingerprinted']}/{files['total']} file(s)")
    if s["songs"]["total"]:
        click.echo(f"Songs (Rekordbox): {s['songs']['total']}, {s['songs']['played']} played")
    dg = s["discogs"]
    if dg["statuses"]:
        click.echo("Discogs: " + ", ".join(f"{n} {st}" for st, n in sorted(dg["statuses"].items()))
                   + f"; {dg['wanted']} in wantlist, {dg['owned']} owned")
    click.echo(f"Playlists: {len(s['playlists'])}")
    for p in s["playlists"]:
        removed = f", {p['removed']} removed upstream" if p["removed"] else ""
        synced = (p["last_synced"] or "never")[:10]
        click.echo(f"  {p['name']:<32}{p['active']:>5} tracks{removed}  (synced {synced})")
    if s["prunes"]:
        click.echo("Last prunes:")
        for r in s["prunes"]:
            click.echo(f"  {r['run_id']}  {r['n']} moved, {r['undone']} restored")
    if s["problems"]:
        click.echo("Problem tracks (first 20, sync yt --retry-failed to retry):")
        for r in s["problems"]:
            reason = (r["last_error"] or "").splitlines()[0][:80] if r["last_error"] else ""
            click.echo(f"  {r['status']:<12}{r['video_id']}  {r['title'] or '?'}  "
                       f"[{r['attempts']}x] {reason}")


def print_todo() -> None:
    """What is left to do by hand, with ready made search links."""
    rows = stats.rows(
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
