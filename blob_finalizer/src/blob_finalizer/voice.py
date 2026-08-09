"""Production voice-classifier construction for the Blob Finalizer.

The model implementation remains shared with the live AST filter. Keeping the
small constructor here prevents the worker from growing a second speech policy
while making its model path an explicit, fail-closed runtime setting.
"""

from __future__ import annotations

import os
from pathlib import Path


def build_voice_classifier(model_path: str | None = None):
    """Return the same Silero VAD implementation used by ``ast_filter``."""

    configured = model_path or os.environ.get(
        "FINALIZER_SILERO_MODEL_PATH", "/app/models/silero_vad.onnx"
    )
    path = Path(configured)
    if not path.is_file():
        raise ValueError(f"Silero VAD model is missing: {path}")

    from ast_filter.voice import SileroVADVoice

    return SileroVADVoice(str(path))
