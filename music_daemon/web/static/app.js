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

function renderMeta(s) {
  document.getElementById("meta").textContent =
    `SONGS: ${n(s.songs.total)} — PLAYED: ${n(s.songs.played)} — FILES: ${n(s.files.total)} — STATE: ONLINE`;
}

function renderCollection(s) {
  const dg = s.discogs;
  const tracksTotal = Object.values(s.tracks).reduce((a, b) => a + b, 0);
  renderMeta(s);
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

// ------------------------------------------------------------ Discogs review
const review = {queue: [], pos: 0, options: [], busy: false, pending: new Map()};
const reviewBody = document.getElementById("discogs-body");

function loadOptions(item) {  // searched once per song, the next one prefetched
  if (!review.pending.has(item.id)) {
    review.pending.set(item.id, api(`/api/discogs/options/${item.id}`)
      .catch(e => { review.pending.delete(item.id); throw e; }));
  }
  return review.pending.get(item.id);
}

function optionCard(o, i) {
  return el("div", {className: "opt" + (/vinyl/i.test(o.format) ? " vinyl" : "")},
    el("button", {type: "button", onclick: () => choose({pick: i})},
      i < 9 ? el("span", {className: "key", "aria-hidden": "true"}, String(i + 1)) : null,
      o.thumb ? el("img", {src: o.thumb, alt: "", loading: "lazy", width: 150, height: 150})
              : el("div", {className: "noimg"}),
      el("span", {className: "t"}, o.title),
      el("span", {className: "s"}, `${o.kind} · ${o.year || "?"} · ${o.format || "?"}`)),
    el("a", {href: o.url, target: "_blank", rel: "noopener"}, "voir sur Discogs ↗"));
}

async function showSong() {
  const {queue, pos} = review;
  if (pos >= queue.length) {
    reviewBody.replaceChildren(el("p", {className: "empty"}, queue.length
      ? "Fin de la liste. Les morceaux passés reviennent au prochain chargement. Lance ensuite mdm discogs match pour les prix."
      : "Rien à revoir."));
    return;
  }
  const item = queue[pos];
  const head = [
    el("p", {className: "progress"}, `${String(pos + 1).padStart(3, "0")} / ${queue.length}`),
    el("p", {className: "song"}, `${item.artist ? item.artist + " – " : ""}${item.title}`),
    el("p", {className: "why"},
      item.status === "none" ? "Introuvable automatiquement. " : "Plusieurs disques possibles. ",
      `${n(item.plays)} lecture(s) · `,
      el("a", {href: item.search_url, target: "_blank", rel: "noopener"}, "chercher sur Discogs ↗")),
  ];
  reviewBody.replaceChildren(...head,
    el("p", {className: "empty"}, item.status === "ambiguous" ? "recherche des disques…" : ""));
  review.options = [];
  if (item.status === "ambiguous") {
    try { review.options = await loadOptions(item); }
    catch (e) { say(`erreur : ${e.message}`, "error"); }
    if (review.queue[review.pos] !== item) return;  // moved on meanwhile
  }
  const next = queue[pos + 1];
  if (next && next.status === "ambiguous") loadOptions(next).catch(() => {});
  const link = el("input", {type: "url", name: "link", id: "discogs-link", required: true,
    placeholder: "https://www.discogs.com/master/… ou /release/…", "aria-label": "Lien Discogs"});
  reviewBody.replaceChildren(...head,
    review.options.length ? el("div", {className: "opts"}, ...review.options.map(optionCard))
      : el("p", {className: "empty"}, "Aucune proposition : colle un lien ou passe."),
    el("form", {className: "link", onsubmit: e => { e.preventDefault(); choose({link: link.value}); }},
      link, el("button", {className: "act primary", type: "submit"}, "LIER CE DISQUE")),
    el("div", {className: "actions"},
      el("button", {className: "act", type: "button", onclick: () => choose({none: true})},
        "PAS EN VINYLE (n)"),
      el("button", {className: "act", type: "button", onclick: skip}, "PASSER (s)")));
}

async function choose(body) {
  if (review.busy || review.pos >= review.queue.length) return;
  review.busy = true;
  const item = review.queue[review.pos];
  try {
    const r = await api(`/api/discogs/choose/${item.id}`, body);
    say(r.status === "skipped" ? `${item.title} : pas en vinyle, retiré.`
      : `${item.title} : enregistré (prix au prochain discogs match).`, "ok");
    review.queue.splice(review.pos, 1);
    showSong();
  } catch (e) {
    say(`erreur : ${e.message}`, "error");
  } finally {
    review.busy = false;
  }
}

function skip() {
  review.pos += 1;
  say("");
  showSong();
}

document.addEventListener("keydown", e => {
  if (document.getElementById("discogs").hidden) return;
  if (e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) return;  // typing a link
  if (/^[1-9]$/.test(e.key) && Number(e.key) <= review.options.length) choose({pick: Number(e.key) - 1});
  else if (e.key === "n") choose({none: true});
  else if (e.key === "s") skip();
  else return;
  e.preventDefault();
});

async function loadDiscogs() {
  review.queue = await api("/api/discogs/queue");
  review.pos = 0;
  showSong();  // not awaited: the options search reports its own errors
}

// ------------------------------------------------------------ YouTube review
const yt = {queue: [], pos: 0, options: [], busy: false, pending: new Map()};
const ytBody = document.getElementById("yt-body");
const ytAll = document.getElementById("yt-all");

const clock = s => s == null ? "?:??" : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;

function ytOptions(item) {  // asked once per track, the next one prefetched
  if (!yt.pending.has(item.id)) {
    yt.pending.set(item.id, api(`/api/yt/options/${item.id}`)
      .catch(e => { yt.pending.delete(item.id); throw e; }));
  }
  return yt.pending.get(item.id);
}

function candidate(c) {
  return el("li", {},
    el("button", {type: "button", onclick: () => ytChoose({pick: c.n})},
      el("span", {className: "key" + (c.n > 9 ? " none" : ""), "aria-hidden": "true"}, c.n > 9 ? "" : String(c.n)),
      el("span", {className: "t"}, c.path.replaceAll("/", "/\u200b")),  // may break after a slash
      el("span", {className: "s"}, `${clock(c.duration)} · ${c.kbps} kb/s · ressemblance ${Math.round(c.score * 100)} %`
        + (c.other_variant ? " · AUTRE VERSION (remix, dub, edit…)" : ""))));
}

async function showTrack() {
  const {queue, pos} = yt;
  if (pos >= queue.length) {
    ytBody.replaceChildren(el("p", {className: "empty"}, queue.length
      ? "Fin de la liste. Les morceaux liés passent dans les m3u8 au prochain sync yt."
      : "Rien à revoir."));
    return;
  }
  const item = queue[pos];
  const head = [
    el("p", {className: "progress"}, `${String(pos + 1).padStart(3, "0")} / ${queue.length}`),
    el("p", {className: "song"}, item.title
      ? `${item.artist ? item.artist + " – " : ""}${item.title}` : `Titre inconnu (${item.id})`),
    el("p", {className: "why"},
      item.status === "unavailable" ? "Plus disponible sur YouTube" : "Téléchargement en échec",
      item.reason ? ` : ${item.reason}. ` : ". ",
      item.title ? "" : "YouTube l'a retirée avant qu'on lise son titre : regarde la playlist ou ton historique. ",
      item.answered ? "Déjà répondu « aucune copie ». " : "",
      item.duration ? `Durée ${clock(item.duration)} · ` : "",
      el("a", {href: item.url, target: "_blank", rel: "noopener"}, "ouvrir sur YouTube ↗")),
  ];
  ytBody.replaceChildren(...head, el("p", {className: "empty"}, item.title ? "recherche dans la bibliothèque…" : ""));
  yt.options = [];
  try { yt.options = await ytOptions(item); }
  catch (e) { say(`erreur : ${e.message}`, "error"); }
  if (yt.queue[yt.pos] !== item) return;  // moved on meanwhile
  if (queue[pos + 1]) ytOptions(queue[pos + 1]).catch(() => {});
  ytBody.replaceChildren(...head,
    yt.options.length ? el("ol", {className: "cands", "aria-label": "Fichiers locaux proches"},
                           ...yt.options.map(candidate))
      : el("p", {className: "empty"}, item.title ? "Aucun fichier au titre proche dans la bibliothèque."
                                                : "Sans titre, rien à chercher : n si tu ne l'as pas, s sinon."),
    el("div", {className: "actions"},
      el("button", {className: "act", type: "button", onclick: () => ytChoose({none: true})},
        "AUCUNE COPIE LOCALE (n)"),
      el("button", {className: "act", type: "button", onclick: ytSkip}, "PASSER (s)")));
}

async function ytChoose(body) {
  if (yt.busy || yt.pos >= yt.queue.length) return;
  yt.busy = true;
  const item = yt.queue[yt.pos];
  try {
    await api(`/api/yt/choose/${item.id}`, body);
    const name = item.title || item.id;
    say(body.none ? `${name} : aucune copie, reste dans mdm todo.`
      : `${name} : lié (m3u8 mis à jour au prochain sync yt).`, "ok");
    yt.queue.splice(yt.pos, 1);
    showTrack();
  } catch (e) {
    say(`erreur : ${e.message}`, "error");
  } finally {
    yt.busy = false;
  }
}

function ytSkip() {
  yt.pos += 1;
  say("");
  showTrack();
}

document.addEventListener("keydown", e => {
  if (document.getElementById("yt").hidden) return;
  if (e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) return;
  if (/^[1-9]$/.test(e.key) && Number(e.key) <= yt.options.length) ytChoose({pick: Number(e.key)});
  else if (e.key === "n") ytChoose({none: true});
  else if (e.key === "s") ytSkip();
  else return;
  e.preventDefault();
});

async function loadYt() {
  yt.queue = await api(ytAll.checked ? "/api/yt/queue/all" : "/api/yt/queue");
  yt.pos = 0;
  yt.pending.clear();
  showTrack();  // not awaited: the library search reports its own errors
}

ytAll.addEventListener("change", () => loadYt().catch(e => say(`erreur : ${e.message}`, "error")));

// ------------------------------------------------------------ settings
const form = document.getElementById("settings-form");
const tokenForm = document.getElementById("token-form");
const checks = document.getElementById("rb-playlists");
const TOKEN_STATE = {
  keychain: "● ENREGISTRÉ DANS LE TROUSSEAU",
  env: "● DONNÉ PAR LA VARIABLE DISCOGS_TOKEN (commande dg) : elle passe avant le trousseau",
};

function showToken(source) {
  document.getElementById("token-state").textContent =
    TOKEN_STATE[source] || "○ ABSENT : les recherches Discogs ne marchent pas sans";
}

async function loadSettings() {
  const s = await api("/api/settings");
  for (const id of ["library_path", "xml_path", "yt_playlists", "max_candidates"]) {
    document.getElementById(id).value = s[id];
  }
  const wanted = new Set(s.discogs_playlists);
  const known = new Set(s.rekordbox_playlists.map(p => p.name));
  const rows = s.rekordbox_playlists.map(p => [p.name, `${p.folder ? p.folder + " · " : ""}${n(p.tracks)}`]);
  for (const name of wanted) if (!known.has(name)) rows.unshift([name, "absente du XML"]);
  rows.sort((a, b) => wanted.has(b[0]) - wanted.has(a[0]));  // checked first, Rekordbox order kept
  checks.replaceChildren(...rows.map(([name, where]) => el("label", {},
    el("input", {type: "checkbox", name: "discogs_playlists", value: name, checked: wanted.has(name)}),
    el("span", {}, name), el("span", {className: "where"}, where))));
  if (!rows.length) {
    checks.replaceChildren(el("p", {className: "hint", style: "padding: 0.75rem"},
      s.xml_error || "Indique d'abord l'export XML de Rekordbox, puis enregistre."));
  }
  document.getElementById("config-path").textContent = `fichier : ${s.config_path}`;
  showToken(s.token);
}

document.getElementById("rb-filter").addEventListener("input", e => {
  const q = e.target.value.trim().toLowerCase();
  for (const label of checks.querySelectorAll("label")) {
    label.hidden = q !== "" && !label.textContent.toLowerCase().includes(q);
  }
});

form.addEventListener("submit", async e => {
  e.preventDefault();
  if (!form.reportValidity()) return;
  const button = form.querySelector("[type=submit]");
  button.disabled = true;
  try {
    const r = await api("/api/settings", {
      library_path: form.library_path.value,
      xml_path: form.xml_path.value,
      yt_playlists: form.yt_playlists.value,
      max_candidates: form.max_candidates.value,
      discogs_playlists: [...checks.querySelectorAll("input:checked")].map(c => c.value),
    });
    await loadSettings();
    say(r.restart ? "Enregistré. Le nouveau dossier sera utilisé au prochain lancement de mdm web."
                  : "Enregistré.", "ok");
  } catch (err) {
    say(`refusé : ${err.message}`, "error");
  } finally {
    button.disabled = false;
  }
});

// the server opens the Finder dialog (a page never sees real paths), then fills the field
for (const button of form.querySelectorAll("[data-pick]")) {
  button.addEventListener("click", async () => {
    const input = document.getElementById(button.getAttribute("aria-controls"));
    button.disabled = true;
    say("choisis dans la fenêtre du Finder…");
    try {
      const {path} = await api("/api/settings/pick", {kind: button.dataset.pick, start: input.value});
      if (path) {
        input.value = path;
        say("Chemin choisi : clique ENREGISTRER pour le garder.", "ok");
      } else {
        say("");
      }
    } catch (err) {
      say(`erreur : ${err.message}`, "error");
    } finally {
      button.disabled = false;
      input.focus();
    }
  });
}

const tokenInput = document.getElementById("token");
const showButton = document.getElementById("token-show");
showButton.addEventListener("click", () => {
  const shown = tokenInput.type === "text";
  tokenInput.type = shown ? "password" : "text";
  showButton.setAttribute("aria-pressed", String(!shown));
  showButton.textContent = shown ? "AFFICHER" : "MASQUER";
});

tokenForm.addEventListener("submit", async e => {
  e.preventDefault();
  const button = tokenForm.querySelector("[type=submit]");
  button.disabled = true;
  say("vérification auprès de Discogs…");
  try {
    const r = await api("/api/settings/token", {token: tokenInput.value});
    tokenInput.value = "";
    showToken(r.token);
    say(`Token accepté (compte ${r.username}) et enregistré dans le trousseau.`, "ok");
  } catch (err) {
    say(`refusé : ${err.message}`, "error");
  } finally {
    button.disabled = false;
  }
});

// two clicks to delete: no dialog, and no deletion by a stray click
const removeButton = document.getElementById("token-remove");
removeButton.addEventListener("click", async () => {
  if (removeButton.dataset.armed !== "1") {
    removeButton.dataset.armed = "1";
    removeButton.textContent = "CONFIRMER LA SUPPRESSION";
    return;
  }
  delete removeButton.dataset.armed;
  removeButton.textContent = "SUPPRIMER";
  try {
    showToken((await api("/api/settings/token", {remove: true})).token);
    say("Token supprimé du trousseau.", "ok");
  } catch (err) {
    say(`erreur : ${err.message}`, "error");
  }
});
removeButton.addEventListener("blur", () => {
  delete removeButton.dataset.armed;
  removeButton.textContent = "SUPPRIMER";
});

const loaders = {
  collection: async () => renderCollection(await api("/api/stats")),
  yt: loadYt,
  discogs: loadDiscogs,
  settings: loadSettings,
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
if (location.hash && location.hash !== "#collection") api("/api/stats").then(renderMeta).catch(() => {});
