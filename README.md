# music_daemon

DJ library tools in one CLI: scan and dedupe the audio library, sync YouTube playlists into it,
import Rekordbox, and find the vinyl pressings of the songs you play on Discogs.

Everything runs on the Mac. State lives in one SQLite file, `dj_sync.db`, at the root of the
library (the same file the former `dj_sync.py` used, opened as is).

```mermaid
flowchart LR
  YT[YouTube playlists] -- "sync yt" --> LIB[(Library folder)]
  LIB -- "scan / analyze" --> DB[(dj_sync.db)]
  RB[Rekordbox XML] -- import-rekordbox --> DB
  DB -- "sync rekordbox" --> RBX[rekordbox_yt.xml]
  DB <-- "discogs match" --> DG[Discogs API]
  DB -- "discogs want / owned" --> DG
  DB --> WEB["mdm web (127.0.0.1)"]
```

## Install

```sh
python3.11 -m venv .venv
.venv/bin/pip install -e '.[analyze,dev]'
brew install ffmpeg chromaprint   # spectral cutoff and audio fingerprints (analyze)
```

The command is `.venv/bin/music_daemon`. Optional shortcut for `~/.zshrc` (used below):

```sh
alias mdm="$HOME/Desktop/Dev/music_daemon/.venv/bin/music_daemon"
```

## Config

`~/.config/music_daemon/config.yaml` (or `--config PATH`). An invalid value stops the command
with an error, nothing falls back silently. The SETTINGS tab of `mdm web` edits the same file (library,
Rekordbox XML with a Finder dialog on macOS, YouTube and Discogs playlists): it saves only a valid config, and keeps the
comments of the file.

```yaml
library:
  path: ~/Music/DJ/Library          # required
rekordbox:
  xml_path: ~/Music/DJ/Library/rekordbox.xml   # File > Export Collection in xml format
sync:
  playlists:                        # YouTube playlist URLs, or {url: ..., name: ...}
    - https://www.youtube.com/playlist?list=...
  keep_priority: []                 # library folders whose copy wins a tie
  threads: 2
  sleep_interval: 5
discogs:
  playlists: ["🏠 House Music"]     # Rekordbox playlists whose songs are looked up
  max_candidates: 4                 # cheapest pressings kept per song
```

## Secrets

Never in a file. The Discogs personal token (discogs.com > Settings > Developers) goes in the
system keychain: paste it in `mdm web` > SETTINGS (checked with Discogs first, never shown back),
or type it in Terminal so it never shows in a shell history:

```sh
security add-generic-password -U -a "$USER" -s discogs-token -w   # prompts for the token
```

The `DISCOGS_TOKEN` environment variable, when set, wins over the keychain.

YouTube is always called as a guest: no account, no cookies (the config refuses them).

## Commands

| Command | What it does |
|---|---|
| `mdm scan [--prune-duplicates] [--dry-run]` | Scan the library, report duplicates, move the worse copies to `_duplicates` |
| `mdm undo-prune` | Put the files of the last prune back |
| `mdm analyze` | Spectral cutoff (real quality) and audio fingerprint of every file |
| `mdm sync yt [URL...]` | Download what the YouTube playlists miss, write one m3u8 each |
| `mdm sync rekordbox` | Write `_playlists/rekordbox_yt.xml` for a Rekordbox import, see below |
| `mdm import-rekordbox` | Fill the songs table (play counts, ratings) from the Rekordbox XML |
| `mdm stats` / `mdm todo` | What the database knows / what is left to do by hand |
| `mdm daemon install [--hour H]` / `uninstall` | Run `sync yt` then `sync rekordbox` every day (macOS LaunchAgent), see below |
| `mdm web` | Local page (127.0.0.1): collection stats, YouTube and Discogs reviews, settings |
| `mdm discogs match\|web\|want\|owned\|info` | Vinyl pressings of your songs, see the Discogs flow below |

Every command that moves or writes has `--dry-run`. Moves are journaled; a file Rekordbox
references is never moved or renamed.

## Rekordbox import

`rekordbox_yt.xml` is never imported by itself, and it is **not** File > Library > Import
Library (that replaces the whole collection and asks to restart in a loop). Once:

1. Preferences > Advanced > Database > rekordbox xml > Imported Library: Browse to
   `_playlists/rekordbox_yt.xml`.
2. Preferences > View > Layout: tick rekordbox xml in the tree view.

Then, each time: in the left column, reload rekordbox xml, open Playlists > music_daemon,
right-click a playlist > Import Playlist (or drag the new tracks into your own playlist). Tracks
already in the collection keep their cues, grids and play counts: the XML carries none.

## Daily run

`mdm daemon install` writes `~/Library/LaunchAgents/com.music_daemon.sync.plist`: every day at
10:00 (`--hour` to change; at wake if the Mac was asleep) it runs `sync yt` then `sync rekordbox`,
output in `_logs/launchd.log`. Importing `rekordbox_yt.xml` into Rekordbox stays a manual step.
Run it now: `launchctl kickstart gui/$(id -u)/com.music_daemon.sync`. Remove: `mdm daemon uninstall`.

Downloads failing with HTTP 403 usually mean yt-dlp is out of date: `.venv/bin/pip install -U yt-dlp`.

## Discogs flow

```
import-rekordbox -> match -> web -> match -> want -> (buy on Discogs) -> owned
```

1. `mdm import-rekordbox`: songs and play counts.
2. `mdm discogs match`: finds each song's master on Discogs and its cheapest vinyl pressings. Albums
   holding several of your songs win over singles; songs already in your collection are
   skipped. Resumable, about 1 request per second.
3. `mdm discogs web`: the local page opened on its REVIEW/DISCOGS tab, for songs found on several records or
   nowhere (keys 1-9, n, s, or paste a Discogs link). Choices are saved at once; stop and resume
   any time.
4. `mdm discogs match` again: prices the records chosen by hand.
5. `mdm discogs want --dry-run`, then `mdm discogs want`: adds the pressings to your wantlist (note: the song ids).
6. Shop on discogs.com (Marketplace > Wantlist, grouped by seller to share shipping).
7. After buying, add the records to your Discogs collection, then `mdm discogs owned --dry-run`
   and `mdm discogs owned`: songs become owned, their other pressings leave the wantlist.

`mdm discogs info` stores, for each matched record, its label, year, country, styles, genres and
Discogs have/want (of the master's main release), in the `discogs_records` table: what the dataviz
notebook reads. Resumable, a record is fetched once.

Prices are the lowest listing of any condition, shipping excluded (the API gives no more).

## Dataviz

Exercises (no solutions) on the database, opened read-only: entropy of styles and labels, play
concentration, digger score, year x style heatmap, rarity curve, label-artist graph.

```sh
.venv/bin/pip install -e '.[viz]'
mdm discogs info
.venv/bin/jupyter lab notebooks/dataviz.ipynb
```

## Tests

```sh
.venv/bin/python -m pytest -q
```
