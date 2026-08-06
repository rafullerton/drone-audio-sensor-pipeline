#!/data/projects/Jackalope/BaseMon/miniconda3/envs/ganon/bin/python
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy import ndimage


@dataclass
class Detection:
    template_name: str
    peak_row: int
    peak_col: int
    peak_value: float
    bbox_rows: tuple[int, int]
    bbox_cols: tuple[int, int]
    region_mask: np.ndarray

    def to_dict(self) -> dict[str, Any]:
        return {
            'template_name': self.template_name,
            'peak_row': self.peak_row,
            'peak_col': self.peak_col,
            'peak_value': self.peak_value,
            'bbox_rows': self.bbox_rows,
            'bbox_cols': self.bbox_cols,
            'region_mask': self.region_mask,
        }


def threshold_value(image: np.ndarray, mode: str, value: float) -> float:
    finite = image[np.isfinite(image)]
    if finite.size == 0:
        return 0.0

    if mode == 'percentile':
        return float(np.percentile(finite, value))
    if mode == 'absolute':
        return float(value)
    raise ValueError(f'Unsupported threshold mode: {mode}')


def connected_regions_from_thresholds(
    image: np.ndarray,
    template_name: str,
    high_mode: str,
    high_value: float,
    low_mode: str,
    low_value: float,
    max_regions: int = 500,
) -> tuple[list[Detection], float, float, np.ndarray, np.ndarray]:
    if image.size == 0:
        empty = np.zeros_like(image, dtype=bool)
        return [], 0.0, 0.0, empty, empty

    high_thresh = threshold_value(image, high_mode, high_value)
    low_thresh = threshold_value(image, low_mode, low_value)
    if low_thresh > high_thresh:
        low_thresh, high_thresh = high_thresh, low_thresh

    high_mask = image >= high_thresh
    low_mask = image >= low_thresh

    labels, num = ndimage.label(low_mask)
    detections: list[Detection] = []

    # find_objects returns each label's bounding-box slice directly, so all work
    # below stays inside that box instead of scanning the full image per label
    # (the old `labels == label_id` over H*W for every one of up to `num` labels).
    boxes = ndimage.find_objects(labels)
    for label_id, box in enumerate(boxes, start=1):
        if box is None:
            continue

        sub_region = labels[box] == label_id
        if not np.any(sub_region & high_mask[box]):
            continue

        r0, c0 = int(box[0].start), int(box[1].start)
        r1, c1 = int(box[0].stop) - 1, int(box[1].stop) - 1

        sub_image = image[box]
        # Peak over region pixels only; -inf elsewhere preserves the row-major
        # first-max tie-break identical to the old np.argmax(image[region]).
        masked = np.where(sub_region, sub_image, -np.inf)
        pr_local, pc_local = np.unravel_index(int(np.argmax(masked)), masked.shape)
        peak_row = r0 + int(pr_local)
        peak_col = c0 + int(pc_local)
        peak_value = float(sub_image[pr_local, pc_local])

        detections.append(
            Detection(
                template_name=template_name,
                peak_row=peak_row,
                peak_col=peak_col,
                peak_value=peak_value,
                bbox_rows=(r0, r1),
                bbox_cols=(c0, c1),
                region_mask=sub_region,
            )
        )

    detections.sort(key=lambda d: d.peak_value, reverse=True)
    detections = detections[:max_regions]
    return detections, high_thresh, low_thresh, high_mask, low_mask


def detect_all_templates(
    responses: dict[str, np.ndarray],
    high_mode: str = 'percentile',
    high_value: float = 99.5,
    low_mode: str = 'percentile',
    low_value: float = 98.0,
    max_detections_per_template: int = 500,
) -> tuple[list[Detection], dict[str, dict[str, Any]]]:
    detections: list[Detection] = []
    details: dict[str, dict[str, Any]] = {}

    for template_name, corr in responses.items():
        template_detections, high_thresh, low_thresh, high_mask, low_mask = connected_regions_from_thresholds(
            image=corr,
            template_name=template_name,
            high_mode=high_mode,
            high_value=high_value,
            low_mode=low_mode,
            low_value=low_value,
            max_regions=max_detections_per_template,
        )
        detections.extend(template_detections)
        details[template_name] = {
            'high_thresh': high_thresh,
            'low_thresh': low_thresh,
            'high_mask': high_mask,
            'low_mask': low_mask,
            'detections': template_detections,
        }

    detections.sort(key=lambda d: d.peak_value, reverse=True)
    return detections, details