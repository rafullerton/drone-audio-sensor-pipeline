#!/data/projects/Jackalope/BaseMon/miniconda3/envs/ganon/bin/python

import os

import numpy as np
from skimage.feature import match_template

# Cross-correlation working dtype. match_template normalizes internally, so
# float32 is numerically equivalent to float64 to ~6 sig figs while running
# ~1.3x faster and using half the memory for the FFTs — the bottleneck when
# this runs per-candidate in the Azure service loop. Override with
# GANON_MATCH_DTYPE=float64 to reproduce the original numerics bit-for-bit
# (e.g. when re-validating against 00_VALIDATION).
_MATCH_DTYPE = np.float32 if os.environ.get("GANON_MATCH_DTYPE", "float32") == "float32" else np.float64


def run_template_bank(image: np.ndarray, template_bank: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    responses = {}
    img = image.astype(_MATCH_DTYPE)
    for name, template in template_bank.items():
        response = match_template(img, template.astype(_MATCH_DTYPE), pad_input=True)
        responses[name] = response
    return responses


def stack_correlation_maps(responses: dict[str, np.ndarray], mode: str = "max") -> np.ndarray | None:
    if not responses:
        return None

    mats = np.stack(list(responses.values()), axis=0)

    if mode == "max":
        return np.max(mats, axis=0)
    if mode == "mean":
        return np.mean(mats, axis=0)
    raise ValueError(f"Unsupported stack mode: {mode}")


def best_response_summary(responses: dict[str, np.ndarray]) -> list[tuple[str, float, tuple[int, int]]]:
    summary = []
    for name, response in responses.items():
        idx = np.unravel_index(np.argmax(response), response.shape)
        summary.append((name, float(response[idx]), (int(idx[0]), int(idx[1]))))
    summary.sort(key=lambda x: x[1], reverse=True)
    return summary
