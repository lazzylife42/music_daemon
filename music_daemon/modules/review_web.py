# music_daemon/modules/review_web.py
"""Discogs review in the browser: a local page on 127.0.0.1, nothing leaves the Mac but the
Discogs API calls. handle() holds the logic (tested without a server), serve() the I/O."""
import json
import logging
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote_plus

from music_daemon import db
from music_daemon.modules import discogs

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"  # never reachable from the network: the page writes to the database


def allowed(method: str, host: str | None, content_type: str, port: int) -> bool:
    """Requests from another site open in the browser are refused: they name another host
    (DNS rebinding), or post a form or plain text (no CORS preflight)."""
    return host == f"{HOST}:{port}" and (method == "GET" or content_type == "application/json")


class Review:
    """State of one review session: the Discogs client and the options already fetched."""

    def __init__(self, client: discogs.DiscogsClient, max_candidates: int):
        self.client = client
        self.max_candidates = max_candidates
        self._options: dict[int, list[dict]] = {}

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
        discogs.choose_group(self.client, m, group, self.max_candidates, price=False)
        self._options.pop(match_id, None)
        return {"status": m.status}

    def handle(self, method: str, path: str, body: bytes = b"") -> tuple[int, dict | list]:
        """(HTTP status, JSON payload) for an API call."""
        parts = path.strip("/").split("/")
        try:
            if method == "GET" and parts == ["api", "queue"]:
                return 200, self.queue()
            if len(parts) == 3 and parts[:2] == ["api", "options"] and method == "GET":
                return 200, self.options(int(parts[2]))
            if len(parts) == 3 and parts[:2] == ["api", "choose"] and method == "POST":
                data = json.loads(body or b"{}")
                if not isinstance(data, dict):
                    raise ValueError("expected a JSON object")
                return 200, self.choose(int(parts[2]), data)
        except (ValueError, db.DiscogsMatch.DoesNotExist) as exc:  # bad id, bad JSON, bad choice
            return 400, {"error": str(exc)}
        except RuntimeError as exc:  # Discogs unreachable after retries
            logger.error("%s", exc)
            return 502, {"error": str(exc)}
        return 404, {"error": "not found"}


def serve(config: dict, port: int, open_browser: bool = True) -> int:
    review = Review(discogs.client_from_config(config), config["discogs"]["max_candidates"])
    page = PAGE.encode()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, data: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _api(self, method: str) -> None:
            if not allowed(method, self.headers.get("Host"), self.headers.get_content_type(), port):
                self._send(403, b'{"error": "forbidden"}', "application/json")
                return
            length = int(self.headers.get("Content-Length") or 0)
            status, payload = review.handle(method, self.path, self.rfile.read(length))
            self._send(status, json.dumps(payload).encode(), "application/json")

        def do_GET(self) -> None:  # noqa: N802 (http.server naming)
            if self.path in ("/", "/index.html"):
                self._send(200, page, "text/html; charset=utf-8")
            else:
                self._api("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._api("POST")

        def log_message(self, fmt: str, *args) -> None:
            logger.debug("web: " + fmt, *args)

    # single threaded on purpose: one SQLite connection, one person reviewing
    server = HTTPServer((HOST, port), Handler)
    url = f"http://{HOST}:{port}"
    logger.info("Discogs review on %s (Ctrl-C to stop)", url)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


PAGE = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Discogs review · music_daemon</title>
<style>
:root {
  color-scheme: light dark;
  --bg: light-dark(#f6f5f2, #141414);
  --card: light-dark(#ffffff, #1f1f1f);
  --text: light-dark(#1b1b1b, #ececec);
  --muted: light-dark(#5f5f5f, #a5a5a5);
  --line: light-dark(#dddad3, #343434);
  --accent: light-dark(#a6371f, #ff8a65);
  --ok: light-dark(#1d6b3a, #7ed69a);
  font: 16px/1.45 system-ui, sans-serif;
  background: var(--bg);
  color: var(--text);
  accent-color: var(--accent);
}
body { margin: 0 auto; max-width: 70rem; padding: 1.5rem; }
header { display: flex; justify-content: space-between; align-items: baseline; gap: 1rem; flex-wrap: wrap; }
h1 { font-size: 1.1rem; margin: 0; }
.progress { color: var(--muted); }
.song { margin: 1.5rem 0 .25rem; font-size: 1.6rem; font-weight: 650; }
.meta { color: var(--muted); margin-bottom: 1rem; }
.meta a, .opt a { color: var(--accent); }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(11rem, 1fr)); gap: .75rem; }
.opt { display: grid; grid-template-rows: auto 1fr; background: var(--card); border: 1px solid var(--line);
       border-radius: .6rem; overflow: hidden; }
.opt button { all: unset; cursor: pointer; display: grid; gap: .35rem; padding: .6rem; position: relative; }
.opt button:focus-visible { outline: 3px solid var(--accent); outline-offset: -3px; }
.opt button:hover { background: light-dark(#f1eee8, #272727); }
.opt img, .opt .noimg { width: 100%; aspect-ratio: 1; object-fit: cover; border-radius: .35rem;
                        background: var(--line); }
.opt .key { position: absolute; top: .9rem; left: .9rem; background: var(--accent); color: var(--card);
            font-weight: 700; border-radius: .3rem; padding: 0 .4rem; }
.opt .t { font-weight: 600; }
.opt .s { color: var(--muted); font-size: .85rem; }
.opt a { padding: 0 .6rem .6rem; font-size: .85rem; }
.vinyl { border-color: var(--accent); }
form { display: flex; gap: .5rem; margin: 1.25rem 0; flex-wrap: wrap; }
input[type=url] { flex: 1 1 20rem; padding: .55rem .7rem; border: 1px solid var(--line); border-radius: .4rem;
                  background: var(--card); color: var(--text); font: inherit; }
button.act { padding: .55rem .9rem; border-radius: .4rem; border: 1px solid var(--line); background: var(--card);
             color: var(--text); font: inherit; cursor: pointer; }
button.act.primary { background: var(--accent); color: var(--card); border-color: var(--accent); }
.actions { display: flex; gap: .5rem; flex-wrap: wrap; }
#status { min-height: 1.5em; margin-top: 1rem; }
#status.ok { color: var(--ok); } #status.err { color: var(--accent); }
kbd { border: 1px solid var(--line); border-radius: .25rem; padding: 0 .3rem; font-size: .85em; }
.empty { color: var(--muted); }
</style>
</head>
<body>
<header>
  <h1>Discogs review</h1>
  <span class="progress" id="progress"></span>
</header>
<main id="main"><p class="empty">Chargement…</p></main>
<p id="status" role="status" aria-live="polite"></p>
<p class="meta"><kbd>1</kbd>–<kbd>9</kbd> choisir · <kbd>n</kbd> pas en vinyle · <kbd>s</kbd> passer ·
coller un lien Discogs dans le champ</p>
<script>
const main = document.getElementById("main");
const statusEl = document.getElementById("status");
let queue = [], pos = 0, options = [], busy = false;

function say(text, kind = "") { statusEl.textContent = text; statusEl.className = kind; }

async function api(path, body) {
  const res = await fetch(path, body === undefined ? {} :
    {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function el(tag, attrs = {}, ...children) {
  const node = Object.assign(document.createElement(tag), attrs);
  node.append(...children.filter(c => c !== null));
  return node;
}

async function show() {
  document.getElementById("progress").textContent =
    queue.length ? `${pos + 1} / ${queue.length}` : "";
  if (pos >= queue.length) {
    main.replaceChildren(el("p", {className: "empty"},
      queue.length ? "Fin de la liste (les morceaux passés reviennent au prochain chargement)."
                   : "Rien à revoir."));
    return;
  }
  const item = queue[pos];
  main.replaceChildren(
    el("p", {className: "song"}, `${item.artist ? item.artist + " – " : ""}${item.title}`),
    el("p", {className: "meta"},
       item.status === "none" ? "Introuvable automatiquement. " : "Plusieurs disques possibles. ",
       `${item.plays} lecture(s) · `,
       el("a", {href: item.search_url, target: "_blank", rel: "noopener"}, "chercher sur Discogs")),
    el("p", {className: "empty"}, item.status === "ambiguous" ? "Recherche des disques…" : ""));
  options = [];
  if (item.status === "ambiguous") {
    try { options = await loadOptions(item); }
    catch (e) { say(e.message, "err"); }
    if (queue[pos] !== item) return;  // moved on meanwhile
  }
  const next = queue[pos + 1];
  if (next && next.status === "ambiguous") loadOptions(next).catch(() => {});  // ready when needed
  const grid = el("div", {className: "grid"}, ...options.map((o, i) => el("div",
    {className: "opt" + (/vinyl/i.test(o.format) ? " vinyl" : "")},
    el("button", {type: "button", onclick: () => choose({pick: i})},
       i < 9 ? el("span", {className: "key", ariaHidden: "true"}, String(i + 1)) : null,
       o.thumb ? el("img", {src: o.thumb, alt: "", loading: "lazy", width: 150, height: 150})
               : el("div", {className: "noimg"}),
       el("span", {className: "t"}, o.title),
       el("span", {className: "s"}, `${o.kind} · ${o.year || "?"} · ${o.format || "?"}`)),
    el("a", {href: o.url, target: "_blank", rel: "noopener"}, "voir sur Discogs"))));
  const link = el("input", {type: "url", name: "link", required: true,
                            placeholder: "https://www.discogs.com/master/… ou /release/…",
                            ariaLabel: "Lien Discogs"});
  const form = el("form", {onsubmit: e => { e.preventDefault(); choose({link: link.value}); }},
    link, el("button", {className: "act primary", type: "submit"}, "Lier ce disque"));
  const actions = el("div", {className: "actions"},
    el("button", {className: "act", type: "button", onclick: () => choose({none: true})},
       "Pas en vinyle (n)"),
    el("button", {className: "act", type: "button", onclick: skip}, "Passer (s)"));
  main.replaceChildren(main.children[0], main.children[1],
    options.length ? grid : el("p", {className: "empty"}, "Aucune proposition : colle un lien ou passe."),
    form, actions);
}

async function choose(body) {
  if (busy || pos >= queue.length) return;
  busy = true;
  const item = queue[pos];
  say("Enregistrement et prix…");
  try {
    const r = await api(`/api/choose/${item.id}`, body);
    say(r.status === "skipped" ? `${item.title} : pas en vinyle, retiré.`
      : `${item.title} : enregistré (prix au prochain discogs match).`, "ok");
    queue.splice(pos, 1);
    show();
  } catch (e) { say(e.message, "err"); }
  finally { busy = false; }
}

const pending = new Map();  // song id -> options promise: searched once, prefetched
function loadOptions(item) {
  if (!pending.has(item.id)) {
    pending.set(item.id, api(`/api/options/${item.id}`).catch(e => { pending.delete(item.id); throw e; }));
  }
  return pending.get(item.id);
}

function skip() { pos += 1; say(""); show(); }

document.addEventListener("keydown", e => {
  if (e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) return;  // typing a link
  if (/^[1-9]$/.test(e.key) && Number(e.key) <= options.length) choose({pick: Number(e.key) - 1});
  else if (e.key === "n") choose({none: true});
  else if (e.key === "s") skip();
  else return;
  e.preventDefault();
});

api("/api/queue").then(q => { queue = q; show(); }).catch(e => say(e.message, "err"));
</script>
</body>
</html>
"""
