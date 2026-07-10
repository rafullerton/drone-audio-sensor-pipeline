# tracker (codename **Bloodhound**) — multi-sensor track fusion

A side tool that fuses per-sensor drone **detections** into a single inferred
**track** per moving object, uses multi-fence coherence to suppress false
positives, classifies **car vs OWA**, and (later) publishes a live path artifact
for the map.

Acoustic sensors are omnidirectional **proximity** detectors — a hit means "a
drone was audible within ~R m of sensor X around time T" (no bearing, no range).
So a path can't come from one sensor; it is inferred from *which sensors fired,
in what order, how fast*. That inference is also the FP filter: a real intruder
crossing the fences makes a coherent inbound sequence; a false positive is
isolated or kinematically impossible.

> **Status: offline engine + replay harness (plan phases P0/P1).** Read-only over
> detection records; it does **not** touch the detection pipeline. The live
> service, map rendering, and the road-network prior are later phases.

## Pipeline

```
detections ─▶ eventize ─▶ associate (gate on plausible speed)
           ─▶ confirm (≥N sensors, ≥2 fences  ← the false-positive kill)
           ─▶ robust path fit (CV + outlier drop)
           ─▶ classify (car / owa / uncertain)  ─▶ Track (GeoJSON)
```

- **events.py** — collapse a sensor's repeated hits into one event at peak-SNR time.
- **associate.py** — greedy chaining under a spatiotemporal gate; confirmation requires crossing enough sensors/fences.
- **path.py** — least-squares constant-velocity fit with greedy outlier removal ("best guess even with errors"). Straightness + speed-steadiness fall out of the fit.
- **classify.py** — transparent additive scoring: straight + steady + inbound → OWA; winding / road-speed → car. (Road prior sharpens this later.)
- **topology.py** — optional sensor/fence config (fence membership, protected point, per-node radius). Engine runs without it (falls back to a distinct-sensor count).

## Run the tests

```bash
cd tracker
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
pytest -q
```

## Replay real detections (validate on history)

Export detection records to JSON (same shape as the store: `device_id`, `lat`,
`lon`, `captured_ms`/`received_ms`, `ae_peak`, `validator`, `id`) and run:

```bash
python -m tracker.replay --detections dets.json [--topology topo.json] \
    --site Patrick --geojson tracks.geojson
```

Good first corpus: the multi-sensor Shaw events (SH006/SH009/SH010 firing
together) already look like this problem.

## Known caveats / next phases

- **Cross-sensor clock** is the crux (`TRACKER_CLOCK_FIELD`): GPS-time-disciplined
  OWA sensor hardware → `captured_ms`; live phones → `received_ms`. **Batch gov
  feeds lag hours**, so `received_ms` is wrong for them — verify per feed.
- **Localization is fuzzy** (acoustic range varies) — path vertices carry an
  uncertainty ≈ the sensor radius.
- **Single-hypothesis association** — assumes low simultaneous traffic; MHT/GNN
  when two objects can share the grid.
- **P3+:** live stream consumer → `tracks` store, map layer, road prior,
  Kalman/IMM smoothing + head prediction. Defaults are untuned — tune per site
  before trusting output.
