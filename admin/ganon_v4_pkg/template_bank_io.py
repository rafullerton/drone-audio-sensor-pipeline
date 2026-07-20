#!/data/projects/Jackalope/BaseMon/miniconda3/envs/ganon/bin/python

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np


def save_template_bank(filepath: str, template_bank: dict[str, np.ndarray]) -> None:
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    names = np.array(list(template_bank.keys()), dtype=object)
    arrays = np.array([template_bank[name] for name in names], dtype=object)
    np.savez_compressed(path, names=names, arrays=arrays)


def load_template_bank(filepath: str) -> dict[str, np.ndarray]:
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f'Template bank file not found: {path}')

    with np.load(path, allow_pickle=True) as data:
        names = data['names']
        arrays = data['arrays']

    template_bank: dict[str, np.ndarray] = {}
    for name, arr in zip(names.tolist(), arrays.tolist()):
        template_bank[str(name)] = np.asarray(arr, dtype=np.float64)

    return template_bank


def next_roi_template_index(template_bank: dict[str, np.ndarray]) -> int:
    max_idx = 0
    for name in template_bank:
        if name.startswith('roi_template_'):
            suffix = name.replace('roi_template_', '')
            try:
                idx = int(suffix)
                max_idx = max(max_idx, idx)
            except ValueError:
                continue
    return max_idx + 1
