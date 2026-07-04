# Split-on-receive resampler (16 kHz → 8 kHz)

Reads the 16 kHz `audio_bursts` stream (own consumer group), antialias
downsamples each burst to 8 kHz with [soxr](https://github.com/dofuuz/python-soxr),
and republishes to `audio_bursts_8k` with the metadata preserved. The 16 kHz
stream is left untouched, so both rates are offered as first-class streams:

```
phone/sim ─▶ audio_bursts (16k) ─┬─ group "archiver"   ─▶ blob (16k, kept for future use)
                                 └─ group "resampler"  ─▶ audio_bursts_8k (buffer ring,
                                        DEST_MAXLEN=2000 — feeds the selectable Kilo 8k
                                        detector path; no always-on consumer today)
```

**Why a real resampler, not decimation:** 16k→8k drops the Nyquist to 4 kHz, so
content above 4 kHz must be low-passed before downsampling or it aliases. soxr's
polyphase filter handles that; plain "take every other sample" would corrupt the
audio.

## Local end-to-end

```bash
cd resampler
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
docker compose up -d                       # redis on :6379

# 1) run the simulator (separate checkout) writing 16k bursts to the same redis
# 2) run the resampler:
PYTHONPATH=src python -m resampler.main --redis-url redis://localhost:6379/0

# 3) act as the 8k detector:
PYTHONPATH=src python scripts/consumer_smoketest.py --redis-url redis://localhost:6379 --count 5
```

You should see every burst come out at `sr=8000`, half the samples of the
source, with `source_rate=16000` recorded on each entry.

## Config

Env prefix `RESAMPLER_` (see `src/resampler/config.py`) or CLI flags:
`--source-stream` (default `audio_bursts`), `--dest-stream` (default
`audio_bursts_8k`), `--target-rate` (default 8000), `--quality`
(soxr QQ/LQ/MQ/HQ/VHQ, default HQ).

## Layout
```
src/resampler/
  config.py     env/CLI config (RESAMPLER_*)
  resample.py   FLAC -> antialiased downsample -> FLAC
  stream.py     redis: read source group, write dest stream, ack-after-publish
  main.py       loop: read -> resample (threaded) -> publish -> ack
scripts/consumer_smoketest.py   stand-in 8 kHz detector / contract check
```
