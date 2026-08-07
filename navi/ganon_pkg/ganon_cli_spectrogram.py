from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from scipy.ndimage import binary_closing, gaussian_filter, uniform_filter1d
from scipy.signal import decimate, spectrogram


def compute_spectrogram(
    signal: np.ndarray,
    sample_rate: float,
    decimation_factor: int,
    window_seconds: float,
    overlap_percent: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    if decimation_factor < 1:
        raise ValueError("Decimation factor must be >= 1")
    if window_seconds <= 0:
        raise ValueError("Window length must be > 0 seconds")
    if not (0.0 <= overlap_percent < 100.0):
        raise ValueError("Overlap percent must be in [0, 100)")
    if decimation_factor > 1:
        proc_signal = decimate(signal, decimation_factor, ftype="fir", zero_phase=True)
        proc_fs = sample_rate / decimation_factor
        print(
            f"[DECIMATION] applied factor={int(decimation_factor)} "
            f"raw_fs={float(sample_rate):.6g}Hz -> proc_fs={float(proc_fs):.6g}Hz "
            f"samples={int(np.asarray(signal).size)} -> {int(np.asarray(proc_signal).size)}"
        )
    else:
        proc_signal = signal.copy()
        proc_fs = sample_rate
        print(
            f"[DECIMATION] skipped factor={int(decimation_factor)} "
            f"fs={float(proc_fs):.6g}Hz samples={int(np.asarray(proc_signal).size)}"
        )
    if proc_signal.size < 8:
        raise ValueError("Signal is too short after decimation")
    nperseg = max(8, int(round(window_seconds * proc_fs)))
    nperseg = min(nperseg, proc_signal.size)
    if nperseg < 8:
        raise ValueError("Window is too short for a stable spectrogram")
    noverlap = int(round(nperseg * overlap_percent / 100.0))
    noverlap = min(noverlap, nperseg - 1)
    freqs, times, sxx = spectrogram(
        proc_signal,
        fs=proc_fs,
        window="hann",
        nperseg=nperseg,
        noverlap=noverlap,
        nfft=nperseg,
        detrend=False,
        scaling="density",
        mode="psd",
    )
    sxx = np.maximum(sxx, np.finfo(float).tiny)
    raw_sxx_db = 10.0 * np.log10(sxx)
    return freqs, times, raw_sxx_db, proc_fs


def find_long_zero_ranges(signal: np.ndarray, min_gap_samples: int) -> list[tuple[int, int]]:
    if min_gap_samples <= 0 or signal.size == 0:
        return []
    zero_mask = np.asarray(signal == 0)
    ranges: list[tuple[int, int]] = []
    gap_start: int | None = None
    for i, is_zero in enumerate(zero_mask):
        if is_zero and gap_start is None:
            gap_start = i
        elif not is_zero and gap_start is not None:
            if (i - gap_start) >= min_gap_samples:
                ranges.append((gap_start, i))
            gap_start = None
    if gap_start is not None and (len(zero_mask) - gap_start) >= min_gap_samples:
        ranges.append((gap_start, len(zero_mask)))
    return ranges


def build_valid_col_mask(
    times: np.ndarray,
    real_col_mask: np.ndarray,
    real_signal_chunk: np.ndarray,
    sample_rate: float,
    pad_seconds: float,
    gap_seconds_threshold: float,
) -> np.ndarray:
    valid_col_mask = np.zeros(len(times), dtype=bool)
    if real_col_mask is None or not np.any(real_col_mask):
        return valid_col_mask

    valid_col_mask[real_col_mask] = True
    gap_samples_threshold = int(round(max(0.0, gap_seconds_threshold) * sample_rate))
    long_gap_ranges = find_long_zero_ranges(real_signal_chunk, gap_samples_threshold)
    if not long_gap_ranges:
        return valid_col_mask

    real_times = times[real_col_mask] - float(pad_seconds)
    real_col_indices = np.where(real_col_mask)[0]
    for idx_local, t_local in zip(real_col_indices, real_times):
        sample_idx = int(round(t_local * sample_rate))
        if sample_idx < 0 or sample_idx >= len(real_signal_chunk):
            valid_col_mask[idx_local] = False
            continue
        for g0, g1 in long_gap_ranges:
            if g0 <= sample_idx < g1:
                valid_col_mask[idx_local] = False
                break
    return valid_col_mask


def apply_whitening_with_valid_mask(
    image: np.ndarray,
    valid_col_mask: np.ndarray,
    vertical: bool = False,
    horizontal: bool = False,
    vertical_mode: str = "global",
    vertical_band_hz: float = 0.0,
    freqs: np.ndarray | None = None,
) -> np.ndarray:
    display = image.copy()
    if valid_col_mask is None or not np.any(valid_col_mask):
        return display
    if horizontal:
        for i in range(display.shape[0]):
            background = np.median(display[i, valid_col_mask])
            display[i, valid_col_mask] = display[i, valid_col_mask] - background
    if vertical:
        col_indices = np.where(valid_col_mask)[0]
        cols = np.asarray(col_indices, dtype=int)
        if cols.size:
            mode = str(vertical_mode or "band").strip().lower()
            band_hz = max(0.0, float(vertical_band_hz))
            if mode == "local" and band_hz > 0.0:
                work = np.asarray(display[:, cols], dtype=np.float32)
                if freqs is not None and len(freqs) >= 2:
                    local_freqs = np.asarray(freqs, dtype=np.float32)
                    df = float(np.nanmedian(np.diff(local_freqs))) if local_freqs.size >= 2 else 0.0
                    if np.isfinite(df) and df > 0.0:
                        window_bins = max(3, int(round(float(band_hz) / df)))
                        if window_bins % 2 == 0:
                            window_bins += 1
                        freq_stride = 5
                        time_stride = 2
                        freq_idx = np.arange(0, work.shape[0], freq_stride, dtype=np.int32)
                        if freq_idx.size == 0 or freq_idx[-1] != work.shape[0] - 1:
                            freq_idx = np.unique(np.append(freq_idx, work.shape[0] - 1))
                        time_idx = np.arange(0, work.shape[1], time_stride, dtype=np.int32)
                        if time_idx.size == 0 or time_idx[-1] != work.shape[1] - 1:
                            time_idx = np.unique(np.append(time_idx, work.shape[1] - 1))
                        sampled_cols = work[:, time_idx]
                        fallback = np.nanmedian(sampled_cols, axis=0)
                        fallback = np.where(np.isfinite(fallback), fallback, 0.0).astype(np.float32, copy=False)
                        half_window = window_bins // 2
                        padded = np.pad(sampled_cols, ((half_window, half_window), (0, 0)), mode='edge')
                        try:
                            windows = np.lib.stride_tricks.sliding_window_view(padded, window_shape=window_bins, axis=0)
                            sampled_windows = windows[freq_idx, :, :]
                            sampled = np.nanmedian(sampled_windows, axis=2).astype(np.float32, copy=False)
                        except Exception:
                            finite_mask = np.isfinite(work).astype(np.float32)
                            filled = np.where(np.isfinite(work), work, 0.0).astype(np.float32, copy=False)
                            summed = uniform_filter1d(filled, size=window_bins, axis=0, mode='nearest') * window_bins
                            counts = uniform_filter1d(finite_mask, size=window_bins, axis=0, mode='nearest') * window_bins
                            local_baseline = np.divide(summed, counts, out=np.zeros_like(summed), where=counts > 0)
                            display[:, cols] = display[:, cols] - local_baseline
                        else:
                            if not np.all(np.isfinite(sampled)):
                                sampled = np.where(np.isfinite(sampled), sampled, fallback[np.newaxis, :])
                            if freq_idx.size == work.shape[0] and time_idx.size == work.shape[1]:
                                local_baseline = sampled
                            else:
                                interp_time = np.empty((freq_idx.size, work.shape[1]), dtype=np.float32)
                                full_time = np.arange(work.shape[1], dtype=np.float32)
                                sample_time = time_idx.astype(np.float32, copy=False)
                                for sample_row in range(freq_idx.size):
                                    interp_time[sample_row, :] = np.interp(full_time, sample_time, sampled[sample_row, :]).astype(np.float32, copy=False)
                                local_baseline = np.empty_like(work)
                                full_freq = np.arange(work.shape[0], dtype=np.float32)
                                sample_freq = freq_idx.astype(np.float32, copy=False)
                                for t_idx in range(work.shape[1]):
                                    local_baseline[:, t_idx] = np.interp(full_freq, sample_freq, interp_time[:, t_idx]).astype(np.float32, copy=False)
                            display[:, cols] = display[:, cols] - local_baseline
                    else:
                        background = np.median(display[:, cols], axis=0, keepdims=True)
                        display[:, cols] = display[:, cols] - background
                else:
                    background = np.median(display[:, cols], axis=0, keepdims=True)
                    display[:, cols] = display[:, cols] - background
            elif mode == "global" or band_hz <= 0.0:
                background = np.median(display[:, cols], axis=0, keepdims=True)
                display[:, cols] = display[:, cols] - background
            else:
                starts = np.arange(float(np.min(freqs)), float(np.max(freqs)) + band_hz, band_hz, dtype=float)
                if starts.size < 2:
                    starts = np.array([float(np.min(freqs)), float(np.max(freqs)) + band_hz], dtype=float)
                for bi in range(len(starts) - 1):
                    lo = starts[bi]
                    hi = starts[bi + 1]
                    if bi == len(starts) - 2:
                        row_idx = np.where((freqs >= lo) & (freqs <= hi))[0]
                    else:
                        row_idx = np.where((freqs >= lo) & (freqs < hi))[0]
                    if row_idx.size == 0:
                        continue
                    band_block = display[np.ix_(row_idx, cols)]
                    if band_block.size == 0:
                        continue
                    background = np.median(band_block, axis=0, keepdims=True)
                    display[np.ix_(row_idx, cols)] = band_block - background
    return display


def apply_spectrogram_smoothing(image: np.ndarray, sigma_freq: float, sigma_time: float) -> np.ndarray:
    arr = np.asarray(image, dtype=float)
    if arr.size == 0:
        return arr
    if sigma_freq <= 0.0 and sigma_time <= 0.0:
        return arr
    return gaussian_filter(arr, sigma=(max(0.0, sigma_freq), max(0.0, sigma_time)), mode="nearest")


def apply_spectrogram_gap_fill(image: np.ndarray, times_axis: np.ndarray, percentile: float, max_gap_seconds: float) -> np.ndarray:
    arr = np.asarray(image, dtype=float)
    if arr.size == 0:
        return arr
    finite_mask = np.isfinite(arr)
    finite = arr[finite_mask]
    if finite.size == 0:
        return arr
    if max_gap_seconds <= 0.0:
        return arr
    level = float(np.percentile(finite, float(percentile)))
    seed_mask = np.zeros(arr.shape, dtype=bool)
    seed_mask[finite_mask] = arr[finite_mask] >= level
    if not np.any(seed_mask):
        return arr
    dt = float(np.median(np.diff(np.asarray(times_axis, dtype=float)))) if times_axis is not None and len(times_axis) > 1 else 0.0
    if dt <= 0.0:
        return arr
    max_gap_bins = int(max(0, round(float(max_gap_seconds) / dt)))
    if max_gap_bins <= 0:
        return arr
    structure = np.ones((1, max_gap_bins + 2), dtype=bool)
    bridged_mask = binary_closing(seed_mask, structure=structure)
    fill_mask = bridged_mask & (~seed_mask) & finite_mask
    if not np.any(fill_mask):
        return arr
    filled = arr.copy()
    # Fill each bridged pixel with the mean of the nearest seed value to its left and
    # right in the same row. Vectorized: a per-row forward-fill gives nearest-left,
    # backward-fill gives nearest-right (seeds are finite by construction). This is
    # bit-for-bit identical to the old per-pixel Python loop but ~27x faster — and
    # gap-fill was ~90% of detection time (the loop did ~1M np.mean([a,b]) calls).
    def _ffill_row(vals: np.ndarray) -> np.ndarray:
        cols = np.arange(vals.shape[1])[None, :]
        idx = np.where(~np.isnan(vals), cols, -1)
        np.maximum.accumulate(idx, axis=1, out=idx)
        got = np.take_along_axis(vals, np.where(idx < 0, 0, idx), axis=1)
        got[idx < 0] = np.nan  # no seed to the left yet
        return got

    seed_vals = np.where(seed_mask, arr, np.nan)
    both = np.stack([_ffill_row(seed_vals), _ffill_row(seed_vals[:, ::-1])[:, ::-1]])
    cnt = np.count_nonzero(~np.isnan(both), axis=0)        # 0, 1, or 2 sides present
    with np.errstate(invalid="ignore", divide="ignore"):
        mean_lr = np.nansum(both, axis=0) / cnt            # cnt==0 -> nan (excluded below)
    fm = fill_mask & (cnt > 0)
    filled[fm] = mean_lr[fm]
    return filled


def compute_search_spectrogram_for_signal(
    signal: np.ndarray,
    sample_rate: float,
    decimation_factor: int,
    window_seconds: float,
    overlap_percent: float,
    vertical_whiten: bool,
    horizontal_whiten: bool,
    pad_enabled: bool,
    pad_seconds: float,
    gap_whitening_min_seconds: float,
    smooth_sigma_freq: float = 0.0,
    smooth_sigma_time: float = 0.0,
    gap_fill_percentile: float = 97.5,
    gap_fill_max_gap_seconds: float = 0.0,
    vertical_whiten_mode: str = "global",
    vertical_whiten_band_hz: float = 0.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    if pad_enabled and pad_seconds > 0.0:
        pad_samples = int(round(pad_seconds * sample_rate))
        signal_for_spec = np.pad(signal, (pad_samples, pad_samples), mode="constant")
        real_start_s = pad_seconds
    else:
        signal_for_spec = signal
        real_start_s = 0.0

    freqs, times, raw_sxx_db, proc_fs = compute_spectrogram(
        signal=signal_for_spec,
        sample_rate=sample_rate,
        decimation_factor=decimation_factor,
        window_seconds=window_seconds,
        overlap_percent=overlap_percent,
    )

    real_duration_s = len(signal) / float(sample_rate)
    real_end_s = real_start_s + real_duration_s
    real_col_mask = (times >= real_start_s) & (times <= real_end_s)
    if not np.any(real_col_mask):
        raise RuntimeError("No real data columns found in spectrogram")

    valid_col_mask = build_valid_col_mask(
        times=times,
        real_col_mask=real_col_mask,
        real_signal_chunk=np.asarray(signal),
        sample_rate=sample_rate,
        pad_seconds=real_start_s,
        gap_seconds_threshold=gap_whitening_min_seconds,
    )

    display = apply_whitening_with_valid_mask(
        raw_sxx_db,
        valid_col_mask=valid_col_mask,
        vertical=vertical_whiten,
        horizontal=horizontal_whiten,
        vertical_mode=vertical_whiten_mode,
        vertical_band_hz=vertical_whiten_band_hz,
        freqs=freqs,
    )
    display = apply_spectrogram_smoothing(display, smooth_sigma_freq, smooth_sigma_time)
    cropped_times = times[real_col_mask] - real_start_s
    cropped_display = display[:, real_col_mask]
    cropped_display = apply_spectrogram_gap_fill(
        cropped_display,
        cropped_times,
        gap_fill_percentile,
        gap_fill_max_gap_seconds,
    )

    cropped_raw = raw_sxx_db[:, real_col_mask]
    return freqs, cropped_times, cropped_display, cropped_raw, proc_fs


def slice_time_roi(
    image: np.ndarray,
    times_axis: np.ndarray,
    roi_seconds: tuple[float, float] | None,
) -> tuple[np.ndarray, np.ndarray, int, int]:
    if roi_seconds is None:
        return image, times_axis, 0, image.shape[1]
    roi_start, roi_end = roi_seconds
    time_mask = (times_axis >= roi_start) & (times_axis <= roi_end)
    if not np.any(time_mask):
        raise RuntimeError("ROI does not overlap the spectrogram time axis")
    col_idx = np.where(time_mask)[0]
    c0, c1 = int(col_idx[0]), int(col_idx[-1]) + 1
    return image[:, c0:c1], times_axis[c0:c1], c0, c1


def save_spectrogram_npz(path: str | None, image: np.ndarray, freqs: np.ndarray, times_axis: np.ndarray, start_time: datetime) -> None:
    if not path:
        return
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(out, image=image, freqs=freqs, times=times_axis, start_time=start_time.isoformat())


def spectrogram_export_chunk_worker(task: dict[str, Any]) -> dict[str, Any] | None:
    """Whitened chunk spectrogram only (no templates / detection). Picklable for ProcessPoolExecutor."""
    signal_chunk = np.asarray(task["signal_chunk"])
    real_signal_chunk = np.asarray(task["real_signal_chunk"])
    sample_rate = float(task["sample_rate"])
    freqs, times, raw_sxx_db, _proc_fs = compute_spectrogram(
        signal=signal_chunk,
        sample_rate=sample_rate,
        decimation_factor=int(task["decimation_factor"]),
        window_seconds=float(task["window_seconds"]),
        overlap_percent=float(task["overlap_percent"]),
    )

    real_duration_s = len(real_signal_chunk) / sample_rate
    real_start_s = float(task["pad_seconds"])
    real_end_s = real_start_s + real_duration_s
    real_col_mask = (times >= real_start_s) & (times <= real_end_s)
    if not np.any(real_col_mask):
        return None

    valid_col_mask = build_valid_col_mask(
        times=times,
        real_col_mask=real_col_mask,
        real_signal_chunk=real_signal_chunk,
        sample_rate=sample_rate,
        pad_seconds=real_start_s,
        gap_seconds_threshold=float(task.get("gap_whitening_min_seconds", 0.0)),
    )
    display = apply_whitening_with_valid_mask(
        raw_sxx_db,
        valid_col_mask=valid_col_mask,
        vertical=bool(task["vertical_whiten"]),
        horizontal=bool(task["horizontal_whiten"]),
        vertical_mode=str(task.get("vertical_whiten_mode", "global") or "global"),
        vertical_band_hz=float(task.get("vertical_whiten_band_hz", 0.0) or 0.0),
        freqs=freqs,
    )
    display = apply_spectrogram_smoothing(
        display,
        float(task.get("smooth_sigma_freq", 0.0) or 0.0),
        float(task.get("smooth_sigma_time", 0.0) or 0.0),
    )

    cropped_times_local = times[real_col_mask] - real_start_s
    global_times = np.asarray(cropped_times_local + float(task["chunk_start_time"]), dtype=np.float64)
    cropped_display = display[:, real_col_mask]
    cropped_display = apply_spectrogram_gap_fill(
        cropped_display,
        cropped_times_local,
        float(task.get("gap_fill_percentile", 97.5) or 97.5),
        float(task.get("gap_fill_max_gap_seconds", 0.0) or 0.0),
    )
    cropped_raw = raw_sxx_db[:, real_col_mask]

    roi_seconds = task.get("roi_seconds")
    if roi_seconds is not None:
        roi_start, roi_end = roi_seconds
        time_mask_roi = (global_times >= roi_start) & (global_times <= roi_end)
        if not np.any(time_mask_roi):
            return None
        col_idx = np.where(time_mask_roi)[0]
        c0, c1 = int(col_idx[0]), int(col_idx[-1]) + 1
        cropped_display = cropped_display[:, c0:c1]
        cropped_raw = cropped_raw[:, c0:c1]
        global_times = global_times[c0:c1]

    out: dict[str, Any] = {
        "chunk_idx": int(task["chunk_idx"]),
        "freqs": freqs,
        "display_sxx_db": cropped_display,
        "times_sec_from_clip_start": global_times,
        "chunk_start_sec": float(task["chunk_start_time"]),
        "real_duration_sec": float(real_duration_s),
        "sample_rate": sample_rate,
    }
    if bool(task.get("export_include_raw_sxx")):
        out["raw_sxx_db"] = cropped_raw
    return out
