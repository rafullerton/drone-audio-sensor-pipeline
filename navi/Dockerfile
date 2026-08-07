# Navi — warm STREAMING GANON detector for the OWA ring (replaces Thrifty).
#
# Layers: numerical core + the ganon_v4_pkg support modules + the new
# 'local_white' CLI (used as an in-process detection engine, not batch) +
# template.json/configs, plus the Navi streaming service (navi.service): consume
# audio_bursts_owa -> warm GANON on rolling windows -> direct-publish detections,
# sharded across replicas (crc32(device) % NAVI_SHARD_COUNT).
#
# Build (small context — this dir only):
#   az acr build -r droneaudioacrmchmr --image drone-audio-detector-navi:<tag> -f navi/Dockerfile navi
FROM python:3.11-slim
# OS CVE patches + libgomp for scipy/scikit numerical kernels.
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libgomp1 libsndfile1 \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --upgrade pip wheel
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ganon_pkg/ ./ganon_pkg/
COPY src/ ./src/
# The engine uses bare imports (from ganon_cli_pipeline import ...); the service
# lives under src as the `navi` package.
ENV PYTHONPATH=/app/src:/app/ganon_pkg
ENV MPLBACKEND=Agg
# Convert the portable JSON template bundle -> the .npz the loader expects.
RUN cd /app/ganon_pkg && python json_to_npz.py template.json template.npz
# Build-time smoke: the engine imports resolve, the service imports + inits, a FLAC
# decodes, the windower emits, and the shard filter partitions. Fails the build early.
RUN cd /app/ganon_pkg \
    && python -c "import ganon_cli_local_white, ganon_cli_pipeline, ganon_cli_runtime, ganon_cli_detection_modes, ganon_cli_spectrogram; print('local_white engine imports OK')" \
    && python -c "from template_bank_io import load_template_bank; b=load_template_bank('template.npz'); print('template.npz OK:', len(b), 'templates')" \
    && python -c "import navi.service; print('navi.service import OK')" \
    && python -c "import navi.assembler as a, numpy as np; from flac_source import burst_fields_to_signal; fb=a._flac_bytes((0.3*np.sin(np.arange(24000)/8)).astype('float32'),8000); s,fs,st,d,dev,net,ch=burst_fields_to_signal({b'audio':fb,b'sample_rate':b'8000',b'device_id':b'MV11A',b'site':b'MV11',b'captured_ms':b'1786090000000'}); assert abs(d-3.0)<0.01 and fs==8000; print('navi.assembler FLAC-encode + roundtrip OK')" \
    && python -c "from navi.service import NaviDetector; NaviDetector(config='GE_init_local_white_config.json', detection_config='SINGLE_STAT_local_white.json', template_bank='template.npz', module_root='.', output_dir='/tmp/navi_out'); print('NaviDetector init OK (args parse + configs + template bank load)')" \
    && python -c "import io, numpy as np, soundfile as sf; b=io.BytesIO(); sf.write(b, np.zeros(8000, dtype='float32'), 8000, format='FLAC'); b.seek(0); d, fs = sf.read(b); print('soundfile FLAC decode OK', d.shape, fs)" \
    && python -c "import numpy as np; from datetime import datetime, timezone; from navi.windower import Windower; w=Windower(window_s=20, hop_s=5, min_window_s=20); fs=8000.0; t0=1000000.0; outs=[w.add('DEV',(np.ones(int(5*fs),dtype='float32'),fs,datetime.fromtimestamp(t0+i*5,tz=timezone.utc),5.0,'DEV','NET','BHZ')) for i in range(6)]; hits=[o for o in outs if o is not None]; assert hits, 'windower never emitted a window'; out=hits[-1]; assert abs(out[3]-20.0)<0.01 and out[0].shape[0]==int(20*fs), (out[3], out[0].shape); print('windower OK: emitted', out[3], 's window,', out[0].shape[0], 'samples')" \
    && python -c "from navi.service import shard_of; K=4; devs=['MV11A','MV19A','EJ0B8','EP0E7','GW063','MV38A','EJ0CD','GW0F4']; assert all(0<=shard_of(d,K)<K for d in devs); assert all(shard_of(d,K)==shard_of(d,K) for d in devs); assert shard_of('X',1)==0; import collections; c=collections.Counter(shard_of(d,K) for d in devs); print('shard filter OK:', dict(c))"
CMD ["python", "-m", "navi.service"]
