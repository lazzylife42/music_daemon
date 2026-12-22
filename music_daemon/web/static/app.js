// music_daemon page: hash routing between the sections, data from the local JSON API.
const SECTIONS = ["collection", "yt", "discogs", "settings"];
const fmt = new Intl.NumberFormat("fr-CH");
const statusEl = document.getElementById("status");

function say(text, kind = "") {
  statusEl.textContent = text;
  statusEl.className = kind;
}

async function api(path, body) {
  const res = await fetch(path, body === undefined ? {} :
    {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

// DOM builder: text always goes through textContent, never innerHTML
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "style") node.style.cssText = v;
    else if (k in node) node[k] = v;
    else node.setAttribute(k, v);
  }
  node.append(...children.filter(c => c !== null && c !== undefined && c !== false));
  return node;
}

const n = value => fmt.format(value ?? 0);

function panel(title, code, ...content) {
  return el("section", {className: "panel"},
    el("h3", {}, title, el("span", {}, code)), ...content);
}

function figures(items) {
  return el("dl", {className: "figures"}, ...items.map(([label, value, of]) =>
    el("div", {}, el("dt", {}, label),
      el("dd", {}, n(value), of !== undefined ? el("small", {}, ` / ${n(of)}`) : null))));
}

// rows: [label, count]; the longest bar is the biggest count
function bars(rows) {
  if (!rows.length) return el("p", {className: "empty"}, "rien pour l'instant");
  const top = Math.max(...rows.map(([, v]) => v), 1);
  return el("dl", {className: "bars"}, ...rows.flatMap(([label, value]) => [
    el("dt", {}, label),
    el("dd", {className: "bar", "aria-hidden": "true"},
      el("i", {style: `--pct: ${(100 * value / top).toFixed(1)}%`})),
    el("dd", {className: "value"}, n(value)),
  ]));
}

function table(head, rows) {
  if (!rows.length) return el("p", {className: "empty"}, "rien pour l'instant");
  return el("div", {className: "scroll"}, el("table", {},
    el("thead", {}, el("tr", {}, ...head.map(([h, num]) => el("th", {className: num ? "num" : ""}, h)))),
    el("tbody", {}, ...rows.map(r => el("tr", {}, ...r.map((c, i) =>
      el("td", {className: head[i][1] ? "num" : ""}, typeof c === "number" ? n(c) : c ?? "—")))))));
}

function renderCollection(s) {
  const dg = s.discogs;
  const tracksTotal = Object.values(s.tracks).reduce((a, b) => a + b, 0);
  document.getElementById("meta").textContent =
    `SONGS: ${n(s.songs.total)} — PLAYED: ${n(s.songs.played)} — FILES: ${n(s.files.total)} — STATE: ONLINE`;
  document.getElementById("collection-body").replaceChildren(
    figures([
      ["SONGS", s.songs.total], ["PLAYED", s.songs.played, s.songs.total],
      ["FILES", s.files.total], ["WANTLIST", dg.wanted], ["OWNED", dg.owned],
    ]),
    el("div", {className: "columns"},
      panel("DISCOGS", "// MATCH", bars(Object.entries(dg.statuses))),
      panel("YOUTUBE", `// ${n(tracksTotal)} TRACKS`,
        bars(Object.entries(s.tracks).filter(([, v]) => v)))),
    el("div", {className: "columns"},
      panel("QUALITY", `// ${n(s.files.analyzed)} / ${n(s.files.total)} ANALYZED`,
        bars(s.files.cutoff.map(c => [c.label.split(" (")[0], c.n]))),
      panel("PRINTS", "// AUDIO FINGERPRINT", figures([
        ["FINGERPRINTED", s.files.fingerprinted, s.files.total],
        ["ANALYZED", s.files.analyzed, s.files.total]]))),
    panel("PLAYLISTS", `// ${n(s.playlists.length)} SYNCED`, table(
      [["NAME"], ["TRACKS", true], ["REMOVED", true], ["SYNCED"]],
      s.playlists.map(p => [p.name, p.active, p.removed, el("time", {}, (p.last_synced || "never").slice(0, 10))]))),
    el("div", {className: "columns"},
      panel("PRUNES", "// LAST 3", table([["RUN"], ["MOVED", true], ["RESTORED", true]],
        s.prunes.map(r => [el("time", {}, r.run_id.slice(0, 16).replace("T", " ")), r.n, r.undone]))),
      panel("PROBLEMS", "// FIRST 20", table([["STATUS"], ["TRACK"], ["TRIES", true]],
        s.problems.map(r => [r.status, r.title || r.video_id, r.attempts])))),
    el("p", {className: "empty"}, `LIBRARY: ${s.library}`),
  );
}

const loaders = {
  collection: async () => renderCollection(await api("/api/stats")),
};

async function show(focus = false) {
  const id = SECTIONS.includes(location.hash.slice(1)) ? location.hash.slice(1) : "collection";
  for (const s of SECTIONS) document.getElementById(s).hidden = s !== id;
  for (const a of document.querySelectorAll(".tabs a")) {
    if (a.hash === `#${id}`) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  if (focus) document.getElementById(`h-${id}`).focus();  // only on a tab change, not on load
  if (!loaders[id]) return;
  say("chargement…");
  try {
    await loaders[id]();
    say("");
  } catch (err) {
    say(`erreur : ${err.message}`, "error");
  }
}

addEventListener("hashchange", () => show(true));
show();
