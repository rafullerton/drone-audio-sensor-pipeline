# replay_inject — replay archived audio through the LIVE cascade

Re-injects a past window of archived audio into the `audio_bursts` Redis stream
at real-time (one 5 s burst / 5 s, like a live phone), so it flows through the
full cascade (AE detector → persistence/suppression gate → GANON → detections).
For A/B-ing a config change on the *same real audio*.

**Isolation (no double-data with the original run):** every source device is
remapped to `SIM_PREFIX + device_id`, `origin=sim` (short ~1 h detection TTL,
can't overwrite the real-device detections), and `captured_ms` stamped at "now" +
offset-into-window. Compare original vs replay by **offset-into-window**.

**Why real-time:** the detector's suppression is a wall-clock 5 s Redis TTL, so
pacing must be ~5 s/burst to reproduce the real gate behavior. `REPLAY_SPEED>1`
exists but is NOT faithful. Runtime ≈ the window length.

## Run it (reusable)
The Container Apps job `drone-audio-replay-inject` is defined once; re-run with a
new window by overriding env at start time:

```bash
az containerapp job start -n drone-audio-replay-inject -g BattleLabAFTAC \
  --env-vars REPLAY_WINDOW_START=2026-07-22T16:40:00Z \
             REPLAY_WINDOW_END=2026-07-22T18:30:00Z \
             REPLAY_DEVICE_PREFIX=PATRICK
```

Dry-run the schedule without injecting: add `REPLAY_DRY_RUN=1`.

See `inject.py` docstring for the full env list.
