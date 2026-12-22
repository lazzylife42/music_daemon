"""CLI wiring: config errors, log file, reports (dj_sync test 10 and the todo report)."""
import yaml
from click.testing import CliRunner

from music_daemon import cli, db
from music_daemon.modules import downloader as dl
from tests.conftest import N, U, URL, W, make_wav


def invoke(config_file, *args):
    result = CliRunner().invoke(cli.main, ["--config", str(config_file), *args])
    db.close_db()  # each invocation opens the database again
    return result


def write_config(path, library, **sync):
    path.write_text(yaml.safe_dump({"library": {"path": str(library)}, "sync": {"playlists": [URL], **sync}}),
                    encoding="utf-8")
    return path


def test_invalid_config_exits_2(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(yaml.safe_dump({"library": {"path": "/nope"}}), encoding="utf-8")
    assert invoke(cfg, "stats").exit_code == 2
    assert invoke(tmp_path / "missing.yaml", "stats").exit_code == 2


def test_sync_log_stats_todo(tmp_path, youtube):
    lib = tmp_path / "lib"
    make_wav(lib / "x" / f"Song [{N}].wav", 8000)
    make_wav(lib / "y" / f"Song [{N}].wav", 8000, tenths=2)
    make_wav(lib / "old" / "Midnight Express.wav", 8000)
    youtube.entries = [dl.Entry(N, "Song"), dl.Entry(U, "Midnight Expresss", "chanU"),
                       dl.Entry(W, "Midnight Express (Dub)", "chanW")]
    cfg = write_config(tmp_path / "c.yaml", lib)

    assert invoke(cfg, "sync", "yt", "--dry-run").exit_code == 0
    log_text = (lib / "_logs" / "music_daemon.log").read_text(encoding="utf-8")
    assert "run: " in log_text and "duplicate:" in log_text
    assert invoke(cfg, "sync", "yt").exit_code == 0

    out = invoke(cfg, "stats").output
    assert "Tracks" in out and "House" in out and "unavailable" in out and "Spectral analysis: 0/" in out
    assert "Fingerprints" in out

    out = invoke(cfg, "todo").output
    assert "To search by hand (2)" in out and "Midnight Express (Dub)" in out
    assert "soundcloud.com/search?q=" in out and "Midnight Expresss" in out  # not linked to the local file


def test_prune_refusal_exit_code(tmp_path, youtube):
    lib = tmp_path / "lib"
    make_wav(lib / "x" / f"Song [{N}].wav", 8000)
    make_wav(lib / "y" / f"Song [{N}].wav", 8000, tenths=2)  # same bitrate, other size: ambiguous
    cfg = write_config(tmp_path / "c.yaml", lib)
    assert invoke(cfg, "scan", "--prune-duplicates").exit_code == 2
    cfg = write_config(tmp_path / "c.yaml", lib, keep_priority=["y"])
    assert invoke(cfg, "scan", "--prune-duplicates").exit_code == 0
    assert not (lib / "x" / f"Song [{N}].wav").exists()
    assert invoke(cfg, "undo-prune").exit_code == 0
    assert (lib / "x" / f"Song [{N}].wav").exists()


def test_review_session(tmp_path, youtube):
    lib = tmp_path / "lib"
    make_wav(lib / "old" / "Midnight Express.wav", 8000)
    youtube.entries = [dl.Entry(U, "Midnight Expresss", "chanU"), dl.Entry(W, "Midnight Express (Dub)", "chanW")]
    cfg = write_config(tmp_path / "c.yaml", lib)
    assert invoke(cfg, "sync", "yt").exit_code == 0

    result = CliRunner().invoke(cli.main, ["--config", str(cfg), "review"], input="9\nn\n1\n")  # sorted by title: the Dub first
    db.close_db()
    assert result.exit_code == 0, result.output
    assert "Midnight Express.wav" in result.output and "(other variant)" in result.output  # for the Dub
    assert "1 linked, 1 without local copy" in result.output
    assert "Nothing to review" in invoke(cfg, "review").output
    again = CliRunner().invoke(cli.main, ["--config", str(cfg), "review", "--all"], input="q\n")
    db.close_db()
    assert "Midnight Express (Dub)" in again.output and "Midnight Expresss" not in again.output
    db.init_db(lib / db.DB_NAME)
    rows = dict(db.database.execute_sql("SELECT video_id, origin FROM tracks").fetchall())
    db.close_db()
    assert rows == {U: "review", W: None}

