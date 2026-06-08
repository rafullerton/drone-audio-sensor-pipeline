"use strict";
// Review SPA (vanilla, no build step). Three capabilities, mirroring QST:
//   1. Live spectral streaming — decode pushed FLAC bursts + client-side FFT.
//   2. Detection browse / map / timeseries.
//   3. Signature library CRUD.
// Production would swap this for the Vite/React bundle (see server.py note).

const $ = (s) => document.querySelector(s);
const api = (p, opts) => fetch(p, opts).then((r) => (r.ok ? r.json() : Promise.reject(r)));

// ---- view switching ----
document.querySelectorAll("nav button").forEach((b) =>
  b.addEventListener("click", () => {
    document.querySelectorAll("nav button").forEach((x) => x.classList.remove("active"));
    document.querySelectorAll(".view").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    $("#view-" + b.dataset.view).classList.add("active");
  })
);

// ======================================================================
// 1. LIVE SPECTRAL STREAMING
// ======================================================================
// Minimal radix-2 Cooley–Tukey FFT (magnitudes only). N must be a power of 2.
function fft(re, im) {
  const n = re.length;
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) { [re[i], re[j]] = [re[j], re[i]]; [im[i], im[j]] = [im[j], im[i]]; }
  }
  for (let len = 2; len <= n; len <<= 1) {
    const ang = (-2 * Math.PI) / len;
    const wr = Math.cos(ang), wi = Math.sin(ang);
    for (let i = 0; i < n; i += len) {
      let cwr = 1, cwi = 0;
      for (let k = 0; k < len / 2; k++) {
        const a = i + k, b = i + k + len / 2;
        const tr = re[b] * cwr - im[b] * cwi, ti = re[b] * cwi + im[b] * cwr;
        re[b] = re[a] - tr; im[b] = im[a] - ti;
        re[a] += tr; im[a] += ti;
        const ncwr = cwr * wr - cwi * wi; cwi = cwr * wi + cwi * wr; cwr = ncwr;
      }
    }
  }
}

const N = 1024, HOP = 512;            // FFT window + hop
const canvas = $("#spectrogram");
const ctx = canvas.getContext("2d");
let ws = null;
function resizeCanvas() { canvas.width = canvas.clientWidth || 800; }
window.addEventListener("resize", resizeCanvas);
resizeCanvas();

function magColor(m) {
  // log-magnitude → cyan→amber ramp
  const v = Math.max(0, Math.min(1, (Math.log10(m + 1e-6) + 4) / 4));
  const r = Math.round(255 * v), g = Math.round(180 * v), b = Math.round(200 * (1 - v) + 40);
  return `rgb(${r},${g},${b})`;
}

// Roll a canvas left by the number of new FFT frames and draw new columns at
// the right edge. Reusable across the single Live canvas and every Multi tile.
function drawColumnsOn( c, cv, pcm) {
  const frames = Math.max(0, Math.floor((pcm.length - N) / HOP));
  if (frames <= 0) return;
  const h = cv.height, w = cv.width;
  const img = c.getImageData(frames, 0, w - frames, h);
  c.putImageData(img, 0, 0);
  const re = new Float32Array(N), im = new Float32Array(N);
  for (let f = 0; f < frames; f++) {
    const off = f * HOP;
    for (let i = 0; i < N; i++) {
      const win = 0.5 - 0.5 * Math.cos((2 * Math.PI * i) / (N - 1)); // Hann
      re[i] = pcm[off + i] * win; im[i] = 0;
    }
    fft(re, im);
    const x = w - frames + f;
    for (let k = 0; k < N / 2; k++) {
      const m = Math.hypot(re[k], im[k]);
      const y = h - 1 - Math.floor((k / (N / 2)) * h);
      c.fillStyle = magColor(m);
      c.fillRect(x, y, 1, 1);
    }
  }
}

const audioCtx = new (window.AudioContext || window.webkitAudioContext)();
let liveLastBurst = 0, liveLastMeta = null;
async function handleBurst(meta, bytes) {
  try {
    const buf = await audioCtx.decodeAudioData(bytes);     // FLAC/WAV → PCM
    drawColumnsOn(ctx, canvas, buf.getChannelData(0));
    liveLastBurst = Date.now(); liveLastMeta = meta;        // ticker renders status
    drawSigOverlay();                                       // freq bands track the real sample rate
  } catch (e) { /* skip undecodable burst */ }
}

let liveWant = false;  // user intends to be connected (drives auto-reconnect)
function liveConnect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const q = new URLSearchParams();
  if ($("#live-device").value) q.set("device_id", $("#live-device").value);
  if ($("#live-site").value) q.set("site", $("#live-site").value);
  ws = new WebSocket(`${proto}://${location.host}/api/ws/live?${q}`);
  ws.binaryType = "arraybuffer";
  let pending = null;
  ws.onopen = () => { $("#live-connect").textContent = "Disconnect"; refreshLiveSignatures(); };
  ws.onerror = () => { try { ws && ws.close(); } catch (e) {} };
  ws.onclose = () => {
    ws = null;
    if (liveWant) setTimeout(() => { if (liveWant) liveConnect(); }, 2000);  // self-heal cold start / drop
    else { $("#live-connect").textContent = "Connect"; }
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data === "string") { const m = JSON.parse(ev.data); if (m.type === "burst") pending = m; return; }
    if (pending) { handleBurst(pending, ev.data); pending = null; }
  };
}
$("#live-connect").addEventListener("click", () => {
  if (liveWant) { liveWant = false; if (ws) ws.close(); ws = null; $("#live-connect").textContent = "Connect"; $("#live-status").textContent = "idle"; return; }
  liveWant = true; liveLastBurst = 0; liveConnect();
});
// Status ticker: arrival-driven feed → show "last burst Xs ago" so a quiet
// device reads as quiet, not broken.
setInterval(() => {
  if (!liveWant) return;
  if (!ws) { $("#live-status").textContent = "reconnecting…"; return; }
  if (!liveLastBurst) { $("#live-status").textContent = "connected · waiting for audio…"; return; }
  const age = Math.round((Date.now() - liveLastBurst) / 1000);
  const m = liveLastMeta || {};
  $("#live-status").textContent = `● live · last burst ${age}s ago · ${m.device_id || "all"} ${m.sample_rate || ""}Hz`;
}, 1000);

// ---- signature overlay on the Live spectrogram (QST-style) ----
// Signatures are freq-band boxes. The spectrogram Y axis is 0..Nyquist
// (sampleRate/2), so a signature paints a horizontal band at its freq range.
// Drag a box → create a signature with that freq band. Click a band → inspect.
let liveSignatures = [];
const SPEC_W = 1000, SPEC_H = 256;
let sigDrawing = null;
const specNyquist = () => ((liveLastMeta && liveLastMeta.sample_rate) || 8000) / 2;
const connSite = () => ($("#live-site").value || (liveLastMeta && liveLastMeta.site) || "").trim();
const connDevice = () => ($("#live-device").value || (liveLastMeta && liveLastMeta.device_id) || "").trim();
function matchingSigs() {
  const dev = connDevice(), site = connSite();
  if (!dev && !site) return [];
  return liveSignatures.filter((s) => (dev && s.device_id === dev) || (site && s.site === site));
}
function drawSigOverlay() {
  const ov = $("#spec-overlay");
  if (!ov || sigDrawing) return;
  ov.setAttribute("viewBox", `0 0 ${SPEC_W} ${SPEC_H}`);
  ov.setAttribute("preserveAspectRatio", "none");
  if (!$("#sig-overlay-on").checked) { ov.innerHTML = ""; return; }
  const nyq = specNyquist();
  const fy = (f) => SPEC_H * (1 - Math.max(0, Math.min(1, f / nyq)));
  ov.innerHTML = matchingSigs().map((s) => {
    const fmin = s.signal_freq_min || 0, fmax = s.signal_freq_max || nyq;
    const yT = fy(fmax), h = Math.max(2, fy(fmin) - yT);
    const lab = (s.label && s.label.signalType) || "signature";
    return `<g class="sig-g" data-id="${s.id}"><rect class="sig-band" x="0" y="${yT.toFixed(1)}" width="${SPEC_W}" height="${h.toFixed(1)}"></rect>` +
      `<text class="sig-band-label" x="6" y="${(yT + 12).toFixed(1)}">${lab} · ${Math.round(fmin)}–${Math.round(fmax)}Hz</text></g>`;
  }).join("");
  ov.querySelectorAll(".sig-g").forEach((g) => g.addEventListener("click", () => {
    const s = liveSignatures.find((x) => x.id === g.dataset.id);
    if (s) $("#live-status").textContent = `◆ ${s.label?.signalType || "?"} / ${s.label?.sourceType || "?"} · ${Math.round(s.signal_freq_min)}–${Math.round(s.signal_freq_max)}Hz · ${s.site}`;
  }));
}
async function refreshLiveSignatures() {
  try { liveSignatures = await api("/api/signatures"); } catch (e) { /* keep last */ }
  drawSigOverlay();
}
const ovCoords = (e) => {
  const r = $("#spec-overlay").getBoundingClientRect();
  return { x: (e.clientX - r.left) / r.width * SPEC_W, y: (e.clientY - r.top) / r.height * SPEC_H };
};
(function wireSigDraw() {
  const ov = $("#spec-overlay");
  if (!ov) return;
  ov.addEventListener("mousedown", (e) => { sigDrawing = ovCoords(e); });
  window.addEventListener("mousemove", (e) => {
    if (!sigDrawing) return;
    const p = ovCoords(e);
    let r = ov.querySelector(".sig-draw");
    if (!r) { r = document.createElementNS("http://www.w3.org/2000/svg", "rect"); r.setAttribute("class", "sig-draw"); ov.appendChild(r); }
    r.setAttribute("x", Math.min(sigDrawing.x, p.x)); r.setAttribute("y", Math.min(sigDrawing.y, p.y));
    r.setAttribute("width", Math.abs(p.x - sigDrawing.x)); r.setAttribute("height", Math.abs(p.y - sigDrawing.y));
  });
  window.addEventListener("mouseup", (e) => {
    if (!sigDrawing) return;
    const p = ovCoords(e), y0 = Math.min(sigDrawing.y, p.y), y1 = Math.max(sigDrawing.y, p.y);
    sigDrawing = null;
    ov.querySelectorAll(".sig-draw").forEach((r) => r.remove());
    if (y1 - y0 < 5) { drawSigOverlay(); return; }  // ignore taps
    const nyq = specNyquist(), yf = (y) => Math.round(nyq * (1 - y / SPEC_H));
    prefillSignature(Math.max(0, yf(y1)), yf(y0));  // y1=lower freq, y0=higher
  });
})();
function prefillSignature(fmin, fmax) {
  const f = $("#sig-form");
  f.classList.remove("hidden");
  f.site.value = connSite() || connDevice() || "";
  f.device_id.value = connDevice() || "";
  if (f.channel && !f.channel.value) f.channel.value = "A";
  f.signal_freq_min.value = fmin;
  f.signal_freq_max.value = fmax;
  const cap = ((liveLastMeta && liveLastMeta.captured_ms) || Date.now()) / 1000;
  f.signal_start_epoch.value = (cap - 5).toFixed(2);
  f.signal_end_epoch.value = cap.toFixed(2);
  document.querySelector('nav button[data-view="signatures"]').click();
}
$("#sig-overlay-on").addEventListener("change", drawSigOverlay);

// ======================================================================
// 1b. MULTI — a grid of live spectrograms, one per selected device
// ======================================================================
// Each tile owns its own WebSocket (filtered to one device_id) + canvas, and
// runs the same client-side FFT. Goes beyond QST (which is one spectrogram at a
// time): pick N available phones and watch them side by side, all live.
class SpectrogramTile {
  constructor(device, site, container) {
    this.device = device;
    this.wrap = document.createElement("div");
    this.wrap.className = "tile";
    this.label = document.createElement("div");
    this.label.className = "tile-label";
    this.label.textContent = `${device} ${site ? "· " + site : ""} ○`;
    this.canvas = document.createElement("canvas");
    this.canvas.height = 140;
    this.wrap.append(this.label, this.canvas);
    container.appendChild(this.wrap);
    this.ctx = this.canvas.getContext("2d");
    this.canvas.width = this.canvas.clientWidth || 320;
    this.ws = null;
    this.pending = null;
    this.bursts = 0;
    this.lastBurst = 0;
    this.alive = true;
  }
  connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const q = new URLSearchParams({ device_id: this.device });
    this.ws = new WebSocket(`${proto}://${location.host}/api/ws/live?${q}`);
    this.ws.binaryType = "arraybuffer";
    this.ws.onopen = () => this.setLabel();
    this.ws.onerror = () => { try { this.ws && this.ws.close(); } catch (e) {} };
    this.ws.onclose = () => {
      this.ws = null;
      if (this.alive) setTimeout(() => { if (this.alive) this.connect(); }, 2000);  // self-heal
    };
    this.ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        const m = JSON.parse(ev.data);
        if (m.type === "burst") this.pending = m;
        return;
      }
      if (this.pending) { this.draw(ev.data); this.pending = null; }
    };
  }
  async draw(bytes) {
    try {
      const buf = await audioCtx.decodeAudioData(bytes.slice(0)); // copy: decode detaches
      drawColumnsOn(this.ctx, this.canvas, buf.getChannelData(0));
      this.bursts++;
      this.lastBurst = Date.now();
      this.setLabel();
    } catch (e) { /* skip undecodable burst */ }
  }
  setLabel() {
    const dot = this.ws ? "●" : "○";
    const age = this.lastBurst ? `${Math.round((Date.now() - this.lastBurst) / 1000)}s ago` : "waiting…";
    this.label.textContent = `${this.device} ${dot} ${this.bursts} bursts · ${age}`;
  }
  close() {
    this.alive = false;
    if (this.ws) { this.ws.onclose = null; this.ws.close(); this.ws = null; }
    this.wrap.remove();
  }
}
// Tile ticker: refresh every tile's "Xs ago" so quiet tiles read as quiet.
setInterval(() => multiTiles.forEach((t) => t.setLabel()), 1000);

let multiTiles = [];
function stopAllTiles() {
  multiTiles.forEach((t) => t.close());
  multiTiles = [];
  $("#multi-grid").innerHTML = "";
  $("#multi-status").textContent = "stopped";
}
async function loadDevicePicker() {
  const picker = $("#multi-picker");
  picker.innerHTML = "<span class='hint'>loading devices…</span>";
  try {
    const data = await api("/api/devices/live");
    if (!data.devices.length) {
      picker.innerHTML = `<span class="hint">No devices seen on the live stream (${data.stream}) recently.</span>`;
      return;
    }
    $("#multi-status").textContent = `source: ${data.source || "live"} · ${data.devices.length} devices`;
    picker.innerHTML = data.devices.map((d) => {
      const meta = d.online ? (d.online === "online" ? "● live" : "○ " + d.online)
                            : (d.sample_rate ? d.sample_rate + "Hz" : "");
      return `<label class="dev"><input type="checkbox" value="${d.device_id}" data-site="${d.site || ""}"> ` +
        `${d.device_id} <span class="hint">${d.site || ""} ${meta}</span></label>`;
    }).join("");
  } catch (e) {
    picker.innerHTML = "<span class='hint'>failed to load devices</span>";
  }
}
$("#multi-refresh").addEventListener("click", loadDevicePicker);
$("#multi-stop").addEventListener("click", stopAllTiles);
$("#multi-all").addEventListener("click", () =>
  document.querySelectorAll("#multi-picker input").forEach((i) => (i.checked = true)));
$("#multi-build").addEventListener("click", () => {
  stopAllTiles();
  const chosen = [...document.querySelectorAll("#multi-picker input:checked")];
  $("#multi-status").textContent = chosen.length ? `${chosen.length} live` : "none selected";
  const grid = $("#multi-grid");
  multiTiles = chosen.map((i) => {
    const t = new SpectrogramTile(i.value, i.dataset.site, grid);
    t.connect();
    return t;
  });
});
// Populate the picker when the Multi tab is opened.
document.querySelector('nav button[data-view="multi"]').addEventListener("click", () => {
  if (!$("#multi-picker").children.length) loadDevicePicker();
});

// ======================================================================
// 1c. AVAILABILITY — audio archive coverage per storage stage (Hot/Cool/Archive)
// ======================================================================
const fmtBytes = (b) => (b > 1e9 ? (b / 1e9).toFixed(1) + " GB" : b > 1e6 ? (b / 1e6).toFixed(1) + " MB" : (b / 1e3).toFixed(0) + " KB");
let availData = null;
async function loadAvailability() {
  const wrap = $("#avail-stages");
  wrap.innerHTML = "<span class='hint'>loading…</span>";
  try { availData = await api("/api/availability"); }
  catch (e) { wrap.innerHTML = "<span class='hint'>failed to load availability</span>"; availData = null; return; }
  renderAvailability();
}
function renderAvailability() {
  const d = availData;
  const wrap = $("#avail-stages");
  if (!d) return;
  if (!d.configured) {
    $("#avail-status").textContent = "archive not configured (no blob access)";
    wrap.innerHTML = "<span class='hint'>The Availability page needs the audio storage connection — not wired yet.</span>";
    return;
  }
  const filter = ($("#avail-filter").value || "").trim().toLowerCase();
  const stages = d.stages || ["Live", "Hot", "Cool", "Archive"];
  const tiers = d.tiers || {};
  const sources = d.sources || {};
  const total = Object.values(tiers).reduce((a, t) => a + (t.blobs || 0), 0);
  $("#avail-status").textContent = `${total} units across ${stages.length} stages${filter ? ` · filter "${filter}"` : ""}`;
  // Each stage rendered independently, even when empty. Live = Redis buffer
  // (counts are bursts); Hot/Cool/Archive = archived hours. Device filter applies
  // across every stage.
  wrap.innerHTML = stages.map((stage) => {
    const t = tiers[stage] || { blobs: 0, bytes: 0, devices: {} };
    const live = stage === "Live";
    const offline = stage === "Archive";
    const unit = live ? "bursts" : "h";
    const note = live ? "<span class='hint'>· memory (Redis)</span>"
               : offline ? "<span class='hint'>· offline — a pull rehydrates, viewing doesn't</span>" : "";
    const devs = Object.entries(t.devices || {})
      .filter(([dev]) => !filter || dev.toLowerCase().includes(filter))
      .sort((a, b) => a[0].localeCompare(b[0]));
    const rows = devs.length
      ? devs.map(([dev, v]) => `<tr><td>${dev}</td><td>${v.hours}${unit === "h" ? "h" : " " + unit}</td><td class="hint">${v.first} → ${v.last}</td></tr>`).join("")
      : `<tr><td colspan="3" class="hint">— ${filter ? "no match" : "nothing"} in ${stage} —</td></tr>`;
    return `<div class="stage stage-${stage.toLowerCase()}">
      <h3>${stage} ${note}</h3>
      <div class="stage-sum">${devs.length} devices${filter ? ` (filtered)` : ` · ${t.blobs} ${live ? "bursts" : "blobs"} · ${fmtBytes(t.bytes || 0)}`}
        <span class="hint">· ${sources[stage] || ""}</span></div>
      <table><thead><tr><th>device</th><th>${live ? "bursts" : "hours"}</th><th>span (UTC)</th></tr></thead><tbody>${rows}</tbody></table>
    </div>`;
  }).join("");
}
$("#avail-refresh").addEventListener("click", loadAvailability);
$("#avail-filter").addEventListener("input", renderAvailability);
document.querySelector('nav button[data-view="availability"]').addEventListener("click", () => {
  if (!$("#avail-stages").children.length || $("#avail-stages").textContent.includes("loading")) loadAvailability();
});

// ======================================================================
// 2. DETECTIONS — browse / map / timeseries
// ======================================================================
const tms = (ms) => (ms ? new Date(ms).toISOString().replace("T", " ").replace(/\..+/, "Z") : "—");
const f2 = (v) => (v === null || v === undefined ? "—" : Number(v).toFixed(2));

const DET_BUCKETS = { hour: 60, day: 600, week: 3600, month: 86400, year: 86400 };
function detQuery() {
  const w = $("#det-window").value;
  if (w === "custom") {
    const s = $("#det-start").value, e = $("#det-end").value;
    return s && e ? { q: `?start=${s}&end=${e}`, bucket: 86400, label: `${s}…${e}` } : { q: "?window=day", bucket: 600, label: "day" };
  }
  return { q: `?window=${w}`, bucket: DET_BUCKETS[w] || 600, label: w };
}
async function loadDetections() {
  const { q, bucket, label } = detQuery();
  const [d, facets, map, ts] = await Promise.all([
    api("/api/detections" + q), api("/api/detections/facets" + q),
    api("/api/map/detections" + q), api(`/api/map/detections/timeseries${q}&bucket_seconds=${bucket}`),
  ]);
  $("#det-facets").textContent = `${facets.total} in ${label} · sites ` +
    Object.entries(facets.site).map(([k, v]) => `${k}:${v}`).join(" ");
  $("#det-table tbody").innerHTML = d.detections.map((r) =>
    `<tr><td>${tms(r.captured_ms)}</td><td>${r.device_id || "—"}</td><td>${r.site || "—"}</td>` +
    `<td>${r.model_name || "—"}</td><td>${f2(r.ae_peak)}</td><td>${r.validator || "—"}</td><td>${f2(r.ganon_correlation)}</td>` +
    `<td>${r.confirmed ?? "—"}</td></tr>`).join("");
  // real map (MapLibre) — stash the points and update the layer
  lastMapPoints = map.points || [];
  updateDetMap();
  // timeseries bars + axes (X = bucket time UTC, Y = detection count)
  const series = ts.series || [];
  const W = 360, H = 92, padL = 24, padB = 16, padT = 6;
  const plotW = W - padL, plotH = H - padB - padT;
  const max = Math.max(1, ...series.map((b) => b.count));
  const span = series.length ? series[series.length - 1].bucket_ms - series[0].bucket_ms : 0;
  const fmtT = (ms) => { const dt = new Date(ms); return span > 1.5 * 864e5
    ? `${String(dt.getUTCMonth() + 1).padStart(2, "0")}-${String(dt.getUTCDate()).padStart(2, "0")}`
    : dt.toISOString().slice(11, 16); };
  const fmtFull = (ms) => new Date(ms).toISOString().slice(0, 16).replace("T", " ") + "Z";
  const bw = Math.max(2, plotW / Math.max(1, series.length) - 1);
  let svg = `<line x1="${padL}" y1="${padT}" x2="${padL}" y2="${H - padB}" class="axl"/>`
          + `<line x1="${padL}" y1="${H - padB}" x2="${W}" y2="${H - padB}" class="axl"/>`
          + `<text x="${padL - 3}" y="${padT + 7}" class="ax" text-anchor="end">${max}</text>`
          + `<text x="${padL - 3}" y="${H - padB}" class="ax" text-anchor="end">0</text>`;
  svg += series.map((b, i) => {
    const h = (b.count / max) * plotH;
    const x = padL + (i / Math.max(1, series.length)) * plotW;
    return `<rect x="${x.toFixed(1)}" y="${(H - padB - h).toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}"><title>${fmtFull(b.bucket_ms)} · ${b.count}</title></rect>`;
  }).join("");
  if (series.length) {
    const idxs = series.length > 2 ? [0, Math.floor(series.length / 2), series.length - 1] : [...series.keys()];
    svg += idxs.map((i) => {
      const x = padL + (i / Math.max(1, series.length)) * plotW;
      const anchor = i === 0 ? "start" : i === series.length - 1 ? "end" : "middle";
      return `<text x="${x.toFixed(1)}" y="${H - 4}" class="ax" text-anchor="${anchor}">${fmtT(series[i].bucket_ms)}</text>`;
    }).join("");
  } else {
    svg += `<text x="${W / 2}" y="${H / 2}" class="ax" text-anchor="middle">no detections in window</text>`;
  }
  $("#det-ts").innerHTML = svg;
}
// ---- detections map (real MapLibre basemap) ----
let detMap = null, detMapReady = false, lastMapPoints = [];
async function initDetMap() {
  if (detMap || typeof maplibregl === "undefined") return;
  let style = "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json";
  try { const c = await api("/api/config/map"); if (c.tile_style_url) style = c.tile_style_url; } catch (e) { /* default */ }
  detMap = new maplibregl.Map({ container: "det-map", style, center: [-80.47, 33.97], zoom: 4, attributionControl: false });
  detMap.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
  detMap.on("load", () => {
    detMap.addSource("dets", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    detMap.addLayer({
      id: "dets-c", type: "circle", source: "dets",
      paint: { "circle-radius": 6, "circle-color": "#f59e0b", "circle-opacity": 0.85, "circle-stroke-color": "#fff", "circle-stroke-width": 1 },
    });
    detMap.on("click", "dets-c", (e) => {
      const p = e.features[0].properties;
      new maplibregl.Popup().setLngLat(e.lngLat).setHTML(`<b>${p.device_id || "?"}</b><br>${p.site || ""}`).addTo(detMap);
    });
    detMap.on("mouseenter", "dets-c", () => (detMap.getCanvas().style.cursor = "pointer"));
    detMap.on("mouseleave", "dets-c", () => (detMap.getCanvas().style.cursor = ""));
    detMapReady = true;
    updateDetMap();
  });
}
function updateDetMap() {
  if (!detMapReady || !detMap) return;
  const feats = (lastMapPoints || []).filter((p) =>
    p.lon != null && p.lat != null && !(p.lon === 0 && p.lat === 0)).map((p) => ({
    type: "Feature", geometry: { type: "Point", coordinates: [p.lon, p.lat] },
    properties: { device_id: p.device_id || "", site: p.site || "" },
  }));
  detMap.getSource("dets").setData({ type: "FeatureCollection", features: feats });
  if (feats.length) {
    const b = new maplibregl.LngLatBounds();
    feats.forEach((f) => b.extend(f.geometry.coordinates));
    detMap.fitBounds(b, { padding: 50, maxZoom: 9, duration: 0 });
  }
}
// Create the map when the Detections tab is first opened (container must be sized).
document.querySelector('nav button[data-view="detections"]').addEventListener("click", () =>
  initDetMap().then(() => { if (detMap) setTimeout(() => detMap.resize(), 60); }));

$("#det-refresh").addEventListener("click", loadDetections);
$("#det-window").addEventListener("change", () => {
  const custom = $("#det-window").value === "custom";
  $("#det-start").classList.toggle("hidden", !custom);
  $("#det-end").classList.toggle("hidden", !custom);
  if (!custom) loadDetections();
});
$("#det-start").addEventListener("change", loadDetections);
$("#det-end").addEventListener("change", loadDetections);

// ======================================================================
// 3. SIGNATURE LIBRARY — CRUD
// ======================================================================
let labelFields = null;
async function loadLabelFields() {
  labelFields = await api("/api/config/label-fields");
  labelFields.dropdowns.forEach((dd) => {
    const sel = document.querySelector(`#sig-form select[name="${dd.key}"]`);
    if (sel) sel.innerHTML = `<option value="">${dd.label}…</option>` +
      dd.options.map((o) => `<option value="${o}">${o}</option>`).join("");
  });
}
let _sigById = {};
async function loadSignatures() {
  const sigs = await api("/api/signatures");
  _sigById = {};
  sigs.forEach((s) => (_sigById[s.id] = s));
  $("#sig-table tbody").innerHTML = sigs.map((s) =>
    `<tr class="sig-row" data-sig="${s.id}"><td>${s.site}</td><td>${s.device_id || "—"}</td><td>${s.channel || "—"}</td>` +
    `<td>${f2(s.signal_start_epoch)}–${f2(s.signal_end_epoch)}</td>` +
    `<td>${f2(s.signal_freq_min)}–${f2(s.signal_freq_max)}</td>` +
    `<td>${s.label?.signalType || "—"}</td><td>${s.label?.sourceType || "—"}</td>` +
    `<td><button data-del="${s.id}">✕</button></td></tr>`).join("");
  document.querySelectorAll("#sig-table [data-del]").forEach((b) =>
    b.addEventListener("click", async (e) => {
      e.stopPropagation();
      await fetch("/api/signatures/" + b.dataset.del, { method: "DELETE" });
      loadSignatures();
    })
  );
  document.querySelectorAll("#sig-table .sig-row").forEach((tr) =>
    tr.addEventListener("click", () => { const s = _sigById[tr.dataset.sig]; if (s) viewSignature(s); }));
  liveSignatures = sigs;   // keep the Live overlay in sync with create/delete
  drawSigOverlay();
}

// ---- signature detail: draw the signature box on a spectrogram, render audio if retrievable ----
async function burstsToPcm(bursts) {
  const parts = [];
  for (const b of bursts) {
    try {
      const bin = atob(b.audio_b64), u8 = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
      parts.push((await audioCtx.decodeAudioData(u8.buffer)).getChannelData(0));
    } catch (e) { /* skip */ }
  }
  if (!parts.length) return null;
  const out = new Float32Array(parts.reduce((a, p) => a + p.length, 0));
  let o = 0; for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
}
function renderStaticSpec(c, cv, pcm) {
  const N = 1024, H = cv.height, W = cv.width;
  const hop = Math.max(1, Math.floor((pcm.length - N) / W));
  const re = new Float32Array(N), im = new Float32Array(N);
  for (let x = 0; x < W; x++) {
    const off = x * hop; if (off + N > pcm.length) break;
    for (let i = 0; i < N; i++) { const w = 0.5 - 0.5 * Math.cos((2 * Math.PI * i) / (N - 1)); re[i] = pcm[off + i] * w; im[i] = 0; }
    fft(re, im);
    for (let k = 0; k < N / 2; k++) { const y = H - 1 - Math.floor((k / (N / 2)) * H); c.fillStyle = magColor(Math.hypot(re[k], im[k])); c.fillRect(x, y, 1, 1); }
  }
}
async function viewSignature(s) {
  $("#sig-detail").classList.remove("hidden");
  $("#sig-detail-title").textContent = `${s.site} / ${s.channel || "?"} — ${s.label?.signalType || "signature"}`;
  const q = s.label?.qst || {};
  $("#sig-detail-meta").innerHTML = [
    `<b>${Math.round(s.signal_freq_min)}–${Math.round(s.signal_freq_max)} Hz</b>`,
    `t ${f2(s.signal_start_epoch)}–${f2(s.signal_end_epoch)}`,
    s.label?.sourceType ? `source: ${s.label.sourceType}` : "",
    q.platform_type ? `platform: ${q.platform_type}` : "",
    q.likelihood ? `likelihood: ${q.likelihood}` : "",
    q.classification || "", s.device_id ? `device: ${s.device_id}` : "",
  ].filter(Boolean).join(" · ");
  drawSigDetail(s, null);
  // best-effort: pull the audio for this window (recent/Redis tier) and render behind the box
  if (s.device_id && s.signal_start_epoch && s.signal_end_epoch) {
    const pad = Math.max(2, (s.signal_end_epoch - s.signal_start_epoch));
    const sMs = (s.signal_start_epoch - pad) * 1000, eMs = (s.signal_end_epoch + pad) * 1000;
    api(`/api/audio?device_id=${encodeURIComponent(s.device_id)}&start_ms=${sMs}&end_ms=${eMs}`)
      .then((d) => { if (d.bursts && d.bursts.length) drawSigDetail(s, d.bursts, pad); })
      .catch(() => {});
  }
}
async function drawSigDetail(s, bursts, pad = 2) {
  const cv = $("#sig-spec"), c = cv.getContext("2d");
  cv.width = cv.clientWidth || 800;
  c.fillStyle = "#04070c"; c.fillRect(0, 0, cv.width, cv.height);
  let fAxis = Math.max(s.signal_freq_max || 0, s.shift_freq_max || 0, 100) * 1.3;
  let note = "audio not in retention for this window — showing signature bounds only";
  let winT0 = s.signal_start_epoch, winT1 = s.signal_end_epoch;
  if (bursts && bursts.length) {
    const pcm = await burstsToPcm(bursts);
    if (pcm && pcm.length) {
      renderStaticSpec(c, cv, pcm);
      fAxis = (bursts[0].sample_rate || 8000) / 2;   // spectrogram axis = Nyquist
      winT0 = s.signal_start_epoch - pad; winT1 = s.signal_end_epoch + pad;
      note = "";
    }
  }
  const ov = $("#sig-spec-overlay"), H = cv.height;
  ov.setAttribute("viewBox", `0 0 1000 ${H}`); ov.setAttribute("preserveAspectRatio", "none");
  const span = Math.max(0.001, winT1 - winT0);
  const tx = (t) => ((t - winT0) / span) * 1000;
  const fy = (f) => H * (1 - Math.min(1, (f || 0) / fAxis));
  const box = (x0, x1, y0, y1, cls) => `<rect class="${cls}" x="${x0.toFixed(1)}" y="${y1.toFixed(1)}" width="${(x1 - x0).toFixed(1)}" height="${(y0 - y1).toFixed(1)}"></rect>`;
  let html = box(tx(s.signal_start_epoch), tx(s.signal_end_epoch), fy(s.signal_freq_min), fy(s.signal_freq_max), "sig-band");
  if (s.shift_freq_min != null && s.shift_start_epoch != null)
    html += box(tx(s.shift_start_epoch), tx(s.shift_end_epoch), fy(s.shift_freq_min), fy(s.shift_freq_max), "sig-draw");
  ov.innerHTML = html;
  if (note) $("#sig-detail-meta").innerHTML += ` <span class="hint">· ${note}</span>`;
}
$("#sig-refresh").addEventListener("click", loadSignatures);
$("#sig-new").addEventListener("click", () => $("#sig-form").classList.toggle("hidden"));
$("#sig-cancel").addEventListener("click", () => $("#sig-form").classList.add("hidden"));
$("#sig-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target), num = (k) => (fd.get(k) ? Number(fd.get(k)) : undefined);
  const body = {
    site: fd.get("site"), device_id: fd.get("device_id"), channel: fd.get("channel"),
    signal_start_epoch: num("signal_start_epoch"), signal_end_epoch: num("signal_end_epoch"),
    signal_freq_min: num("signal_freq_min"), signal_freq_max: num("signal_freq_max"),
    label: { signalType: fd.get("signalType"), sourceType: fd.get("sourceType") },
  };
  await fetch("/api/signatures", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  e.target.reset(); $("#sig-form").classList.add("hidden"); loadSignatures();
});

// ---- boot ----
loadLabelFields();
loadDetections().catch(() => {});
loadSignatures().catch(() => {});
