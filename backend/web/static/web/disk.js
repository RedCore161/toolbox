"use strict";
// Disk cleanup tab. Talks to /api/disk/*, which proxies the Windows disk agent.
// Uses $, $$, api, setMsg, storage, copied, flash from app.js. Server strings only ever go into
// textContent (via el()), never into innerHTML: paths can contain any character.

// ───────────── state ─────────────

const GB = 1024 ** 3;
const MB = 1024 ** 2;
const TYPES = {
  video: "Video", disk_image: "Disk images / VMs", archive: "Archives", installer: "Installers",
  mail: "Mail archives (PST/OST)", database: "Databases", log: "Logs", ai_model: "AI models",
  audio: "Audio", image: "Images", other: "Other",
};
const ACTION_LABELS = { recycle: "Recycle", zip: "Zip & replace", move: "Move" };
const STATE_LABELS = { queued: "Queued", running: "Running", done: "Done", failed: "Failed", cancelled: "Cancelled" };
const ACTIVE = ["queued", "running"];
const TOKEN_MISMATCH = "Disk agent token mismatch — set the same DISK_AGENT_TOKEN in .env for both, then restart the agent "
  + "and recreate the backend (docker compose up -d backend).";
const MAYBE_QUEUED = "The agent may still be checking the selection — watch the jobs list before trying again.";
const NOT_LOCAL = "Cleanup actions only work on the PC itself.";

const disk = {
  status: null, // {can_act, local_url, agent}
  summary: null,
  winsKey: "",
  files: { items: [], total: 0, sort: "size", desc: true, seq: 0 },
  filter: { type: "", safety: "", q: "", age: "", dupes: false, folder: "" },
  view: "all", // "all" | "selected"
  trail: [], // breadcrumb of opened folders: [{path, name}], "" = the scan roots
  selection: new Map(), // path -> {size, kind: "file" | "folder", row}
  jobs: [],
  jobsCursor: null, // from the last jobs/ answer; with it the agent only sends what changed since
  watched: new Set(), // ids of jobs this page saw queued or running
  finished: [], // jobs that finished while watched, shown until dismissed
  destinations: [],
  pollTimer: null,
  retryDelay: 1000, // doubled before each retry after a failed load or poll: 2 s, 4 s, … 30 s
  failing: false, // the retry message is showing
  refreshFailing: false,
  seenScan: null, // {state, finished_at} of the last rendered summary, to notice finished scans
  awaitJobUntil: 0, // keep polling until then: a submit timed out, its job may still show up
};

const msg = $("#disk-msg");
const dialog = { el: $("#disk-dialog"), action: null, items: [], uncertain: false }; // uncertain: a submit may have queued a job

// ───────────── helpers ─────────────

// createElement with props; children may be strings (become text nodes), nodes, arrays, or null/false/"" (skipped).
function el(tag, props = {}, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v;
    else if (k === "dataset") Object.assign(node.dataset, v);
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k in node) node[k] = v;
    else node.setAttribute(k, v);
  }
  node.append(...kids.flat().filter((c) => c !== null && c !== undefined && c !== false && c !== ""));
  return node;
}

function size(bytes) {
  if (bytes >= GB) return `${(bytes / GB).toFixed(1)} GB`;
  return bytes > 0 && bytes < MB ? "< 1 MB" : `${Math.round(bytes / MB)} MB`;
}

function dateText(ts, withTime = false) {
  if (!ts) return "–";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  const day = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  return withTime ? `${day} ${p(d.getHours())}:${p(d.getMinutes())}` : day;
}

function ago(ts) {
  if (!ts) return "never";
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "just now";
  for (const [unit, secs, max] of [["minute", 60, 60], ["hour", 3600, 24], ["day", 86400, 30]]) {
    const n = Math.floor(s / secs);
    if (n < max) return `${plural(n, unit)} ago`;
  }
  return dateText(ts);
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const lower = (p) => p.toLowerCase();
const samePath = (a, b) => lower(a) === lower(b);
const isInside = (path, folder) => lower(path).startsWith(lower(folder).replace(/\\?$/, "\\")) && !samePath(path, folder);
const splitPath = (p) => [p.slice(0, p.lastIndexOf("\\") + 1), p.slice(p.lastIndexOf("\\") + 1)];
const baseName = (p) => splitPath(p.replace(/\\+$/, ""))[1] || p;
const driveOf = (p) => (/^[A-Za-z]:/.exec(p)?.[0] ?? p).toUpperCase();
const typeLabel = (t) => TYPES[t] ?? t;
const typeColor = (t) => `var(--type-${t in TYPES ? t : "other"})`;
const canAct = () => Boolean(disk.status?.can_act);

function parentOf(p) {
  const parent = p.replace(/\\+$/, "").replace(/\\[^\\]*$/, "");
  return /^[A-Za-z]:$/.test(parent) ? `${parent}\\` : parent;
}

function query(params) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== "" && v !== null && v !== undefined) q.set(k, v);
  return q.toString();
}

function codeBlock(lines) {
  const line = (text) => el("div", { class: "line" }, el("code", {}, text || "​"),
    el("button", { type: "button", class: "copy-line", title: "Copy this line",
      onclick: async (e) => flash(e.currentTarget, await copied(text)) }, "Copy"));
  return el("div", {}, el("div", { class: "code" }, lines.map(line)),
    el("button", { type: "button", class: "btn ghost small",
      onclick: async (e) => flash(e.currentTarget, await copied(lines.join("\n"))) }, "Copy all"));
}

// ───────────── api ─────────────

const diskApi = (path, opts) => api(`/api/disk/${path}`, opts);

const isAuthFailure = (err) => err.status === 401 || err.status === 403; // Django login, or the agent token

// Login, token mismatch or agent down: show the login card, the error or the offline card instead of the tab.
function showFailure(err) {
  const tokenMismatch = err.status === 401 && /agent token/.test(err.message);
  const needsLogin = !tokenMismatch && (err.status === 401 || err.status === 403);
  stopPolling();
  $("#disk-login").hidden = !needsLogin;
  $("#disk-offline").hidden = err.status !== 503;
  $("#disk-offline-detail").textContent = err.status === 503 ? err.message : "";
  $("#disk-main").hidden = true;
  disk.failing = false;
  if (needsLogin || err.status === 503) setMsg(msg, "");
  else setMsg(msg, tokenMismatch ? TOKEN_MISMATCH : err.message, { error: true });
}

// Anything else (agent busy past the proxy timeout, a backend error): keep what is shown and try again later.
function retryLater(err, fn) {
  disk.retryDelay = Math.min(30_000, disk.retryDelay * 2);
  disk.failing = true;
  setMsg(msg, err.status === 503 ? "Disk agent not answering, retrying…" : `${err.message} Retrying…`, { error: true });
  clearTimeout(disk.pollTimer);
  disk.pollTimer = setTimeout(fn, disk.retryDelay);
}

function recovered() {
  disk.retryDelay = 1000;
  if (disk.failing) setMsg(msg, "");
  disk.failing = false;
}

const offline = (detail) => Object.assign(new Error(detail ?? "unreachable"), { status: 503, offline: true });

// A request failed with 503: is the agent really down (status/ asks its /health), or just slow?
async function agentDown() {
  try {
    disk.status = await diskApi("status/");
    return !disk.status.agent?.ok;
  } catch {
    return false;
  }
}

async function loadDisk() {
  if ($("#tab-disk").hidden) return; // a retry after the tab was left
  if (!disk.failing) setMsg(msg, "Loading…", { busy: true });
  try {
    disk.status = await diskApi("status/");
    if (!disk.status.agent?.ok) throw offline(disk.status.agent?.detail);
    disk.jobsCursor = null; // opening the tab loads the whole job list once
    const [summary] = await Promise.all([diskApi("summary/"), fetchJobs()]);
    $("#disk-login").hidden = $("#disk-offline").hidden = true;
    $("#disk-main").hidden = false;
    recovered();
    setMsg(msg, "");
    renderSummary(summary, { initial: true });
    const busy = handleJobs();
    await refreshLists();
    if (busy || summary.scan.state !== "idle") schedulePoll();
  } catch (err) {
    if (isAuthFailure(err) || err.offline) showFailure(err);
    else retryLater(err, loadDisk);
  }
}

// The files list, the open folder and (when open) the history.
async function refreshLists() {
  if (!disk.summary?.scan.finished_at) return;
  await Promise.all([loadFiles(), openFolder(disk.trail.at(-1)?.path ?? ""), $("#disk-history").open && loadHistory()]);
}

async function refreshAll() {
  try {
    renderSummary(await diskApi("summary/"));
    await refreshLists();
    if (disk.refreshFailing) setMsg(msg, "");
    disk.refreshFailing = false;
  } catch (err) {
    if (isAuthFailure(err)) return showFailure(err);
    disk.refreshFailing = true;
    setMsg(msg, `${err.message} Retrying…`, { error: true });
    setTimeout(refreshAll, 5000); // own timer: the poll may still be running for other jobs
  }
}

// ───────────── render: summary ─────────────

function renderSummary(s, { initial = false } = {}) {
  disk.summary = s;
  const { drive, scan } = s;
  // A scan finished since the last summary: noticed by its new finished_at, so even a scan that started and
  // ended between two polls counts. loadDisk refreshes the lists itself (initial).
  const seen = disk.seenScan;
  disk.seenScan = { state: scan.state, finished_at: scan.finished_at };
  if (seen && scan.state === "idle" && (seen.state !== "idle" || seen.finished_at !== scan.finished_at)) {
    scanFinished({ newResults: seen.finished_at !== scan.finished_at, refresh: !initial });
  }
  const letter = driveOf(drive.root);
  const thresholdMb = Math.round(s.threshold_bytes / MB);

  $("#disk-drive-label").textContent = `${letter} used`;
  $("#disk-drive").textContent = `${size(drive.used)} / ${size(drive.total)}`;
  $("#disk-free").textContent = `${size(drive.free)} free`;
  $("#disk-free").classList.toggle("low", drive.total > 0 && drive.free / drive.total < 0.1);
  $("#disk-big-label").textContent = `Files over ${thresholdMb} MB`;
  $("#disk-big").textContent = plural(s.big_files.count, "file");
  $("#disk-big-size").textContent = `${size(s.big_files.bytes)} total`;
  $("#disk-files-title").textContent = `Files over ${thresholdMb} MB`;
  $("#disk-reclaim").textContent = `~${size(s.reclaimable_bytes)}`;

  const bin = s.recycle_bin;
  $("#disk-bin").textContent = bin ? `${size(bin.bytes)} / ${size(bin.capacity)}` : "–";
  $("#disk-bin-info").textContent = !bin ? `Recycle Bin unavailable: ${s.recycle_bin_error}`
    : bin.nuke_on_delete ? "Set to delete files immediately" : plural(bin.count, "item");

  const hasScan = Boolean(scan.finished_at);
  const scanning = scan.state !== "idle";
  $("#disk-results").hidden = !hasScan;
  $("#disk-first").hidden = hasScan || scanning;
  $("#disk-first-scan").textContent = `Scan ${letter}`;
  renderScan(scan, hasScan);
  renderTypes();
  renderWins();
  renderHead();
  renderGating();
}

function renderScan(scan, hasScan) {
  const p = scan.progress ?? {};
  const skipped = scan.skipped_folders ? ` · ${plural(scan.skipped_folders, "folder")} skipped (no access)` : "";
  $("#disk-scanned").textContent = hasScan ? `Scanned ${ago(scan.finished_at)}${skipped}` : "Not scanned yet";
  const progress = $("#disk-progress");
  if (scan.state === "scanning") {
    setMsg(progress, `Scanning… ${plural(p.folders ?? 0, "folder")}, ${size(p.bytes ?? 0)}`, { busy: true });
  } else if (scan.state === "hashing") {
    setMsg(progress, `Looking for duplicates… ${size(p.hashed_bytes ?? 0)} of ${size(p.total_bytes ?? 0)}`, { busy: true });
  } else {
    setMsg(progress, "");
  }
  progress.title = p.current ?? "";
  $("#disk-rescan").textContent = hasScan ? "Rescan" : "Scan";
  $("#disk-rescan").disabled = $("#disk-first-scan").disabled = scan.state !== "idle";
  $("#disk-scan-error").hidden = !scan.error;
  $("#disk-scan-error").textContent = scan.error ? `Last scan failed: ${scan.error}` : "";
  $("#disk-atime-note").hidden = scan.atime_reliable || !hasScan;
}

async function startScan() {
  const mb = Math.max(50, Math.round(Number($("#disk-threshold").value) || 250));
  $("#disk-threshold").value = mb;
  storage("disk-threshold", String(mb));
  try {
    await diskApi("scan/", { method: "POST", body: { threshold_mb: mb } });
    setMsg(msg, "");
  } catch (err) {
    setMsg(msg, err.message, { error: true });
  }
  poll();
}

// Refresh the lists and re-check the selection against the new scan: items that are gone or now "keep" leave it.
async function scanFinished({ newResults, refresh }) {
  if (refresh) refreshLists().catch((err) => setMsg(msg, err.message, { error: true }));
  if (!newResults || !disk.selection.size) return;
  const paths = [...disk.selection.keys()];
  try {
    const found = await resolvePaths(paths);
    let removed = 0;
    for (const p of paths) {
      const entry = found.get(p);
      if (entry && entry.row.safety !== "keep") disk.selection.set(p, entry); // fresh size and row
      else if (disk.selection.delete(p)) removed++;
    }
    if (removed) {
      setMsg(msg, `${plural(removed, "selected item")} ${removed === 1 ? "was" : "were"} removed: no longer found or now protected.`);
    }
  } catch {
    disk.selection.clear();
    setMsg(msg, "Selection cleared: the scan results changed.");
  }
  selectionChanged();
}

// ───────────── render: space by type ─────────────

function renderTypes() {
  // Biggest first, "Other" last; each type keeps its colour whatever its rank.
  const types = [...disk.summary.types].sort((a, b) => (a.type === "other") - (b.type === "other"));
  const total = types.reduce((n, t) => n + t.bytes, 0) || 1;
  const current = disk.filter.type;
  const tip = (t) => `${typeLabel(t.type)}: ${size(t.bytes)}, ${plural(t.count, "file")}`;
  const bar = $("#disk-typebar");
  const legend = $("#disk-legend");
  bar.classList.toggle("filtered", Boolean(current));
  legend.classList.toggle("filtered", Boolean(current));
  bar.replaceChildren(...types.map((t) => el("button", {
    type: "button", class: t.type === current ? "on" : "", title: tip(t), "aria-label": tip(t),
    "aria-pressed": String(t.type === current), onclick: () => setTypeFilter(t.type),
    style: `--seg: ${typeColor(t.type)}; flex: ${t.bytes / total} 1 0`,
  })));
  legend.replaceChildren(...(types.length ? types.map((t) => el("button", {
    type: "button", class: t.type === current ? "on" : "", title: `${tip(t)}. Click to filter the list.`,
    "aria-pressed": String(t.type === current), onclick: () => setTypeFilter(t.type), style: `--seg: ${typeColor(t.type)}`,
  }, el("i"), typeLabel(t.type), el("span", {}, size(t.bytes)))) : [el("small", {}, "No files over the threshold.")]));
}

function setTypeFilter(type) {
  disk.filter.type = disk.filter.type === type ? "" : type;
  filtersChanged();
}

// ───────────── render: quick wins ─────────────

function renderWins() {
  const wins = disk.summary.quick_wins;
  const key = JSON.stringify(wins);
  if (key === disk.winsKey) return; // keep expanded cards open while polling
  disk.winsKey = key;
  $("#disk-wins").replaceChildren(...(wins.length ? wins.map(winCard) : [el("p", { class: "empty" }, "Nothing obvious to clean up.")]));
}

function winCard(w) {
  const card = el("div", { class: "win" }, el("b", {}, w.title), el("small", {}, `${plural(w.count, "item")} · ${size(w.bytes)}`));
  if (w.kind === "info") {
    const more = el("div", { class: "stack-tight", hidden: true }, el("p", { class: "hint" }, w.detail), codeBlock(w.commands));
    const toggle = el("button", { type: "button", class: "btn ghost small", "aria-expanded": "false" }, "Show how");
    toggle.addEventListener("click", () => {
      more.hidden = !more.hidden;
      card.classList.toggle("open", !more.hidden);
      toggle.setAttribute("aria-expanded", String(!more.hidden));
      toggle.textContent = more.hidden ? "Show how" : "Hide";
    });
    card.append(toggle, more);
  } else if (w.kind === "filter") {
    card.append(el("small", {}, w.detail), el("button", { type: "button", class: "btn ghost small", onclick: () => applyFilter(w.filter) }, "Review"));
  } else {
    card.append(el("small", {}, w.detail), el("button", { type: "button", class: "btn ghost small", onclick: (e) => selectWin(w, e.currentTarget) }, "Select all"));
  }
  return card;
}

function applyFilter(f) {
  Object.assign(disk.filter, {
    type: f.type ?? "", safety: f.safety ?? "", q: f.q ?? "", folder: f.folder ?? "",
    age: f.min_age_days ? String(f.min_age_days) : "", dupes: Boolean(f.dupes_only),
  });
  filtersChanged();
  scrollToFiles();
}

async function selectWin(w, button) {
  button.disabled = true;
  setMsg(msg, "Selecting…", { busy: true });
  try {
    for (const [path, entry] of await resolvePaths(w.paths)) {
      if (entry.row.safety !== "keep") disk.selection.set(path, entry);
    }
    setMsg(msg, "");
  } catch (err) {
    setMsg(msg, err.message, { error: true });
  } finally {
    button.disabled = false;
  }
  setView("selected");
  selectionChanged();
  scrollToFiles();
}

// Sizes and kinds of paths from a quick-win card: one folder listing per parent folder; a path that is a scan
// root has no listed parent and is looked up as a folder itself. Paths no longer in the scan are left out.
async function resolvePaths(paths) {
  const wanted = new Map(paths.map((p) => [lower(p), p]));
  const found = new Map();
  const take = (row, kind) => {
    const p = wanted.get(lower(row.path));
    if (p !== undefined && !found.has(p)) found.set(p, { size: row.size, kind, row });
  };
  const listing = async (path) => {
    try {
      return await diskApi(`folders/?${query({ path })}`);
    } catch (err) {
      if (err.status === 404) return null;
      throw err;
    }
  };
  await inBatches([...new Set(paths.map(parentOf))], async (parent) => {
    const view = await listing(parent);
    view?.children.forEach((r) => take(r, "folder"));
    view?.files.forEach((r) => take(r, "file"));
  });
  await inBatches(paths.filter((p) => !found.has(p)), async (p) => {
    const view = await listing(p);
    if (view) take(view.folder, "folder");
  });
  return found;
}

async function inBatches(items, fn, n = 4) {
  for (let i = 0; i < items.length; i += n) await Promise.all(items.slice(i, i + n).map(fn));
}

// ───────────── render: folders ─────────────

async function openFolder(path) {
  let view;
  try {
    view = await diskApi(`folders/?${query({ path })}`);
  } catch (err) {
    if (err.status === 404 && path) { // gone since (moved, zipped): back to the top
      disk.trail = [];
      if (disk.filter.folder) { disk.filter.folder = ""; filtersChanged(); }
      return openFolder("");
    }
    throw err;
  }
  const i = disk.trail.findIndex((c) => samePath(c.path, path));
  if (i >= 0) disk.trail.length = i + 1;
  else disk.trail.push({ path, name: path ? view.folder.name || view.folder.path : "Scanned folders" });
  renderFolders(view);
}

async function drill(path) {
  try {
    await openFolder(path);
  } catch (err) {
    return setMsg(msg, err.message, { error: true });
  }
  disk.filter.folder = path;
  filtersChanged();
}

function sizebar(fraction) {
  return el("div", { class: "sizebar" }, el("i", { style: `width: ${Math.max(0, Math.min(1, fraction)) * 100}%` }));
}

function renderFolders(view) {
  const last = disk.trail.length - 1;
  $("#disk-crumbs").replaceChildren(...disk.trail.flatMap((c, i) => [
    i ? el("span", {}, "›") : null,
    el("button", { type: "button", disabled: i === last, onclick: () => drill(c.path) }, c.name),
  ]).filter(Boolean));
  const max = Math.max(1, ...view.children.map((r) => r.size), view.other_bytes);
  const rows = view.children.map((r) => el("div", { class: "folder-row" },
    checkbox(r, "folder"),
    el("button", { type: "button", class: "name", title: `${r.path}\nClick to open and list its files`, onclick: () => drill(r.path) }, r.name || r.path),
    sizebar(r.size / max),
    el("span", { class: "num" }, size(r.size)),
    el("span", { class: "when", title: "Last changed (newest file inside)" }, `changed ${ago(r.newest_mtime)}`)));
  if (view.other_bytes > 0) {
    rows.push(el("div", { class: "folder-row rest" }, el("span"), el("span", {}, "Files directly in this folder"),
      sizebar(view.other_bytes / max), el("span", { class: "num" }, size(view.other_bytes)), el("span")));
  }
  $("#disk-folders").replaceChildren(...(rows.length ? rows : [el("p", { class: "empty" }, "No subfolders.")]));
}

// ───────────── render: big files ─────────────

function filtersChanged() {
  const f = disk.filter;
  $("#disk-f-type").value = f.type;
  $("#disk-f-safety").value = f.safety;
  $("#disk-f-q").value = f.q;
  $("#disk-f-age").value = f.age;
  $("#disk-f-dupes").checked = f.dupes;
  $("#disk-f-folder").hidden = !f.folder;
  $("#disk-f-folder").textContent = `In ${f.folder} ✕`;
  renderTypes();
  setView("all");
  loadFiles();
}

async function loadFiles({ more = false } = {}) {
  const f = disk.filter;
  const seq = ++disk.files.seq;
  const params = query({
    type: f.type, safety: f.safety, folder: f.folder, q: f.q, min_age_days: f.age, dupes_only: f.dupes ? "true" : "",
    sort: disk.files.sort, desc: String(disk.files.desc), offset: more ? disk.files.items.length : 0, limit: 100,
  });
  try {
    const page = await diskApi(`files/?${params}`);
    if (seq !== disk.files.seq) return; // a newer request is under way
    disk.files.items = more ? [...disk.files.items, ...page.items] : page.items;
    disk.files.total = page.total;
    renderFiles();
  } catch (err) {
    if (seq === disk.files.seq) setMsg(msg, err.message, { error: true });
  }
}

const COLUMNS = [["", null], ["Path", "path"], ["Size", "size"], ["Last modified", "mtime"], ["Last opened", "atime"],
  ["Type", null], ["Safety", null], ["", null]];
const showAtime = () => Boolean(disk.summary?.scan.atime_reliable);

function renderHead() {
  const { sort, desc } = disk.files;
  $("#disk-head").replaceChildren(...COLUMNS.filter(([, key]) => key !== "atime" || showAtime()).map(([label, key]) => {
    const sorted = key === sort && disk.view === "all";
    return el("th", sorted ? { "aria-sort": desc ? "descending" : "ascending" } : {},
      key && disk.view === "all"
        ? el("button", { type: "button", class: sorted ? "sorted" : "", onclick: () => sortBy(key) }, label + (sorted ? (desc ? " ↓" : " ↑") : ""))
        : label);
  }));
}

function sortBy(key) {
  if (disk.files.sort === key) disk.files.desc = !disk.files.desc;
  else Object.assign(disk.files, { sort: key, desc: key !== "path" });
  renderHead();
  loadFiles();
}

function setView(view) {
  disk.view = view;
  $$("#disk-files-card .disk-seg button").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.view === view)));
  $("#disk-filters").hidden = view === "selected";
  renderHead();
  renderFiles();
}

function checkbox(row, kind) {
  const keep = row.safety === "keep";
  const box = el("input", {
    type: "checkbox", checked: disk.selection.has(row.path), disabled: keep, dataset: { path: row.path },
    "aria-label": `Select ${row.path}`, onchange: (e) => toggleSelect(row, kind, e.target.checked),
  });
  return keep ? el("span", { title: `Can't be selected: ${row.reason || "protected"}` }, box) : box;
}

function fileRow(row, kind) {
  const [dir, name] = splitPath(row.path);
  const safety = ["safe", "check", "keep"].includes(row.safety) ? row.safety : "check";
  return el("tr", {},
    el("td", {}, checkbox(row, kind)),
    el("td", { class: "path", title: row.path }, el("span", { class: "dir" }, dir), name),
    el("td", { class: "num" }, size(row.size)),
    el("td", {}, dateText(row.mtime ?? row.newest_mtime)),
    showAtime() ? el("td", {}, kind === "file" ? dateText(row.atime) : "–") : null,
    el("td", {}, kind === "folder" ? "Folder" : typeLabel(row.type)),
    el("td", {}, el("span", { class: `tag ${safety}`, title: row.reason || "" }, row.safety)),
    el("td", {}, row.dup_group != null
      ? el("span", { class: "dup", title: "Duplicate: the same content exists elsewhere (same group number)" }, `dup ${row.dup_group}`)
      : null));
}

function renderFiles() {
  const selectedView = disk.view === "selected";
  const rows = selectedView
    ? [...disk.selection.values()].sort((a, b) => b.size - a.size).map((e) => fileRow(e.row, e.kind))
    : disk.files.items.map((r) => fileRow(r, "file"));
  const columns = COLUMNS.length - (showAtime() ? 0 : 1);
  if (!rows.length) {
    rows.push(el("tr", { class: "empty" }, el("td", { colSpan: columns }, selectedView ? "Nothing selected." : "No files match.")));
  }
  $("#disk-rows").replaceChildren(...rows);
  const { items, total } = disk.files;
  $("#disk-count").textContent = selectedView ? plural(disk.selection.size, "item") : `Showing ${items.length} of ${total}`;
  $("#disk-more").hidden = selectedView || items.length >= total;
}

function scrollToFiles() {
  $("#disk-files-card").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ───────────── selection & action bar ─────────────

function toggleSelect(row, kind, on) {
  if (on && row.safety !== "keep") disk.selection.set(row.path, { size: row.size, kind, row });
  else disk.selection.delete(row.path);
  selectionChanged();
}

// Selected paths without those inside another selected folder (the agent processes those once, as the folder).
function topLevel() {
  const paths = [...disk.selection.keys()];
  return paths.filter((p) => !paths.some((q) => isInside(p, q))).map((p) => [p, disk.selection.get(p)]);
}

const totalOf = (items) => items.reduce((n, [, e]) => n + e.size, 0);

function selectionChanged() {
  $$("#tab-disk input[data-path]").forEach((box) => (box.checked = disk.selection.has(box.dataset.path)));
  $("#disk-view-selected").textContent = disk.selection.size ? `Selected (${disk.selection.size})` : "Selected";
  if (disk.view === "selected") renderFiles();
  const top = topLevel();
  $("#disk-bar").hidden = !top.length;
  $("#disk-bar-count").textContent = `${top.length} selected · ${size(totalOf(top))}`;
}

function renderGating() {
  const ok = canAct();
  const bin = disk.summary?.recycle_bin;
  $$("#disk-bar [data-action]").forEach((b) => (b.disabled = !ok || (b.dataset.action === "recycle" && !bin)));
  $("#disk-bar [data-action=recycle]").title = bin ? "" : "Recycle Bin unavailable";
  $("#disk-bar-note").replaceChildren(...(ok || !disk.status ? [] : [`${NOT_LOCAL} Open `,
    el("a", { href: `${disk.status.local_url}#/disk` }, disk.status.local_url), " there."]));
  const empty = $("#disk-empty");
  empty.disabled = !ok || !bin || bin.count === 0;
  empty.title = !ok ? `${NOT_LOCAL} Open ${disk.status?.local_url ?? ""} there.` : !bin ? "Recycle Bin unavailable" : "";
}

// ───────────── dialogs ─────────────

function resetDialog() {
  $("#disk-problems").hidden = true;
  $("#disk-dialog-empty").hidden = true;
  setMsg($("#disk-dialog-msg"), "");
  $("#disk-dialog-notes").textContent = "";
}

function itemList(items) {
  $("#disk-dialog-items").replaceChildren(...items.map(([path, e]) =>
    el("li", {}, el("code", {}, path), el("span", { class: "num" }, e.kind === "folder" ? `folder · ${size(e.size)}` : size(e.size)))));
}

function openAction(action) {
  const items = topLevel();
  if (!items.length) return;
  Object.assign(dialog, { action, items, uncertain: false });
  const n = plural(items.length, "item");
  const total = size(totalOf(items));
  resetDialog();
  $("#disk-dialog-title").textContent = { recycle: "Recycle", zip: "Zip & replace", move: "Move to…" }[action];
  $("#disk-dest").hidden = action !== "move";
  $("#disk-dialog-start").disabled = !canAct();
  itemList(items);
  const lead = $("#disk-dialog-lead");
  if (action === "recycle") {
    setMsg(lead, `Moves ${n} (${total}) to the Recycle Bin. The space comes back when you empty the bin.`);
    const bin = disk.summary?.recycle_bin;
    if (bin) $("#disk-dialog-notes").textContent = `Room left in the Recycle Bin: ${size(Math.max(0, bin.capacity - bin.bytes))}.`;
  } else if (action === "zip") {
    estimateZip(items);
  } else {
    loadDestinations();
  }
  if (!dialog.el.open) dialog.el.showModal();
}

async function estimateZip(items) {
  const lead = $("#disk-dialog-lead");
  const start = $("#disk-dialog-start");
  start.disabled = true;
  setMsg(lead, "Estimating the zip sizes…", { busy: true });
  let est;
  try {
    est = await diskApi("estimate/", { method: "POST", body: { paths: items.map(([p]) => p) } });
  } catch (err) {
    setMsg(lead, "");
    return setMsg($("#disk-dialog-msg"), err.message, { error: true });
  }
  if (dialog.action !== "zip" || dialog.items !== items) return; // dialog reopened meanwhile
  const saves = Math.max(0, est.total_size - est.total_estimated);
  setMsg(lead, `${size(est.total_size)} → about ${size(est.total_estimated)} (saves ${size(saves)})`);
  $("#disk-dialog-items").replaceChildren(...est.items.map((e) => {
    const saving = e.size ? Math.round(100 * (1 - e.estimated / e.size)) : 0;
    return el("li", {},
      el("code", {}, e.path),
      el("span", { class: "num" }, `${size(e.size)} → ~${size(e.estimated)}`),
      el("small", { class: "hint" }, `becomes ${baseName(e.path)}.zip`),
      saving < 10 ? el("span", { class: "warn" }, `expected saving ~${Math.max(0, saving)} %, consider Move instead`) : null,
      /\.(pst|ost)$/i.test(e.path) ? el("span", { class: "warn" }, "Outlook will report this file as missing afterwards.") : null);
  }));
  $("#disk-dialog-notes").textContent = "Each zip is checked before the original is deleted permanently.";
  if (!est.fits) {
    setMsg($("#disk-dialog-msg"), `Not enough free space on ${driveOf(est.items[0]?.path ?? "C:")} for the zips: they need `
      + `about ${size(est.total_estimated)} plus a safety margin, and ${size(est.free_bytes)} is free.`, { error: true });
  }
  start.disabled = !est.fits || !canAct();
}

async function loadDestinations() {
  const select = $("#disk-dest-select");
  select.disabled = true;
  select.replaceChildren(new Option("Checking destinations…", ""));
  $("#disk-dest-folder").value = storage("disk-move-folder") || "";
  updateMoveText();
  try {
    disk.destinations = await diskApi("destinations/");
  } catch (err) {
    disk.destinations = [];
    setMsg($("#disk-dialog-msg"), err.message, { error: true });
  }
  select.replaceChildren(...disk.destinations.map((d) => {
    const option = new Option(d.available ? `${d.label} (${d.path})` : `${d.label}: ${d.reason}`, d.id);
    option.disabled = !d.available;
    option.title = d.available ? d.path : d.reason;
    return option;
  }), new Option("Folder…", "folder"));
  const saved = storage("disk-move-dest");
  const usable = disk.destinations.filter((d) => d.available).map((d) => d.id);
  select.value = saved === "folder" || usable.includes(saved) ? saved : usable[0] ?? "folder";
  select.disabled = false;
  updateMoveText();
}

function moveDestination() {
  const choice = $("#disk-dest-select").value;
  if (choice === "folder") return { id: $("#disk-dest-folder").value.trim(), path: $("#disk-dest-folder").value.trim() };
  const d = disk.destinations.find((x) => x.id === choice);
  return d ? { id: d.id, path: d.path } : { id: "", path: "" };
}

function updateMoveText() {
  if (dialog.action !== "move") return;
  const select = $("#disk-dest-select");
  $("#disk-dest-folder").hidden = select.value !== "folder";
  const dest = moveDestination();
  $("#disk-dialog-lead").textContent = `Copies ${plural(dialog.items.length, "item")} (${size(totalOf(dialog.items))}) `
    + `to ${dest.path || "…"}, checks every copy, then deletes the originals permanently.`;
  $("#disk-dialog-notes").textContent = /^c:/i.test(dest.path) ? "This destination is on C:, so this frees no space." : "";
  $("#disk-dialog-start").disabled = select.disabled || !dest.id || !canAct() || dialog.uncertain;
}

function showProblems(problems) {
  $("#disk-problems").hidden = false;
  $("#disk-problem-list").replaceChildren(...problems.map((p) =>
    el("li", {}, p.path ? el("code", {}, p.path) : el("strong", {}, "Whole selection"), el("span", {}, p.reason))));
  $("#disk-dialog-empty").hidden = !(dialog.action === "recycle" && problems.some((p) => /doesn't fit in the Recycle Bin/.test(p.reason)));
}

async function submitAction(e) {
  e.preventDefault();
  const body = { action: dialog.action, paths: dialog.items.map(([p]) => p) };
  if (dialog.action === "move") {
    body.destination = moveDestination().id;
    storage("disk-move-dest", $("#disk-dest-select").value);
    if ($("#disk-dest-select").value === "folder") storage("disk-move-folder", body.destination);
  }
  const start = $("#disk-dialog-start");
  start.disabled = true;
  $("#disk-problems").hidden = true;
  setMsg($("#disk-dialog-msg"), "Checking every item…", { busy: true });
  try {
    const job = await diskApi("jobs/", { method: "POST", body });
    dialog.el.close();
    disk.watched.add(job.id);
    // A poll may already have brought it, with newer progress: keep that. Otherwise the next poll replaces it.
    if (!disk.jobs.some((j) => j.id === job.id)) disk.jobs = [job, ...disk.jobs];
    renderJobs();
    schedulePoll();
  } catch (err) {
    if (err.status === 503 || err.status === 504 || err.status === undefined) {
      // The proxy (or the network) gave up, but the agent may still be checking and then queue the job:
      // never offer Start again in this dialog, watch the jobs list instead.
      dialog.uncertain = true;
      setMsg($("#disk-dialog-msg"), MAYBE_QUEUED, { error: true });
      disk.awaitJobUntil = Date.now() + 10 * 60_000;
      poll();
      return;
    }
    setMsg($("#disk-dialog-msg"), err.status === 409 && err.data?.problems ? "" : err.message, { error: true });
    if (err.status === 409 && err.data?.problems) showProblems(err.data.problems); // selection stays as it is
    start.disabled = false;
  }
}

function openEmpty() {
  const bin = disk.summary?.recycle_bin;
  if (!bin || !canAct()) return;
  $("#disk-empty-text").textContent = `Permanently deletes ${size(bin.bytes)} (${plural(bin.count, "item")}) in the Recycle Bin `
    + `on ${driveOf(disk.summary.drive.root)}. This can't be undone.`;
  setMsg($("#disk-empty-msg"), "");
  $("#disk-empty-dialog").showModal();
}

async function submitEmpty(e) {
  e.preventDefault();
  const button = e.submitter ?? $("#disk-empty-form [type=submit]");
  button.disabled = true;
  setMsg($("#disk-empty-msg"), "Emptying…", { busy: true });
  try {
    await diskApi("recycle-bin/empty/", { method: "POST" });
    $("#disk-empty-dialog").close();
    renderSummary(await diskApi("summary/"));
    if (dialog.el.open && dialog.action === "recycle" && !dialog.uncertain) openAction("recycle"); // fresh room figure
  } catch (err) {
    setMsg($("#disk-empty-msg"), err.message, { error: true });
  } finally {
    button.disabled = false;
  }
}

// ───────────── jobs & polling ─────────────

// Brings disk.jobs (newest first) up to date: the whole list the first time, afterwards only what changed
// since the cursor. List and cursor always change together, so two polls in flight can't apply a change twice.
async function fetchJobs() {
  const since = disk.jobsCursor;
  const answer = await diskApi(since ? `jobs/?${query({ since })}` : "jobs/");
  if (!answer.full && disk.jobsCursor !== since) return; // another poll got here first, with these changes
  if (!applyJobChanges(answer)) applyJobChanges(await diskApi("jobs/")); // out of step: load it whole
}

// Applies one jobs/ answer to disk.jobs; false (and nothing changed) when it updates a job this page doesn't have.
function applyJobChanges(answer) {
  if (Array.isArray(answer)) { // an agent from before cursors: always the whole list, never a cursor
    disk.jobs = answer;
    disk.jobsCursor = null;
    return true;
  }
  if (answer.full) {
    disk.jobs = answer.jobs;
    disk.jobsCursor = answer.cursor;
    return true;
  }
  const byId = new Map(disk.jobs.map((j) => [j.id, j]));
  for (const id of answer.removed) byId.delete(id);
  for (const j of answer.added) byId.set(j.id, j);
  for (const { results_added: added, ...fields } of answer.updated) {
    const j = byId.get(fields.id);
    if (!j) return false;
    byId.set(j.id, { ...j, ...fields, results: [...j.results, ...added] });
  }
  disk.jobs = [...byId.values()].sort((a, b) => b.created_at - a.created_at);
  disk.jobsCursor = answer.cursor;
  return true;
}

// Tracks the states in disk.jobs; jobs that finish while watched get their results shown and the lists
// refreshed. Returns whether a job is queued or running.
function handleJobs() {
  const jobs = disk.jobs;
  const finished = [];
  for (const j of jobs) {
    if (ACTIVE.includes(j.state)) disk.watched.add(j.id);
    else if (disk.watched.delete(j.id)) finished.push(j);
  }
  if (finished.length) {
    disk.finished = [...finished, ...disk.finished];
    for (const r of finished.flatMap((j) => j.results).filter((r) => r.ok)) {
      for (const p of [...disk.selection.keys()]) if (samePath(p, r.path) || isInside(p, r.path)) disk.selection.delete(p);
    }
    selectionChanged();
    refreshAll();
  }
  renderJobs();
  return jobs.some((j) => ACTIVE.includes(j.state));
}

function renderJobs() {
  const shown = [...disk.jobs.filter((j) => ACTIVE.includes(j.state)), ...disk.finished];
  $("#disk-jobs").hidden = !shown.length;
  $("#disk-jobs").replaceChildren(...shown.map(jobView));
}

function jobView(j) {
  const active = ACTIVE.includes(j.state);
  const pct = j.total_bytes ? Math.min(100, (100 * j.done_bytes) / j.total_bytes) : 0;
  const head = el("div", { class: "row" },
    el("strong", {}, `${ACTION_LABELS[j.action] ?? j.action} · ${plural(j.paths.length, "item")}`),
    el("span", { class: "hint grow" }, `${STATE_LABELS[j.state] ?? j.state} · ${size(j.done_bytes)} of ${size(j.total_bytes)}`),
    active
      ? el("button", { type: "button", class: "btn ghost small", disabled: !canAct(), onclick: () => cancelJob(j.id) }, "Cancel")
      : el("button", { type: "button", class: "btn ghost small", onclick: () => dismissJob(j.id) }, "Dismiss"));
  return el("div", { class: "job" }, head,
    active ? el("div", { class: "meter", role: "progressbar", "aria-valuenow": Math.round(pct), "aria-valuemin": 0, "aria-valuemax": 100 },
      el("div", { style: `width: ${pct}%` })) : null,
    active && j.current ? el("div", { class: "current" }, j.current) : null,
    active ? null : el("ul", {}, j.results.map((r) => el("li", { class: r.ok ? "" : "failed" },
      r.ok ? "✓ " : "✗ ", el("code", {}, r.path || "whole job"),
      r.target ? [" → ", el("code", {}, r.target)] : null,
      ` (${size(r.before)}${r.after !== null && r.after !== undefined ? ` → ${size(r.after)}` : ""})`,
      r.error ? `: ${r.error}` : null))));
}

async function cancelJob(id) {
  try {
    await diskApi(`jobs/${encodeURIComponent(id)}/cancel/`, { method: "POST" });
  } catch (err) {
    setMsg(msg, err.message, { error: true });
  }
  poll();
}

function dismissJob(id) {
  disk.finished = disk.finished.filter((j) => j.id !== id);
  renderJobs();
}

function schedulePoll() {
  clearTimeout(disk.pollTimer);
  disk.pollTimer = setTimeout(poll, 2000);
}

function stopPolling() {
  clearTimeout(disk.pollTimer);
  disk.pollTimer = null;
}

// Every 2 s while a scan or job runs; stops by itself when both are idle. A failed poll keeps the view and
// retries with backoff; only a login/token failure or an agent that is really down replace the tab.
async function poll() {
  stopPolling();
  let summary;
  try {
    [, summary] = await Promise.all([fetchJobs(), diskApi("summary/")]);
  } catch (err) {
    if (isAuthFailure(err)) return showFailure(err);
    if (err.status === 503 && await agentDown()) return showFailure(offline(disk.status?.agent?.detail));
    return retryLater(err, poll);
  }
  recovered();
  renderSummary(summary); // also notices a finished scan
  const jobsBusy = handleJobs();
  if (jobsBusy) disk.awaitJobUntil = 0;
  if (jobsBusy || summary.scan.state !== "idle" || Date.now() < disk.awaitJobUntil) schedulePoll();
}

// ───────────── history ─────────────

async function loadHistory() {
  const body = $("#disk-history-rows");
  let entries;
  try {
    entries = await diskApi("history/");
  } catch (err) {
    return body.replaceChildren(el("tr", { class: "empty" }, el("td", { colSpan: 6 }, err.message)));
  }
  body.replaceChildren(...(entries.length ? entries.map((h) => el("tr", {},
    el("td", {}, dateText(h.at, true)),
    el("td", {}, ACTION_LABELS[h.action] ?? h.action),
    el("td", { class: "path" }, h.path),
    el("td", { class: "path" }, h.target ?? ""),
    el("td", { class: "num" }, `${size(h.before_bytes)} → ${h.after_bytes !== null && h.after_bytes !== undefined ? size(h.after_bytes) : "–"}`),
    h.ok ? el("td", {}, "✓ done") : el("td", { class: "err" }, h.error ?? "failed")))
    : [el("tr", { class: "empty" }, el("td", { colSpan: 6 }, "Nothing done yet."))]));
}

// ───────────── events & start ─────────────

$("#disk-f-type").append(...Object.entries(TYPES).map(([value, label]) => new Option(label, value)));
$("#disk-threshold").value = storage("disk-threshold") || "250";

$("#disk-retry").addEventListener("click", loadDisk);
$("#disk-start-copy").addEventListener("click", async (e) => flash(e.currentTarget, await copied("services\\disk-agent\\start-agent.ps1")));
$("#disk-rescan").addEventListener("click", startScan);
$("#disk-first-scan").addEventListener("click", startScan);
$("#disk-empty").addEventListener("click", openEmpty);
$("#disk-dialog-empty").addEventListener("click", openEmpty);

$("#disk-f-type").addEventListener("change", (e) => { disk.filter.type = e.target.value; filtersChanged(); });
$("#disk-f-safety").addEventListener("change", (e) => { disk.filter.safety = e.target.value; filtersChanged(); });
$("#disk-f-age").addEventListener("change", (e) => { disk.filter.age = e.target.value; filtersChanged(); });
$("#disk-f-dupes").addEventListener("change", (e) => { disk.filter.dupes = e.target.checked; filtersChanged(); });
$("#disk-f-folder").addEventListener("click", () => { disk.filter.folder = ""; filtersChanged(); });
let searchTimer;
$("#disk-f-q").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { disk.filter.q = e.target.value.trim(); filtersChanged(); }, 300);
});
$("#disk-more").addEventListener("click", () => loadFiles({ more: true }));
$$("#disk-files-card .disk-seg button").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));

$$("#disk-bar [data-action]").forEach((b) => b.addEventListener("click", () => openAction(b.dataset.action)));
$("#disk-clear").addEventListener("click", () => { disk.selection.clear(); selectionChanged(); });
$("#disk-dialog-form").addEventListener("submit", submitAction);
$("#disk-dest-select").addEventListener("change", updateMoveText);
$("#disk-dest-folder").addEventListener("input", updateMoveText);
$("#disk-empty-form").addEventListener("submit", submitEmpty);
$("#disk-history").addEventListener("toggle", (e) => e.target.open && loadHistory());

document.addEventListener("tabshown", (e) => e.detail === "disk" && loadDisk());
// The agent came up while the offline card shows: load without waiting for a click.
document.addEventListener("health", (e) => {
  if (!$("#tab-disk").hidden && !$("#disk-offline").hidden && e.detail.disk?.ok) loadDisk();
});
if (!$("#tab-disk").hidden) loadDisk(); // app.js showed the tab before this script ran
