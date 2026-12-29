"use strict";
const $ = (id) => document.getElementById(id);
const modes = [...document.querySelectorAll("[data-mode]")];
let status = null;
let devices = null;
let busy = 0; // requests in flight that change something: polls must not overwrite the controls meanwhile
let polling = false;

async function api(method, path, body) {
  let response;
  try {
    response = await fetch(`/api/${path}`, {
      method,
      headers: { "X-Toolbox": "1", ...(body && { "Content-Type": "application/json" }) },
      body: body && JSON.stringify(body),
    });
  } catch {
    throw new Error("The voice agent is not running. Start services\\voice-agent\\start-agent.ps1.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Request failed (${response.status})`);
  return data;
}

function message(text) {
  $("message").textContent = text || "";
  $("message").hidden = !text;
}

// Runs an action; its error stays visible until the next action.
async function act(work) {
  busy += 1;
  message("");
  try {
    return await work();
  } catch (error) {
    message(error.message);
    return null;
  } finally {
    busy -= 1;
    await poll();
  }
}

const percent = (db) => `${Math.max(0, Math.min(100, ((db + 60) / 60) * 100))}%`;

function render() {
  const { state, live, settings, models } = status;
  const on = state === "on";
  const ready = models === "ready";
  const cable = devices?.default_output;

  $("models").className = `chip ${models === "loading" ? "" : models}`;
  $("models").lastElementChild.textContent = { ready: "Ready", loading: "Loading models…", error: "Models failed" }[models];

  $("power").disabled = !on && !(ready || settings.mode === "original");
  $("power").setAttribute("aria-checked", String(on));
  $("power-label").textContent = on ? "On" : state === "error" ? "Stopped" : "Off";
  $("power-hint").textContent = on
    ? (settings.output || cable ? `Speaking into ${settings.output || cable}.` : "Only you can hear it (listen along).")
    : "The virtual microphone is silent.";
  $("listen").setAttribute("aria-pressed", String(Boolean(settings.monitor)));
  $("listen").textContent = settings.monitor ? "Stop listening" : "Listen along";
  $("listen").disabled = !settings.monitor && !devices?.default_monitor;
  $("listen-hint").textContent = settings.monitor
    ? `You hear it on ${settings.monitor}.`
    : "You don't hear the output yourself.";
  $("not-cable").hidden = !(cable && devices.monitors.includes(settings.output));
  $("not-cable-name").textContent = settings.output || "";
  $("live").hidden = !on;
  if (on) {
    $("latency").textContent = `~${live.latency_ms} ms`;
    $("inference").textContent = settings.mode === "original" ? "–" : `${live.inference_ms} ms`;
    $("dropouts").textContent = live.underruns + live.dropped;
  }
  $("level-in").style.width = on ? percent(live.level_in) : 0;
  $("level-out").style.width = on ? percent(live.level_out) : 0;
  if (status.error || status.model_error) message(status.error || status.model_error);

  if (busy) return;
  modes.forEach((b) => {
    const checked = b.dataset.mode === settings.mode;
    b.setAttribute("aria-checked", String(checked));
    b.tabIndex = checked ? 0 : -1;
  });
  $("voice-field").hidden = settings.mode !== "neural";
  $("voice").value = settings.voice;
  $("voice").querySelector("[value=own]").disabled = !status.own_voice;
  $("own-delete").hidden = !status.own_voice;
  $("own-record").disabled = !ready || status.recording;
  $("test").disabled = status.recording || !(ready || settings.mode === "original");
  if (document.activeElement !== $("volume")) $("volume").value = settings.volume_db;
  $("volume-out").textContent = `${$("volume").value} dB`;
}

function options(select, names, first, value) {
  select.replaceChildren(new Option(first, ""), ...names.map((n) => new Option(n, n)));
  // A saved device that is unplugged stays visible instead of silently becoming another one.
  if (value && !names.includes(value)) select.append(new Option(`${value} (not connected)`, value));
  select.value = value || "";
}

function renderDevices() {
  const s = status.settings;
  options($("input"), devices.inputs, `Automatic (${devices.default_input || "none found"})`, s.input);
  options($("output"), devices.outputs, `Automatic (${devices.default_output || "no virtual microphone"})`, s.output);
  options($("monitor"), devices.monitors, "Off", s.monitor);
  $("no-cable").hidden = Boolean(devices.default_output);
  $("teams").hidden = !devices.teams_device;
  $("teams-device").textContent = devices.teams_device || "";
}

async function poll() {
  if (polling) return;
  polling = true;
  try {
    const first = !status;
    status = await api("GET", "status");
    if (first) await loadDevices();
    render();
  } catch (error) {
    status = null;
    $("models").className = "chip error";
    $("models").lastElementChild.textContent = "Not connected";
    $("power").disabled = true;
    message(error.message);
  } finally {
    polling = false;
  }
}

async function loadDevices() {
  devices = await api("GET", "devices");
  message("");
  renderDevices();
}

const change = (settings) => act(() => api("PUT", "settings", settings));

$("use-cable").addEventListener("click", async () => {
  await change({ output: null });
  if (status) renderDevices();
});

$("listen").addEventListener("click", async () => {
  await change({ monitor: status?.settings.monitor ? null : devices.default_monitor });
  if (status) renderDevices();
});

$("power").addEventListener("click", () => {
  const turnOn = $("power").getAttribute("aria-checked") !== "true";
  act(() => api("POST", turnOn ? "start" : "stop"));
});

modes.forEach((button, i) => {
  button.addEventListener("click", () => change({ mode: button.dataset.mode }));
  button.addEventListener("keydown", (event) => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const next = modes[(i + step + modes.length) % modes.length];
    next.focus();
    next.click();
  });
});

$("voice").addEventListener("change", () => change({ voice: $("voice").value }));
for (const id of ["input", "output", "monitor"]) {
  $(id).addEventListener("change", () => change({ [id]: $(id).value || null }));
}
$("volume").addEventListener("input", () => { $("volume-out").textContent = `${$("volume").value} dB`; });
$("volume").addEventListener("change", () => change({ volume_db: Number($("volume").value) }));
$("refresh").addEventListener("click", () => act(loadDevices));

// Counts down on the button while the agent records.
async function recordWith(button, seconds, path, after) {
  const label = button.textContent;
  const end = Date.now() + seconds * 1000;
  const tick = () => {
    const left = Math.ceil((end - Date.now()) / 1000);
    button.textContent = left > 0 ? `Speak now… ${left}` : "Converting…";
  };
  button.disabled = true;
  tick();
  const timer = setInterval(tick, 200);
  await act(async () => after(await api("POST", path)));
  clearInterval(timer);
  button.textContent = label;
}

$("test").addEventListener("click", () => recordWith($("test"), 6, "test", () => {
  const stamp = Date.now();
  $("test-output").src = `/api/test/output.wav?${stamp}`;
  $("test-input").src = `/api/test/input.wav?${stamp}`;
  $("test-result").hidden = false;
  $("test-output").play().catch(() => {}); // the browser may block autoplay; the player is there
}));

$("own-record").addEventListener("click", () => recordWith($("own-record"), 12, "own-voice", async () => {
  await api("PUT", "settings", { voice: "own" });
}));
$("own-delete").addEventListener("click", () => {
  if (confirm("Delete the recording of your voice?")) act(() => api("DELETE", "own-voice"));
});

poll();
setInterval(() => { if (!document.hidden) poll(); }, 200);
document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
