"""Angels Envy — the real primary detector: YAMNet embeddings + trained head.

With the pre-scoring RMS loudness floor (``detector/loudness.py``, applied in
``pipeline.run()`` before this model) the build is named **Angels Envy Triple
Oak** (``model_version=triple-oak``); this module is the unchanged scoring core.

YAMNet (frozen, TF Hub) maps 16 kHz mono float32 -> (frames, 1024) embeddings;
we mean-pool and run the trained binary head (the clean
``drone_classifier_binary.keras``, not the hardneg variant) to get a drone
probability. TensorFlow + tensorflow-hub are heavy and optional, so this is
imported lazily and the factory falls back to the mock when they're absent.

Ported in shape from the GCP inference ``model.py``; the head artifact is the
same one trained in the yamnet-drone-detector repo.
"""

from __future__ import annotations

import logging
import os

import numpy as np

from .base import FrameScore, resample_to

log = logging.getLogger("detector.angels_envy")

# YAMNet handle. In Azure Gov there's no tfhub.dev egress, so the image bakes
# YAMNet at build and points DETECTOR_YAMNET_PATH at the local SavedModel dir;
# hub.load() then loads it fully offline. Falls back to the public URL locally.
_YAMNET_URL = "https://tfhub.dev/google/yamnet/1"


def _yamnet_handle() -> str:
    p = os.environ.get("DETECTOR_YAMNET_PATH", "").strip()
    if p and os.path.isdir(p):
        return p
    return _YAMNET_URL


class AngelsEnvy:
    name = "angels-envy"

    def __init__(self, model_path: str, target_rate: int = 16000) -> None:
        import tensorflow as tf
        import tensorflow_hub as hub

        self._target_rate = target_rate
        handle = _yamnet_handle()
        self._yamnet = hub.load(handle)
        self._head = tf.keras.models.load_model(model_path)
        log.info("Angels Envy loaded: yamnet=%s head=%s rate=%d", handle, model_path, target_rate)

    def score(self, pcm16: np.ndarray, sample_rate: int) -> FrameScore:
        return self.score_batch([(pcm16, sample_rate)])[0]

    @staticmethod
    def _frame(prob: float) -> FrameScore:
        return FrameScore(
            drone_score=prob,
            class_scores={"drone": prob, "noise": 1.0 - prob},
            subtype_label="unknown" if prob >= 0.5 else "no_drone",
        )

    def score_batch(self, items: list[tuple[np.ndarray, int]]) -> list[FrameScore]:
        """YAMNet's TF Hub signature is per-clip (1-D), but the trained head runs
        ONCE over the stacked embeddings — amortizing the Keras predict() call
        overhead across the batch. Pooled embeddings stack to (B, 1024)."""
        results: list[FrameScore] = [self._frame(0.0)] * len(items)
        pooled, idx = [], []
        for i, (pcm16, sr) in enumerate(items):
            pcm = resample_to(pcm16, sr, self._target_rate)
            if pcm.size == 0:
                continue
            waveform = (pcm.astype(np.float32) / 32768.0)
            _scores, embeddings, _spec = self._yamnet(waveform)
            pooled.append(np.mean(embeddings.numpy(), axis=0))   # (1024,)
            idx.append(i)
        if pooled:
            batch = np.stack(pooled)                              # (B, 1024)
            probs = self._head.predict(batch, verbose=0).reshape(-1)
            for j, i in enumerate(idx):
                results[i] = self._frame(float(probs[j]))
        return results


def build_primary(cfg):
    """Factory: Kilo Lani or Angels Envy by cfg.primary.model; real when mode
    allows and deps+model are present, else the mock. `mode`: auto / real / mock."""
    mode = cfg.primary.mode
    if mode == "mock":
        from .mock import MockAngelsEnvy
        return MockAngelsEnvy()

    if cfg.primary.model == "thrifty":
        # OWA/Shahed deployment: reads its own ring (SOURCE_STREAM=audio_bursts_owa),
        # publishes direct to detections. Site→ring routing is at ingest.
        can = os.path.exists(cfg.primary.thrifty_model_path)
        if mode == "real" and not can:
            raise RuntimeError(
                f"PRIMARY_MODEL=thrifty, MODE=real but model missing "
                f"(path={cfg.primary.thrifty_model_path})")
        if can:
            try:
                from .thrifty import Thrifty
                return Thrifty(cfg.primary.thrifty_model_path, cfg.primary.target_rate)
            except Exception as e:
                log.warning("Thrifty real load failed (%s); using mock", e)
        log.info("Thrifty (OWA): using mock primary")
        from .mock import MockAngelsEnvy
        return MockAngelsEnvy()

    if cfg.primary.model == "kilo":
        can = _tf_core_available() and os.path.exists(cfg.primary.kilo_model_path)
        if mode == "real" and not can:
            raise RuntimeError(
                f"PRIMARY_MODEL=kilo, MODE=real but TF/model unavailable "
                f"(path={cfg.primary.kilo_model_path})"
            )
        if can:
            try:
                from .kilo import KiloLani
                return KiloLani(cfg.primary.kilo_model_path, cfg.primary.kilo_mu,
                                cfg.primary.kilo_sigma, cfg.primary.kilo_method)
            except Exception as e:
                log.warning("Kilo Lani real load failed (%s); using mock", e)
        log.info("Kilo Lani: using mock primary")
        from .mock import MockAngelsEnvy
        return MockAngelsEnvy()

    can_real = _tf_available() and os.path.exists(cfg.primary.model_path)
    if mode == "real" and not can_real:
        raise RuntimeError(
            f"PRIMARY_MODE=real but TF/model unavailable (model_path={cfg.primary.model_path})"
        )
    if can_real:
        try:
            return AngelsEnvy(cfg.primary.model_path, cfg.primary.target_rate)
        except Exception as e:  # pragma: no cover
            log.warning("Angels Envy real load failed (%s); using mock", e)
    log.info("Angels Envy: using mock primary")
    from .mock import MockAngelsEnvy
    return MockAngelsEnvy()


def _tf_available() -> bool:
    try:
        import tensorflow  # noqa: F401
        import tensorflow_hub  # noqa: F401
        return True
    except Exception:
        return False


def _tf_core_available() -> bool:
    """Just TensorFlow (Kilo needs tf.signal + tf.keras, not TF Hub)."""
    try:
        import tensorflow  # noqa: F401
        return True
    except Exception:
        return False
