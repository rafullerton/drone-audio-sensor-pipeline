#!/data/projects/Jackalope/BaseMon/miniconda3/envs/ganon/bin/python

import numpy as np


def normalize_template(template: np.ndarray) -> np.ndarray:
    t = template.astype(np.float64)
    t = t - np.mean(t)
    norm = np.linalg.norm(t)
    if norm > 0:
        t /= norm
    return t


def thicken_mask(mask: np.ndarray, thickness: int = 1) -> np.ndarray:
    if thickness <= 1:
        return mask.astype(np.float64)

    out = mask.astype(bool).copy()
    rows, cols = mask.shape
    active = np.argwhere(mask > 0)

    half = thickness // 2
    for r, c in active:
        for dr in range(-half, half + 1):
            rr = r + dr
            if 0 <= rr < rows:
                out[rr, c] = True

    return out.astype(np.float64)


def hz_per_sec_to_bin_slope(slope_hz_per_s: float, dt: float, df: float) -> float:
    if df == 0:
        return 0.0
    return slope_hz_per_s * dt / df


def hz_to_bin_thickness(thickness_hz: float, df: float) -> int:
    if df <= 0:
        return 1
    return max(1, int(round(thickness_hz / df)))


def sec_to_bin_width(duration_s: float, dt: float) -> int:
    if dt <= 0:
        return 3
    width = int(round(duration_s / dt))
    width = max(3, width)
    if width % 2 == 0:
        width += 1
    return width


def make_flat_template(height: int, width: int, thickness: int = 1) -> np.ndarray:
    mask = np.zeros((height, width), dtype=np.float64)
    r = height // 2
    c0 = max(0, width // 6)
    c1 = min(width, width - width // 6)
    mask[r, c0:c1] = 1.0
    mask = thicken_mask(mask, thickness=thickness)
    return normalize_template(mask)


def make_slope_template(height: int, width: int, slope_bins: float, thickness: int = 1) -> np.ndarray:
    mask = np.zeros((height, width), dtype=np.float64)
    center_r = height // 2
    center_c = width // 2

    for c in range(width):
        dc = c - center_c
        r = int(round(center_r - slope_bins * dc))
        if 0 <= r < height:
            mask[r, c] = 1.0

    mask = thicken_mask(mask, thickness=thickness)
    return normalize_template(mask)


def make_corner_template(height: int, width: int, direction: str = "flat_to_rise", thickness: int = 1) -> np.ndarray:
    mask = np.zeros((height, width), dtype=np.float64)
    r0 = height // 2
    c_mid = width // 2

    if direction == "flat_to_rise":
        for c in range(c_mid):
            mask[r0, c] = 1.0
        for c in range(c_mid, width):
            r = r0 - (c - c_mid)
            if 0 <= r < height:
                mask[r, c] = 1.0
    elif direction == "flat_to_fall":
        for c in range(c_mid):
            mask[r0, c] = 1.0
        for c in range(c_mid, width):
            r = r0 + (c - c_mid)
            if 0 <= r < height:
                mask[r, c] = 1.0
    else:
        raise ValueError(f"Unknown direction: {direction}")

    mask = thicken_mask(mask, thickness=thickness)
    return normalize_template(mask)


def build_template_bank(dt: float, df: float) -> dict[str, np.ndarray]:
    width_short = sec_to_bin_width(0.20, dt)
    width_med = sec_to_bin_width(0.30, dt)

    thickness_small = hz_to_bin_thickness(60.0, df)
    thickness_med = hz_to_bin_thickness(120.0, df)

    slope_gentle = hz_per_sec_to_bin_slope(250.0, dt, df)
    slope_steep = hz_per_sec_to_bin_slope(500.0, dt, df)

    height = max(9, 2 * max(thickness_small, thickness_med) + 7)
    if height % 2 == 0:
        height += 1

    bank = {
        "flat_thin": make_flat_template(height=height, width=width_med, thickness=thickness_small),
        "flat_thick": make_flat_template(height=height, width=width_med, thickness=thickness_med),
        "rise_gentle": make_slope_template(height=height, width=width_med, slope_bins=slope_gentle, thickness=thickness_small),
        "fall_gentle": make_slope_template(height=height, width=width_med, slope_bins=-slope_gentle, thickness=thickness_small),
        "rise_steep": make_slope_template(height=height, width=width_short, slope_bins=slope_steep, thickness=thickness_small),
        "fall_steep": make_slope_template(height=height, width=width_short, slope_bins=-slope_steep, thickness=thickness_small),
        "corner_rise": make_corner_template(height=height, width=width_med, direction="flat_to_rise", thickness=thickness_small),
        "corner_fall": make_corner_template(height=height, width=width_med, direction="flat_to_fall", thickness=thickness_small),
    }
    return bank
