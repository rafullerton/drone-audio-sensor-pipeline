"""Angels Envy — the real primary detector: YAMNet embeddings + trained head.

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

_YAMNET_HANDLE = "https://tfhub.dev/google/yamnet/1"


class AngelsEnvy:
    name = "angels-envy"

    def __init__(self, model_path: str, target_rate: int = 16000) -> None:
        import tensorflow as tf  # noqa: F401  (validate availability early)
        import tensorflow_hub as hub

        self._target_rate = target_rate
        self._yamnet = hub.load(_YAMNET_HANDLE)
        import tensorflow as tf

        self._head = tf.keras.models.load_model(model_path)
        log.info("Angels Envy loaded: head=%s rate=%d", model_path, target_rate)

    def score(self, pcm16: np.ndarray, sample_rate: int) -> FrameScore:
        pcm = resample_to(pcm16, sample_rate, self._target_rate)
        waveform = (pcm.astype(np.float32) / 32768.0)
        _scores, embeddings, _spec = self._yamnet(waveform)
        pooled = np.mean(embeddings.numpy(), axis=0, keepdims=True)
        prob = float(self._head.predict(pooled, verbose=0).reshape(-1)[0])
        return FrameScore(
            drone_score=prob,
            class_scores={"drone": prob, "noise": 1.0 - prob},
            subtype_label="unknown" if prob >= 0.5 else "no_drone",
        )


def build_primary(cfg):
    """Factory: real Angels Envy when mode allows and deps+model are present,
    else the mock. `mode`: auto / real / mock."""
    mode = cfg.primary.mode
    if mode == "mock":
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
