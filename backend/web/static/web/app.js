"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

// ───────────── shared helpers ─────────────

function csrfToken() {
  return document.cookie.split("; ").find((c) => c.startsWith("csrftoken="))?.split("=")[1] ?? "";
}

async function postForm(url, formData) {
  const resp = await fetch(url, { method: "POST", body: formData, headers: { "X-CSRFToken": csrfToken() } });
  const data = await resp.json().catch(() => ({ detail: `${resp.status} ${resp.statusText}` }));
  if (!resp.ok) throw new Error(errorText(data));
  return data;
}

async function api(url, { method = "GET", body } = {}) {
  const resp = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken() },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (resp.status === 204) return null;
  const data = await resp.json().catch(() => ({ detail: `${resp.status} ${resp.statusText}` }));
  if (!resp.ok) throw Object.assign(new Error(errorText(data)), { status: resp.status, data });
  return data;
}

// DRF errors are {"detail": "..."}, {"field": ["msg", ...]} or, for lists, [{...}, {...}].
function errorText(data) {
  if (typeof data !== "object" || data === null) return String(data);
  if (Array.isArray(data)) return data.map(errorText).filter(Boolean).join(" · ");
  if (data.detail) return data.detail;
  return Object.entries(data).map(([k, v]) => `${k}: ${errorText(v)}`).join(" · ");
}

// navigator.clipboard only exists on secure origins (localhost / HTTPS); fall back for plain-HTTP LAN access.
async function copyText(text) {
  if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text);
  const ta = Object.assign(document.createElement("textarea"), { value: text, readOnly: true });
  ta.style.cssText = "position:fixed;opacity:0";
  document.body.append(ta);
  ta.select();
  const ok = document.execCommand("copy");
  ta.remove();
  if (!ok) throw new Error("Copy failed");
}

function flash(button, text) {
  const original = button.dataset.label ?? button.textContent;
  button.dataset.label = original;
  button.textContent = text;
  clearTimeout(button._flash);
  button._flash = setTimeout(() => (button.textContent = original), 1200);
}

function setMsg(el, text, { error = false, busy = false } = {}) {
  el.classList.toggle("error", error);
  el.innerHTML = "";
  if (busy) el.insertAdjacentHTML("afterbegin", '<span class="spinner"></span>');
  el.append(text);
}

function formatTime(seconds) {
  const s = Math.floor(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function storage(key, value) {
  try {
    if (value === undefined) return localStorage.getItem(key);
    localStorage.setItem(key, value);
  } catch { /* private mode etc. */ }
}

// ───────────── navigation ─────────────

// Opening a module wakes its model service so it is (nearly) ready by the time it's used.
const TAB_SERVICE = { speech: "stt", vision: "vision", audio: "stems" };

// Every module has an address, /#/<name>, so reload, bookmarks and the back button work. The slash keeps the
// browser from scrolling to an element whose id happens to match.
const currentTab = () => location.hash.replace(/^#\/?/, "") || "home";

function showTab(name) {
  if (!$$(".panel").some((p) => p.id === `tab-${name}`)) name = "home";
  document.title = "Toolbox";
  $$(".nav-link[data-tab]").forEach((link) => {
    if (link.dataset.tab !== name) return link.removeAttribute("aria-current");
    link.setAttribute("aria-current", "page");
    link.scrollIntoView({ block: "nearest", inline: "center" }); // narrow screens: the sidebar scrolls sideways
    if (name !== "home") document.title = `${link.textContent.trim()} · Toolbox`;
  });
  $$(".panel").forEach((p) => (p.hidden = p.id !== `tab-${name}`));
  wake(TAB_SERVICE[name]);
  if (name === "snippets") loadSnippets();
  document.dispatchEvent(new CustomEvent("tabshown", { detail: name }));
}

window.addEventListener("hashchange", () => {
  showTab(currentTab());
  window.scrollTo(0, 0);
  // Into the module, so the keyboard (studio shortcuts, Tab) doesn't stay on the link that was clicked.
  $(".panel:not([hidden]) h1").focus({ preventScroll: true });
});

// ───────────── service health ─────────────

// Docker state per on-demand service: running, exited, created, missing, unmanaged (no Docker control), unknown.
const serviceState = {};
const STOPPED = ["exited", "created", "dead"];
const STATUS_TEXT = { ok: "Ready", loading: "Starting…", off: "Stopped", down: "Unavailable" };

// A service shows up twice: on its overview card and in its module's header.
const serviceRows = (service) => $$(`.service[data-service="${service}"]`);

function paintService(service, status, { text = STATUS_TEXT[status], title = "", action = "", busy = false } = {}) {
  for (const row of serviceRows(service)) {
    row.dataset.status = status;
    row.title = title;
    row.querySelector(".service-state").textContent = text;
    const button = row.querySelector("button");
    button.hidden = !action;
    button.disabled = busy;
    button.dataset.action = action;
    button.textContent = action === "stop" ? "Stop" : "Start";
    button.setAttribute("aria-label", `${button.textContent} ${row.querySelector(".service-name").textContent}`);
  }
  paintNav();
}

// The sidebar has one dot per module: the liveliest state among its services.
function paintNav() {
  $$(".nav-link[data-tab]").forEach((link) => {
    const states = $$(`#tab-${link.dataset.tab} > .module-head .service`).map((row) => row.dataset.status);
    const status = ["loading", "ok", "off", "down"].find((s) => states.includes(s));
    if (!status) return;
    link.dataset.status = status;
    link.title = STATUS_TEXT[status];
  });
}

let healthTimer;
async function pollHealth() {
  let health = null;
  try {
    health = await (await fetch("/api/health/")).json();
  } catch { /* backend unreachable */ }
  let anyLoading = false;
  for (const service of ["stt", "vision", "stems", "voice", "vault", "disk"]) {
    const info = health?.[service];
    const state = info?.state;
    if (state) serviceState[service] = state;
    const off = STOPPED.includes(state);
    const loading = !info?.ok && (state === "running" || /loading/.test(info?.detail ?? ""));
    anyLoading ||= loading;
    const options = {
      action: state === "running" ? "stop" : off ? "start" : "",
      title: info?.ok ? (info.device ?? info.languages?.join(", ") ?? info.fingerprint ?? "") : info?.detail ?? "unreachable",
    };
    if (off) options.title = "Starts by itself when it's needed";
    else if (state === "missing") {
      options.text = "Not installed";
      options.title = "No container: docker compose --profile ondemand create";
    } else if (service === "disk" && health && !info?.ok) {
      options.text = "Not running";
      options.title = "Start services\\disk-agent\\start-agent.ps1";
    }
    paintService(service, info?.ok ? "ok" : off ? "off" : loading ? "loading" : "down", options);
  }
  if (health?.stt?.languages) fillLanguages(health.stt.languages, health.stt.default);
  if (health) document.dispatchEvent(new CustomEvent("health", { detail: health }));
  clearTimeout(healthTimer);
  // Poll quickly while a service boots; slowly otherwise, to notice idle shutdowns.
  healthTimer = setTimeout(pollHealth, anyLoading ? 3_000 : 30_000);
}

async function controlService(service, action) {
  paintService(service, "loading", { text: action === "stop" ? "Stopping…" : "Starting…", action, busy: true });
  let failure = "";
  try {
    serviceState[service] = (await api(`/api/services/${service}/${action}/`, { method: "POST" })).state;
  } catch (err) {
    if (err.status !== 404) failure = err.message; // 404: Docker control disabled
  }
  await pollHealth();
  if (failure) serviceRows(service).forEach((row) => (row.title = failure));
}

function wake(service) {
  if (service && !["running", "missing", "unmanaged"].includes(serviceState[service])) controlService(service, "start");
}

$$(".service button").forEach((button) =>
  button.addEventListener("click", () => controlService(button.closest(".service").dataset.service, button.dataset.action)),
);

function fillLanguages(languages, fallback) {
  const select = $("#language");
  if (select.options.length > 1) return;
  const saved = storage("language") || fallback;
  select.innerHTML = languages.map((l) => `<option value="${l}">${l.toUpperCase()}</option>`).join("");
  if (languages.includes(saved)) select.value = saved;
}
$("#language").addEventListener("change", (e) => storage("language", e.target.value));

// ───────────── speech to text ─────────────

const speech = {
  mic: $("#mic"),
  recordBtn: $("#record"),
  allowBtn: $("#mic-allow"),
  level: $("#level"),
  timer: $("#timer"),
  msg: $("#speech-msg"),
  transcript: $("#transcript"),
  playback: $("#playback"),
  recorder: null,
  stream: null,
  audioCtx: null,
  startedAt: 0,
  tick: null,
};

const MIME_TYPES = [
  ["audio/webm;codecs=opus", "webm"],
  ["audio/ogg;codecs=opus", "ogg"],
  ["audio/mp4", "m4a"],
  ["audio/webm", "webm"],
];

async function listMicrophones() {
  if (!navigator.mediaDevices?.getUserMedia) {
    speech.mic.innerHTML = "<option>Not available</option>";
    setMsg(speech.msg, "Microphone access needs a secure origin: open the page via http://localhost or HTTPS.", { error: true });
    return;
  }
  const devices = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "audioinput");
  // Browsers hide device labels until the page has been granted microphone access once.
  const hasLabels = devices.some((d) => d.label);
  speech.allowBtn.hidden = hasLabels || devices.length === 0;
  if (devices.length === 0) {
    speech.mic.innerHTML = "<option>No microphone found</option>";
    speech.mic.disabled = true;
    speech.recordBtn.disabled = true;
    return;
  }
  const saved = storage("mic");
  speech.mic.innerHTML = devices
    .map((d, i) => `<option value="${d.deviceId}">${d.label || `Microphone ${i + 1}`}</option>`)
    .join("");
  if (devices.some((d) => d.deviceId === saved)) speech.mic.value = saved;
  speech.mic.disabled = !hasLabels;
  speech.recordBtn.disabled = false;
}

async function requestMicAccess() {
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    stream.getTracks().forEach((t) => t.stop());
    setMsg(speech.msg, "");
  } catch (err) {
    setMsg(speech.msg, `Microphone access denied: ${err.message}`, { error: true });
  }
  await listMicrophones();
}

speech.allowBtn.addEventListener("click", requestMicAccess);
$("#mic-refresh").addEventListener("click", listMicrophones);
speech.mic.addEventListener("change", () => storage("mic", speech.mic.value));
navigator.mediaDevices?.addEventListener?.("devicechange", listMicrophones);
listMicrophones();

async function startRecording() {
  const deviceId = speech.mic.disabled ? undefined : speech.mic.value;
  try {
    speech.stream = await navigator.mediaDevices.getUserMedia({
      audio: deviceId ? { deviceId: { exact: deviceId } } : true,
    });
  } catch (err) {
    setMsg(speech.msg, `Could not open microphone: ${err.message}`, { error: true });
    return;
  }
  if (speech.mic.disabled) listMicrophones(); // first grant: labels are available now

  const [mimeType, ext] = MIME_TYPES.find(([m]) => MediaRecorder.isTypeSupported(m)) ?? ["", "webm"];
  const chunks = [];
  speech.recorder = new MediaRecorder(speech.stream, mimeType ? { mimeType } : {});
  speech.recorder.ondataavailable = (e) => e.data.size && chunks.push(e.data);
  speech.recorder.onstop = () => {
    const blob = new Blob(chunks, { type: speech.recorder.mimeType || mimeType });
    speech.playback.src = URL.createObjectURL(blob);
    speech.playback.hidden = false;
    transcribe(new File([blob], `recording.${ext}`, { type: blob.type }));
  };
  speech.recorder.start(250);

  startMeter(speech.stream);
  speech.startedAt = performance.now();
  speech.timer.textContent = "0:00";
  speech.tick = setInterval(() => {
    speech.timer.textContent = formatTime((performance.now() - speech.startedAt) / 1000);
  }, 250);
  speech.recordBtn.setAttribute("aria-pressed", "true");
  speech.recordBtn.querySelector(".label").textContent = "Stop";
  speech.mic.disabled = true;
  setMsg(speech.msg, "Recording…");
}

function stopRecording() {
  speech.recorder?.state === "recording" && speech.recorder.stop();
  speech.stream?.getTracks().forEach((t) => t.stop());
  speech.audioCtx?.close();
  clearInterval(speech.tick);
  speech.level.style.width = "0";
  speech.recordBtn.setAttribute("aria-pressed", "false");
  speech.recordBtn.querySelector(".label").textContent = "Record";
  speech.mic.disabled = false;
}

function startMeter(stream) {
  speech.audioCtx = new AudioContext();
  const analyser = speech.audioCtx.createAnalyser();
  analyser.fftSize = 512;
  speech.audioCtx.createMediaStreamSource(stream).connect(analyser);
  const data = new Uint8Array(analyser.fftSize);
  const draw = () => {
    if (speech.audioCtx.state === "closed") return;
    analyser.getByteTimeDomainData(data);
    const peak = data.reduce((max, v) => Math.max(max, Math.abs(v - 128)), 0) / 128;
    speech.level.style.width = `${Math.min(100, peak * 140)}%`;
    requestAnimationFrame(draw);
  };
  draw();
}

speech.recordBtn.addEventListener("click", () => {
  speech.recorder?.state === "recording" ? stopRecording() : startRecording();
});

$("#audio-file").addEventListener("change", (e) => {
  const file = e.target.files[0];
  if (!file) return;
  speech.playback.src = URL.createObjectURL(file);
  speech.playback.hidden = false;
  transcribe(file);
  e.target.value = "";
});

async function transcribe(file) {
  const form = new FormData();
  form.append("audio", file);
  const language = $("#language").value;
  if (language) form.append("language", language);

  speech.recordBtn.disabled = true;
  const cold = serviceState.stt && serviceState.stt !== "running";
  setMsg(speech.msg, cold ? "Starting speech service and transcribing…" : "Transcribing…", { busy: true });
  try {
    const result = await postForm("/api/stt/transcribe/", form);
    if (result.text) {
      insertAtCursor(speech.transcript, result.text);
      setMsg(speech.msg, `Transcribed ${result.duration_s.toFixed(1)} s of audio (${result.language}).`);
    } else {
      setMsg(speech.msg, "No speech recognised.", { error: true });
    }
  } catch (err) {
    setMsg(speech.msg, err.message, { error: true });
  } finally {
    speech.recordBtn.disabled = false;
  }
}

// Insert at the caret (or replace the selection), keeping words separated by a space.
function insertAtCursor(textarea, text) {
  const { selectionStart: start, selectionEnd: end, value } = textarea;
  const before = value.slice(0, start);
  const sep = before && !/\s$/.test(before) ? " " : "";
  textarea.setRangeText(sep + text, start, end, "end");
  textarea.focus();
}

$("#copy").addEventListener("click", async () => {
  await copyText(speech.transcript.value);
  setMsg(speech.msg, "Copied to clipboard.");
});
$("#clear").addEventListener("click", () => {
  speech.transcript.value = "";
  speech.transcript.focus();
});

// ───────────── image tools ─────────────

const vision = {
  file: null,
  background: null,
  mode: "matte",
  drop: $("#drop"),
  img: $("#preview-img"),
  overlay: $("#overlay"),
  form: $("#vision-form"),
  run: $("#run"),
  msg: $("#vision-msg"),
  outputs: $("#outputs"),
};

const OUTPUT_LABELS = {
  alpha: "Alpha map",
  cutout: "Cutout",
  foreground_mask: "Foreground mask",
  background_mask: "Background mask",
  edited: "Edited",
};

function setImage(file) {
  if (!file?.type.startsWith("image/")) return;
  vision.file = file;
  vision.img.src = URL.createObjectURL(file);
  $("#drop-empty").hidden = true;
  $("#preview").hidden = false;
  vision.overlay.innerHTML = "";
  vision.run.disabled = false;
}

$("#image-file").addEventListener("change", (e) => setImage(e.target.files[0]));
vision.drop.addEventListener("dragover", (e) => { e.preventDefault(); vision.drop.classList.add("over"); });
vision.drop.addEventListener("dragleave", () => vision.drop.classList.remove("over"));
vision.drop.addEventListener("drop", (e) => {
  e.preventDefault();
  vision.drop.classList.remove("over");
  setImage(e.dataTransfer.files[0]);
});
document.addEventListener("paste", (e) => {
  const item = [...(e.clipboardData?.items ?? [])].find((i) => i.type.startsWith("image/"));
  if (item && !$("#tab-vision").hidden) setImage(item.getAsFile());
});

function updateFields() {
  const op = $("#operation").value;
  $$("[data-for]").forEach((el) => {
    const forMode = el.dataset.for.split(" ").includes(vision.mode);
    const forOp = !el.dataset.op || el.dataset.op === op;
    el.hidden = !(forMode && forOp);
  });
}
$$(".segmented button").forEach((b) =>
  b.addEventListener("click", () => {
    vision.mode = b.dataset.mode;
    $$(".segmented button").forEach((x) => x.setAttribute("aria-checked", String(x === b)));
    updateFields();
  }),
);
$("#operation").addEventListener("change", updateFields);
$("#blur").addEventListener("input", (e) => ($("#blur-out").textContent = e.target.value));
$("#background").addEventListener("change", (e) => {
  vision.background = e.target.files[0] ?? null;
  $("#bg-label").textContent = vision.background ? vision.background.name : "Or background image…";
});
updateFields();

vision.form.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!vision.file) return;

  const form = new FormData();
  form.append("image", vision.file);
  let url;
  if (vision.mode === "analyze") {
    const task = $("#task").value;
    const query = $("#aquery").value.trim();
    form.append("task", task);
    form.append("query", task === "detection" ? query.split(",").map((s) => s.trim()).filter(Boolean).join("\n") : query);
    url = "/api/vision/analyze/";
  } else {
    form.append("query", $("#query").value.trim() || "the main subject");
    url = `/api/vision/${vision.mode}/`;
    if (vision.mode === "edit") {
      const op = $("#operation").value;
      form.append("operation", op);
      if (op === "replace_background") {
        vision.background ? form.append("background", vision.background) : form.append("color", $("#color").value);
      }
      if (op === "blur_background") form.append("blur_radius", $("#blur").value);
    }
  }

  vision.run.disabled = true;
  const started = performance.now();
  const label = serviceState.vision && serviceState.vision !== "running" ? "Starting vision service…" : "Running…";
  const tick = setInterval(() => {
    setMsg(vision.msg, `${label} ${formatTime((performance.now() - started) / 1000)}`, { busy: true });
  }, 500);
  setMsg(vision.msg, label, { busy: true });
  try {
    renderResult(await postForm(url, form));
    setMsg(vision.msg, "");
  } catch (err) {
    setMsg(vision.msg, err.message, { error: true });
  } finally {
    clearInterval(tick);
    vision.run.disabled = false;
  }
});

function renderResult(job) {
  const { result = {}, output_urls: urls = {} } = job;
  $("#latency").textContent = result.latency_s ? `model ${result.latency_s.toFixed(1)} s` : "";

  vision.outputs.innerHTML = "";
  for (const [name, href] of Object.entries(urls)) {
    const label = OUTPUT_LABELS[name] ?? name.replace(/_/g, " ");
    const fig = document.createElement("figure");
    fig.className = "output";
    fig.innerHTML = `<div class="img"><img alt=""></div>
      <figcaption><span></span><a download>Download</a></figcaption>`;
    fig.querySelector("img").src = href;
    fig.querySelector("img").alt = label;
    fig.querySelector("span").textContent = label;
    fig.querySelector("a").href = href;
    fig.querySelector("a").download = `${job.id}_${name}.png`;
    vision.outputs.append(fig);
  }

  const detections = result.detections ?? [];
  if (!vision.outputs.children.length) {
    const p = document.createElement("p");
    p.className = "empty";
    p.textContent = detections.length ? `${detections.length} found, boxes drawn on the image.` : "No image output for this task.";
    vision.outputs.append(p);
  }
  drawDetections(detections, result.width, result.height);

  $("#raw").hidden = !result.response;
  $("#raw-text").textContent = result.response ?? "";
}

function drawDetections(detections, width, height) {
  const svg = vision.overlay;
  svg.innerHTML = "";
  if (!detections.length || !width) return;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const ns = "http://www.w3.org/2000/svg";
  const scale = width / vision.img.clientWidth; // keep label text a constant on-screen size
  for (const { label, box: [x1, y1, x2, y2] } of detections) {
    const rect = document.createElementNS(ns, "rect");
    Object.entries({ x: x1, y: y1, width: x2 - x1, height: y2 - y1 }).forEach(([k, v]) => rect.setAttribute(k, v));
    const text = document.createElementNS(ns, "text");
    text.setAttribute("x", x1 + 4 * scale);
    text.setAttribute("y", y1 + 16 * scale);
    text.setAttribute("font-size", 14 * scale);
    text.setAttribute("stroke-width", 3 * scale);
    text.textContent = label;
    svg.append(rect, text);
  }
}

// ───────────── snippets ─────────────

const snip = {
  list: $("#snippets"),
  msg: $("#snip-msg"),
  search: $("#snip-search"),
  items: [],
  loaded: false,
  editing: null, // snippet id, "new" or null
  pendingImport: null,
};

async function loadSnippets({ force = false } = {}) {
  if (snip.loaded && !force) return;
  setMsg(snip.msg, "Decrypting…", { busy: true });
  try {
    snip.items = await api("/api/snippets/");
    snip.loaded = true;
    $("#snip-login").hidden = true;
    $("#snip-toolbar").hidden = false;
    setMsg(snip.msg, "");
  } catch (err) {
    const needsLogin = err.status === 401 || err.status === 403;
    $("#snip-login").hidden = !needsLogin;
    $("#snip-toolbar").hidden = needsLogin;
    snip.items = [];
    setMsg(snip.msg, needsLogin ? "" : err.message, { error: !needsLogin });
  }
  renderSnippets();
}

function renderSnippets() {
  const q = snip.search.value.trim().toLowerCase();
  const visible = snip.items.filter((s) => !q || [s.title, s.language, s.content].some((v) => v.toLowerCase().includes(q)));
  snip.list.replaceChildren(
    ...(snip.editing === "new" ? [snippetEditor()] : []),
    ...visible.map((s) => (snip.editing === s.id ? snippetEditor(s) : snippetView(s))),
  );
  if (!snip.list.children.length && snip.loaded) {
    const p = document.createElement("p");
    p.className = "empty";
    p.textContent = q ? "No snippet matches." : "No snippets yet.";
    snip.list.append(p);
  }
  $("#snip-languages").replaceChildren(
    ...[...new Set(snip.items.map((s) => s.language).filter(Boolean))].sort().map((l) => new Option(l)),
  );
}

async function copied(text) {
  try {
    await copyText(text);
    return "Copied";
  } catch {
    return "Failed";
  }
}

function snippetView(s) {
  const card = $("#snip-view").content.firstElementChild.cloneNode(true);
  card.querySelector(".snippet-title").textContent = s.title;
  card.querySelector(".badge").textContent = s.language;
  card.querySelector(".badge").hidden = !s.language;
  card.classList.toggle("locked", Boolean(s.locked));
  if (s.locked) card.title = "Encrypted with another server's key. Import it from an export instead.";

  // One row per line; hovering a row reveals its copy button.
  const lines = s.content.replace(/\n$/, "").split("\n");
  const code = card.querySelector(".code");
  code.hidden = Boolean(s.locked);
  code.append(...lines.map((line, i) => {
    const row = document.createElement("div");
    row.className = "line";
    row.innerHTML = '<span class="ln"></span><code></code><button class="copy-line" title="Copy this line">Copy</button>';
    row.querySelector(".ln").textContent = i + 1;
    row.querySelector("code").textContent = line || "​"; // keep empty lines their height
    row.querySelector("button").addEventListener("click", async (e) => flash(e.currentTarget, await copied(line)));
    return row;
  }));

  const [copyBtn, editBtn, deleteBtn] = ["copy", "edit", "delete"].map((a) => card.querySelector(`[data-act="${a}"]`));
  copyBtn.hidden = editBtn.hidden = Boolean(s.locked);
  copyBtn.addEventListener("click", async () => flash(copyBtn, await copied(s.content)));
  editBtn.addEventListener("click", () => editSnippet(s.id));
  deleteBtn.addEventListener("click", () => deleteSnippet(s));
  return card;
}

function snippetEditor(s = { title: "", language: "", content: "" }) {
  const form = $("#snip-edit").content.firstElementChild.cloneNode(true);
  for (const name of ["title", "language", "content"]) form.elements[name].value = s[name];
  const msg = form.querySelector(".hint");
  form.querySelector('[data-act="cancel"]').addEventListener("click", () => editSnippet(null));
  form.elements.content.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) form.requestSubmit();
  });
  form.addEventListener("keydown", (e) => e.key === "Escape" && editSnippet(null));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = {
      title: form.elements.title.value.trim(),
      language: form.elements.language.value.trim(),
      content: form.elements.content.value,
    };
    form.querySelectorAll("button").forEach((b) => (b.disabled = true));
    setMsg(msg, "Encrypting…", { busy: true });
    try {
      const saved = s.id
        ? await api(`/api/snippets/${s.id}/`, { method: "PUT", body })
        : await api("/api/snippets/", { method: "POST", body });
      snip.items = [saved, ...snip.items.filter((x) => x.id !== saved.id)];
      snip.editing = null;
      renderSnippets();
    } catch (err) {
      setMsg(msg, err.message, { error: true });
      form.querySelectorAll("button").forEach((b) => (b.disabled = false));
    }
  });
  requestAnimationFrame(() => form.elements[s.id ? "content" : "title"].focus());
  return form;
}

function editSnippet(id) {
  snip.editing = id;
  renderSnippets();
}

async function deleteSnippet(s) {
  if (!confirm(`Delete "${s.title}"? This cannot be undone.`)) return;
  try {
    await api(`/api/snippets/${s.id}/`, { method: "DELETE" });
    snip.items = snip.items.filter((x) => x.id !== s.id);
    renderSnippets();
  } catch (err) {
    setMsg(snip.msg, err.message, { error: true });
  }
}

$("#snip-new").addEventListener("click", () => editSnippet("new"));
snip.search.addEventListener("input", renderSnippets);

// --- export / import ---

function downloadJson(name, data) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

$$("dialog [data-act=close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));

$("#snip-export").addEventListener("click", () => {
  $("#export-form").reset();
  setMsg($("#export-msg"), "");
  $("#export-dialog").showModal();
});

$("#export-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const passphrase = $("#export-pass").value;
  const msg = $("#export-msg");
  if (passphrase !== $("#export-pass2").value) return setMsg(msg, "Passphrases don't match.", { error: true });
  if (!passphrase && !confirm("Export without a passphrase? Every snippet will be readable in plain text.")) return;
  setMsg(msg, "Exporting…", { busy: true });
  try {
    const { document: doc, skipped } = await api("/api/snippets/export/", { method: "POST", body: { passphrase } });
    downloadJson(`snippets-${new Date().toISOString().slice(0, 10)}${doc.encrypted ? "" : "-PLAINTEXT"}.json`, doc);
    $("#export-dialog").close();
    setMsg(snip.msg, `Exported ${doc.count} snippet${doc.count === 1 ? "" : "s"}${doc.encrypted ? ", encrypted." : " as plaintext."}`
      + (skipped ? ` Skipped ${skipped} locked.` : ""));
  } catch (err) {
    setMsg(msg, err.message, { error: true });
  }
});

$("#snip-import").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  let doc;
  try {
    doc = JSON.parse(await file.text());
  } catch {
    return setMsg(snip.msg, `${file.name} is not a JSON file.`, { error: true });
  }
  if (doc?.format !== "toolbox-snippets") return setMsg(snip.msg, `${file.name} is not a snippets export.`, { error: true });
  if (!doc.encrypted) return importSnippets(doc).catch(() => {});

  snip.pendingImport = doc;
  $("#import-form").reset();
  $("#import-info").textContent = `${file.name}: ${doc.count ?? "?"} snippets, exported ${doc.exported_at?.slice(0, 10) ?? "?"}.`;
  setMsg($("#import-msg"), "");
  $("#import-dialog").showModal();
});

$("#import-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  setMsg($("#import-msg"), "Decrypting and re-encrypting…", { busy: true });
  try {
    await importSnippets(snip.pendingImport, $("#import-pass").value);
    $("#import-dialog").close();
  } catch (err) {
    setMsg($("#import-msg"), err.message, { error: true });
  }
});

// The server decrypts the export and re-encrypts every snippet with its own vault key.
async function importSnippets(document, passphrase = "") {
  setMsg(snip.msg, "Importing…", { busy: true });
  try {
    const { imported, skipped } = await api("/api/snippets/import/", { method: "POST", body: { document, passphrase } });
    await loadSnippets({ force: true });
    setMsg(snip.msg, `Imported ${imported} snippet${imported === 1 ? "" : "s"}` + (skipped ? `, ${skipped} already existed.` : "."));
  } catch (err) {
    setMsg(snip.msg, `Import failed: ${err.message}`, { error: true });
    throw err;
  }
}

// ───────────── start ─────────────

showTab(currentTab());
pollHealth();
