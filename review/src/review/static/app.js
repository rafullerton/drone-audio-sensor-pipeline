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

function drawColumns(pcm) {
  // Roll the canvas left by the number of new frames, draw new columns at right.
  const frames = Math.max(0, Math.floor((pcm.length - N) / HOP));
  if (frames <= 0) return;
  const h = canvas.height, w = canvas.width;
  const img = ctx.getImageData(frames, 0, w - frames, h);
  ctx.putImageData(img, 0, 0);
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
      ctx.fillStyle = magColor(m);
      ctx.fillRect(x, y, 1, 1);
    }
  }
}

const audioCtx = new (window.AudioContext || window.webkitAudioContext)();
async function handleBurst(meta, bytes) {
  try {
    const buf = await audioCtx.decodeAudioData(bytes);     // FLAC/WAV → PCM
    drawColumns(buf.getChannelData(0));
    $("#live-status").textContent = `seq ${meta.seq} · ${meta.sample_rate}Hz · ${meta.device_id || "all"}`;
  } catch (e) {
    $("#live-status").textContent = `decode failed (codec ${meta.codec}?)`;
  }
}

$("#live-connect").addEventListener("click", () => {
  if (ws) { ws.close(); ws = null; $("#live-connect").textContent = "Connect"; return; }
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const q = new URLSearchParams();
  if ($("#live-device").value) q.set("device_id", $("#live-device").value);
  if ($("#live-site").value) q.set("site", $("#live-site").value);
  ws = new WebSocket(`${proto}://${location.host}/api/ws/live?${q}`);
  ws.binaryType = "arraybuffer";
  let pending = null;
  ws.onopen = () => { $("#live-status").textContent = "connected"; $("#live-connect").textContent = "Disconnect"; };
  ws.onclose = () => { $("#live-status").textContent = "closed"; $("#live-connect").textContent = "Connect"; ws = null; };
  ws.onmessage = (ev) => {
    if (typeof ev.data === "string") { const m = JSON.parse(ev.data); if (m.type === "burst") pending = m; return; }
    if (pending) { handleBurst(pending, ev.data); pending = null; }
  };
});

// ======================================================================
// 2. DETECTIONS — browse / map / timeseries
// ======================================================================
const tms = (ms) => (ms ? new Date(ms).toISOString().replace("T", " ").replace(/\..+/, "Z") : "—");
const f2 = (v) => (v === null || v === undefined ? "—" : Number(v).toFixed(2));

async function loadDetections() {
  const [d, facets, map, ts] = await Promise.all([
    api("/api/detections"), api("/api/detections/facets"),
    api("/api/map/detections"), api("/api/map/detections/timeseries"),
  ]);
  $("#det-facets").textContent = `${facets.total} total · sites ` +
    Object.entries(facets.site).map(([k, v]) => `${k}:${v}`).join(" ");
  $("#det-table tbody").innerHTML = d.detections.map((r) =>
    `<tr><td>${tms(r.captured_ms)}</td><td>${r.device_id || "—"}</td><td>${r.site || "—"}</td>` +
    `<td>${r.model_name || "—"}</td><td>${f2(r.ae_peak)}</td><td>${f2(r.ganon_correlation)}</td>` +
    `<td>${r.confirmed ?? "—"}</td></tr>`).join("");
  // simple equirectangular scatter
  $("#det-map").innerHTML = map.points.map((p) => {
    const x = ((p.lon + 180) / 360) * 360, y = ((90 - p.lat) / 180) * 180;
    return `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="2.5"><title>${p.device_id} ${p.site}</title></circle>`;
  }).join("");
  // timeseries bars
  const max = Math.max(1, ...ts.series.map((b) => b.count));
  $("#det-ts").innerHTML = ts.series.map((b, i) => {
    const h = (b.count / max) * 70, x = (i / Math.max(1, ts.series.length)) * 360;
    return `<rect x="${x.toFixed(1)}" y="${(80 - h).toFixed(1)}" width="3" height="${h.toFixed(1)}"></rect>`;
  }).join("");
}
$("#det-refresh").addEventListener("click", loadDetections);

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
async function loadSignatures() {
  const sigs = await api("/api/signatures");
  $("#sig-table tbody").innerHTML = sigs.map((s) =>
    `<tr><td>${s.site}</td><td>${s.device_id || "—"}</td><td>${s.channel || "—"}</td>` +
    `<td>${f2(s.signal_start_epoch)}–${f2(s.signal_end_epoch)}</td>` +
    `<td>${f2(s.signal_freq_min)}–${f2(s.signal_freq_max)}</td>` +
    `<td>${s.label?.signalType || "—"}</td><td>${s.label?.sourceType || "—"}</td>` +
    `<td><button data-del="${s.id}">✕</button></td></tr>`).join("");
  document.querySelectorAll("#sig-table [data-del]").forEach((b) =>
    b.addEventListener("click", async () => {
      await fetch("/api/signatures/" + b.dataset.del, { method: "DELETE" });
      loadSignatures();
    })
  );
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
