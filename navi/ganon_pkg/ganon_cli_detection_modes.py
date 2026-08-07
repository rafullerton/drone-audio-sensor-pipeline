from __future__ import annotations

import argparse
import gc
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np

from ganon_cli_spectrogram import (
    apply_spectrogram_gap_fill,
    apply_spectrogram_smoothing,
    apply_whitening_with_valid_mask,
    build_valid_col_mask,
    compute_search_spectrogram_for_signal,
    compute_spectrogram,
    save_spectrogram_npz,
    slice_time_roi,
    spectrogram_export_chunk_worker,
)
from ganon_cli_pipeline import _effective_chunk_pool_workers_for_qst_outer_parallelism


# Logging helpers are injected from ganon_cli_local_white at runtime to avoid circular imports.
_log_detector_config = None
_log_template_response_summary = None
_dvprint = None
_detection_verbose_logs = None
_chunk_label = None


def configure_detection_mode_logging(
    *,
    log_detector_config: Any,
    log_template_response_summary: Any,
    dvprint: Any,
    detection_verbose_logs: Any,
    chunk_label: Any,
) -> None:
    global _log_detector_config, _log_template_response_summary, _dvprint, _detection_verbose_logs, _chunk_label
    _log_detector_config = log_detector_config
    _log_template_response_summary = log_template_response_summary
    _dvprint = dvprint
    _detection_verbose_logs = detection_verbose_logs
    _chunk_label = chunk_label


# Additional helper hooks injected from ganon_cli_local_white at runtime.
parse_harmonic_spec = None
valid_chunk_indices = None
choose_workers = None
_try_summary_candidate_from_chunk_result = None
load_wav_data_with_meta = None
_log_waveform_stats = None
_log_response_matrix_stats = None
_log_chunk_identity = None
filter_detections_for_chunk = None
summary_candidate_passes_max_correlation_threshold = None
summary_candidate_passes_filters = None
largest_bbox_freq_gap_between_detections_hz = None
_summary_hz_gap_allowed_by_config = None
compute_summary_features_from_arrays = None
_features_with_summary_raw_detection_largest_hz_gap = None
_infer_cli_harmonic_metadata = None
_summary_render_info = None
collect_summary_member_detection_json_records = None
summary_candidate_passes_feature_filters = None
tp_model_evaluate_summary = None
_build_render_annotation_lines = None
build_summary_candidate_with_car_and_outside = None
parse_standard_wav_filename = None
probe_wav_directory_for_context = None


def configure_detection_mode_helpers(
    **helpers: Any,
) -> None:
    globals().update(helpers)


def _hydrate_wav_directory_chunk_task(task: dict[str, Any]) -> dict[str, Any]:
    """Load one directory tile from disk; used so we never hold all directory WAVs in RAM at once."""
    if not task.get("defer_wav_directory_load"):
        return task
    out = dict(task)
    module_root = str(Path(str(out["module_root"])).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from data_loader import load_wav_file

    wav_path = Path(str(out["wav_path"]))
    data, fs, start_time, _, _meta = load_wav_data_with_meta(load_wav_file, wav_path)
    if start_time is None:
        raise RuntimeError(f"Could not determine start time for {wav_path}")
    ref = float(out["sample_rate_ref"])
    if abs(float(fs) - ref) > 1e-3:
        raise RuntimeError(f"Sample rate mismatch in directory WAVs: {fs} != {ref}")
    pad_seconds = float(out.get("pad_seconds") or 0.0)
    pad_enabled = bool(out.get("pad_enabled", False))
    real_signal_chunk = np.asarray(data)
    if real_signal_chunk.ndim != 1:
        real_signal_chunk = real_signal_chunk.reshape(-1)
    if pad_enabled and pad_seconds > 0.0:
        pad_samples = int(round(pad_seconds * float(fs)))
        signal_chunk = np.pad(real_signal_chunk, (pad_samples, pad_samples), mode="constant")
    else:
        signal_chunk = real_signal_chunk
    out["signal_chunk"] = signal_chunk
    out["real_signal_chunk"] = real_signal_chunk
    out["sample_rate"] = float(fs)
    out.pop("defer_wav_directory_load", None)
    out.pop("sample_rate_ref", None)
    return out


def _template_chunk_worker(task: dict[str, Any]) -> dict[str, Any] | None:
    if task.get("defer_wav_directory_load"):
        task = _hydrate_wav_directory_chunk_task(dict(task))
    module_root = str(Path(task["module_root"]).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from template_matcher import run_template_bank

    signal_chunk = np.asarray(task["signal_chunk"])
    real_signal_chunk = np.asarray(task["real_signal_chunk"])
    if _detection_verbose_logs():
        _log_waveform_stats("WAVEFORM SIGNAL CHUNK", signal_chunk, chunk_idx=int(task["chunk_idx"]), sample_rate=float(task["sample_rate"]))
        _log_waveform_stats("WAVEFORM REAL CHUNK", real_signal_chunk, chunk_idx=int(task["chunk_idx"]), sample_rate=float(task["sample_rate"]))
    freqs, times, raw_sxx_db, proc_fs = compute_spectrogram(
        signal=signal_chunk,
        sample_rate=float(task["sample_rate"]),
        decimation_factor=int(task["decimation_factor"]),
        window_seconds=float(task["window_seconds"]),
        overlap_percent=float(task["overlap_percent"]),
    )

    real_duration_s = len(real_signal_chunk) / float(task["sample_rate"])
    real_start_s = float(task["pad_seconds"])
    real_end_s = real_start_s + real_duration_s
    real_col_mask = (times >= real_start_s) & (times <= real_end_s)
    if not np.any(real_col_mask):
        return None

    valid_col_mask = build_valid_col_mask(
        times=times,
        real_col_mask=real_col_mask,
        real_signal_chunk=real_signal_chunk,
        sample_rate=float(task["sample_rate"]),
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
    if _detection_verbose_logs():
        _log_response_matrix_stats("CHUNK RAW SXX", raw_sxx_db[:, real_col_mask], chunk_idx=int(task["chunk_idx"]))
        _log_response_matrix_stats("CHUNK DISPLAY SXX", display[:, real_col_mask], chunk_idx=int(task["chunk_idx"]))
        for name, tmpl in sorted((task["template_bank"] or {}).items(), key=lambda kv: str(kv[0])):
            _log_response_matrix_stats(f"TEMPLATE BANK {name}", tmpl, chunk_idx=int(task["chunk_idx"]))

    cropped_times_local = times[real_col_mask] - real_start_s
    cropped_display = display[:, real_col_mask]
    cropped_display = apply_spectrogram_gap_fill(
        cropped_display,
        cropped_times_local,
        float(task.get("gap_fill_percentile", 97.5) or 97.5),
        float(task.get("gap_fill_max_gap_seconds", 0.0) or 0.0),
    )
    cropped_raw = raw_sxx_db[:, real_col_mask]
    global_times = cropped_times_local + float(task["chunk_start_time"])

    roi_seconds = task.get("roi_seconds")
    if roi_seconds is not None:
        roi_start, roi_end = roi_seconds
        time_mask_roi = (global_times >= roi_start) & (global_times <= roi_end)
        if not np.any(time_mask_roi):
            out_roi: dict[str, Any] = {
                "chunk_idx": int(task["chunk_idx"]),
                "freqs": freqs,
                "proc_fs": proc_fs,
                "times_local": cropped_times_local,
                "template_responses": {name: np.full((len(freqs), len(cropped_times_local)), np.nan, dtype=np.float64) for name in task["template_bank"].keys()},
                "real_signal_chunk": real_signal_chunk,
                "chunk_start_time": float(task["chunk_start_time"]),
                "display_sxx_db": cropped_display,
                "raw_sxx_db": cropped_raw,
            }
            if task.get("wav_path"):
                out_roi["wav_path"] = task["wav_path"]
            return out_roi
        col_idx = np.where(time_mask_roi)[0]
        c0, c1 = int(col_idx[0]), int(col_idx[-1]) + 1
        roi_image = cropped_display[:, c0:c1]
        local_responses = run_template_bank(roi_image, task["template_bank"])
        expanded_responses = {}
        for name, resp in local_responses.items():
            full_resp = np.full((len(freqs), len(cropped_times_local)), np.nan, dtype=np.float64)
            full_resp[:, c0:c1] = resp
            expanded_responses[name] = full_resp
        cropped_local_responses = expanded_responses
    else:
        local_responses = run_template_bank(cropped_display, task["template_bank"])
        cropped_local_responses = {name: resp for name, resp in local_responses.items()}

    out: dict[str, Any] = {
        "chunk_idx": int(task["chunk_idx"]),
        "freqs": freqs,
        "proc_fs": proc_fs,
        "times_local": cropped_times_local,
        "template_responses": cropped_local_responses,
        "real_signal_chunk": real_signal_chunk,
        "chunk_start_time": float(task["chunk_start_time"]),
        "display_sxx_db": cropped_display,
        "raw_sxx_db": cropped_raw,
    }
    if task.get("wav_path"):
        out["wav_path"] = task["wav_path"]
    return out


def _detect_chunk_worker(task: dict[str, Any]) -> dict[str, Any]:
    module_root = str(Path(task["module_root"]).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from template_matcher import stack_correlation_maps
    from detection_utils import detect_all_templates

    local_template_responses = task["template_responses"]
    chunk_idx = int(task["chunk_idx"])
    high_value = float(task["high_value"])
    low_value = float(task["low_value"])
    if _detection_verbose_logs():
        for name, resp in sorted(local_template_responses.items(), key=lambda kv: str(kv[0])):
            _log_response_matrix_stats(f"template={name}", resp, chunk_idx=chunk_idx)
    local_stacked = stack_correlation_maps(local_template_responses, mode="max")
    _log_response_matrix_stats(
        "stacked",
        local_stacked,
        chunk_idx=chunk_idx,
        high_threshold=high_value,
        low_threshold=low_value,
    )
    detections, _ = detect_all_templates(
        responses={"stacked": local_stacked},
        high_mode=task["threshold_mode"],
        high_value=task["high_value"],
        low_mode=task["threshold_mode"],
        low_value=task["low_value"],
        max_detections_per_template=int(task["max_detections_per_template"]),
    )
    out: dict[str, Any] = {
        "chunk_idx": int(task["chunk_idx"]),
        "chunk_start_time": float(task["chunk_start_time"]),
        "detections": detections,
        "times_local": np.asarray(task["times_local"]),
        "freqs": np.asarray(task["freqs"]),
        "real_signal_chunk": np.asarray(task["real_signal_chunk"]),
        "display_sxx_db": np.asarray(task["display_sxx_db"]),
        "stacked_corr_matrix": np.asarray(local_stacked),
    }
    if task.get("raw_sxx_db") is not None:
        out["raw_sxx_db"] = np.asarray(task["raw_sxx_db"])
    return out


# -----------------------------
# Context loading
# -----------------------------

def run_full_mode(ctx: RuntimeContext, args: argparse.Namespace, timings: dict[str, float]) -> list[SummaryCandidate]:
    from template_matcher import run_template_bank, stack_correlation_maps
    from detection_utils import detect_all_templates

    pad_enabled = bool(ctx.template_chunking_cfg.get("pad_wav_with_zeros", False))
    pad_seconds = float(ctx.template_chunking_cfg.get("pad_seconds_each_side", 27.5)) if pad_enabled else 0.0
    gap_whitening_min_seconds = float(ctx.detection_config.get("gap_whitening_min_seconds", 2.0))

    t0 = time.perf_counter()
    freqs, times_axis, display_sxx_db, raw_sxx_db, proc_fs = compute_search_spectrogram_for_signal(
        signal=ctx.signal,
        sample_rate=ctx.sample_rate,
        decimation_factor=ctx.decimation_factor,
        window_seconds=ctx.window_seconds,
        overlap_percent=ctx.overlap_percent,
        vertical_whiten=ctx.vertical_whiten,
        horizontal_whiten=ctx.horizontal_whiten,
        pad_enabled=pad_enabled,
        pad_seconds=pad_seconds,
        gap_whitening_min_seconds=gap_whitening_min_seconds,
        smooth_sigma_freq=float(spec_cfg.get("spectrogram_smooth_sigma_freq", 0.0) or 0.0),
        smooth_sigma_time=float(spec_cfg.get("spectrogram_smooth_sigma_time", 0.0) or 0.0),
        gap_fill_percentile=float(spec_cfg.get("spectrogram_gap_fill_percentile", 97.5) or 97.5),
        gap_fill_max_gap_seconds=float(spec_cfg.get("spectrogram_gap_fill_max_gap_seconds", 0.0) or 0.0),
        vertical_whiten_mode=str(spec_cfg.get("vertical_whiten_mode", "global") or "global"),
        vertical_whiten_band_hz=float(spec_cfg.get("vertical_whiten_band_hz", 0.0) or 0.0),
    )
    timings["create_initial_spectrogram"] = time.perf_counter() - t0

    if args.save_combined_spectrogram_npz:
        save_spectrogram_npz(args.save_combined_spectrogram_npz, display_sxx_db, freqs, times_axis, ctx.start_time)

    t0 = time.perf_counter()
    search_image, _search_times, col0, col1 = slice_time_roi(display_sxx_db, times_axis, ctx.roi_seconds)
    local_responses = run_template_bank(search_image, ctx.template_bank)
    if not local_responses:
        raise RuntimeError("Template matching produced no responses")
    full_responses = {}
    for name, resp in local_responses.items():
        full = np.full((len(freqs), len(times_axis)), np.nan, dtype=np.float64)
        full[:, col0:col1] = resp
        full_responses[name] = full
    timings["run_templates"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    detection_source = ctx.detection_config.get("detection_source", "Stacked Correlation")
    if detection_source == "Stacked Correlation":
        stacked = stack_correlation_maps(full_responses, mode="max")
        template_responses = {"stacked": stacked}
    else:
        template_responses = dict(full_responses)
    timings["create_correlation_matrix"] = time.perf_counter() - t0

    harmonic_text = str(ctx.detection_config.get("harmonics_allowed", ""))
    harmonic_spec = parse_harmonic_spec(harmonic_text) if harmonic_text.strip() else None
    threshold_mode = str(ctx.detection_config.get("threshold_mode", "percentile"))
    high_threshold = float(ctx.detection_config.get("high_threshold", 99.5))
    low_threshold = float(ctx.detection_config.get("low_threshold", 98.0))
    chunk_duration = float(ctx.detection_config.get("chunk_duration", 0.0))
    min_consecutive = int(ctx.detection_config.get("min_consecutive_chunks", 1))
    run_features = bool(ctx.detection_config.get("run_features", True))
    stop_after_first = bool(ctx.detection_config.get("stop_after_first_summary_json", False))
    accept_low_tp = bool(getattr(args, "emit_summary_json_despite_tp_threshold", False))

    candidates: list[SummaryCandidate] = []
    detector_start = time.perf_counter()

    if chunk_duration <= 0 or times_axis is None or len(times_axis) == 0:
        detections, _ = detect_all_templates(
            responses=template_responses,
            high_mode=threshold_mode,
            high_value=high_threshold,
            low_mode=threshold_mode,
            low_value=low_threshold,
            max_detections_per_template=int(args.max_detections_per_template),
        )
        raw_before_full = list(detections)
        filtered = filter_detections_for_chunk(
            detections=detections,
            times=times_axis,
            freqs=freqs,
            corr_matrix=chunk_responses.get("stacked_corr_matrix") if isinstance(chunk_responses, dict) else None,
            signal=ctx.signal,
            sample_rate=ctx.sample_rate,
            detection_config=ctx.detection_config,
            harmonic_spec=harmonic_spec,
            verbose=args.verbose,
        )
        if filtered:
            start_s = min(float(times_axis[d.bbox_cols[0]]) for d in filtered)
            end_s = max(float(times_axis[d.bbox_cols[1]]) for d in filtered)
            min_row = min(d.bbox_rows[0] for d in filtered)
            max_row = max(d.bbox_rows[1] for d in filtered)
            min_row = max(0, min(min_row, len(freqs) - 1))
            max_row = max(0, min(max_row, len(freqs) - 1))
            min_f = float(freqs[min_row])
            max_f = float(freqs[max_row])
            max_corr = max(float(d.peak_value) for d in filtered)
            if summary_candidate_passes_max_correlation_threshold(
                max_corr, ctx.detection_config, verbose=args.verbose, chunk_idx=0, stats=ctx.rejection_stats
            ) and summary_candidate_passes_filters(min_f, ctx.detection_config, verbose=args.verbose, chunk_idx=0, max_freq=max_f, stats=ctx.rejection_stats):
                dc = ctx.detection_config
                gap_hz = float(largest_bbox_freq_gap_between_detections_hz(filtered, freqs))
                if _summary_hz_gap_allowed_by_config(
                    gap_hz, dc, verbose=args.verbose, context="full-mode summary (CLI)", stats=ctx.rejection_stats
                ):
                    if run_features:
                        min_col = int(np.searchsorted(times_axis, start_s))
                        max_col = int(np.searchsorted(times_axis, end_s))
                        min_col = max(0, min(min_col, len(times_axis) - 1))
                        max_col = max(0, min(max_col, len(times_axis) - 1))
                        min_row = max(0, min(min_row, len(freqs) - 1))
                        max_row = max(0, min(max_row, len(freqs) - 1))
                        features = compute_summary_features_from_arrays(
                            display_sxx_db=raw_sxx_db,
                            times=times_axis,
                            freqs=freqs,
                            min_col=min_col,
                            max_col=max_col,
                            min_row=min_row,
                            max_row=max_row,
                            chunk_detections=filtered,
                            real_signal_chunk=ctx.signal,
                            sample_rate=ctx.sample_rate,
                            start_seconds=start_s,
                            end_seconds=end_s,
                            feature_fmin_hz=dc.get("feature_freq_min_hz"),
                            feature_fmax_hz=dc.get("feature_freq_max_hz"),
                        )
                    else:
                        features = {}
                    features = _features_with_summary_raw_detection_largest_hz_gap(features, gap_hz)
                    harmonic_meta_preview = _infer_cli_harmonic_metadata(
                        filtered,
                        times_axis,
                        freqs,
                        0.0,
                        ctx.start_time,
                        dc,
                    )
                    best_family_preview = harmonic_meta_preview.get("best_family") if isinstance(harmonic_meta_preview, dict) else None
                    harmonic_line_freqs_hz: list[float] = []
                    harmonic_line_label = None
                    if isinstance(best_family_preview, dict):
                        family_name = str(best_family_preview.get("signal_name", "") or "").strip()
                        members = list(best_family_preview.get("members") or [])
                        for member in members:
                            try:
                                cf = float(member.get("center_f_hz"))
                            except (TypeError, ValueError):
                                continue
                            if np.isfinite(cf):
                                harmonic_line_freqs_hz.append(cf)
                        harmonic_line_freqs_hz = sorted(set(float(x) for x in harmonic_line_freqs_hz if np.isfinite(x)))
                        if family_name:
                            harmonic_line_label = family_name
                    render_info = _summary_render_info(
                        spectrogram_db=display_sxx_db,
                        freqs=freqs,
                        times_sec=times_axis,
                        detection_start_sec=float(start_s),
                        detection_end_sec=float(end_s),
                        min_freq_hz=float(min_f),
                        max_freq_hz=float(max_f),
                        station=str(ctx.station or "unknown_station"),
                        channel=str(ctx.channel),
                        harmonic_line_freqs_hz=harmonic_line_freqs_hz,
                        harmonic_line_label=harmonic_line_label,
                        correlation_matrix=stacked if detection_source == "Stacked Correlation" else None,
                        individual_detections=collect_summary_member_detection_json_records(filtered, times_axis, freqs, 0.0, ctx.start_time),
                    )
                    if summary_candidate_passes_feature_filters(
                        features,
                        dc,
                        verbose=args.verbose,
                        chunk_idx=0,
                    ):
                        ok_ml, ml_prob, p1, p2 = tp_model_evaluate_summary(
                        features,
                        dc,
                        ctx.detection_config_path,
                        "full-mode summary (CLI)",
                        accept_below_threshold=accept_low_tp,
                    )
                        if ok_ml:
                            harmonic_meta_preview = _infer_cli_harmonic_metadata(
                                filtered,
                                times_axis,
                                freqs,
                                0.0,
                                ctx.start_time,
                                dc,
                            )
                            best_family_preview = harmonic_meta_preview.get("best_family") if isinstance(harmonic_meta_preview, dict) else None
                            harmonic_line_freqs_hz: list[float] = []
                            harmonic_line_label = None
                            if isinstance(best_family_preview, dict):
                                family_name = str(best_family_preview.get("signal_name", "") or "").strip()
                                members = list(best_family_preview.get("members") or [])
                                for member in members:
                                    try:
                                        cf = float(member.get("center_f_hz"))
                                    except (TypeError, ValueError):
                                        continue
                                    if np.isfinite(cf):
                                        harmonic_line_freqs_hz.append(cf)
                                harmonic_line_freqs_hz = sorted(set(float(x) for x in harmonic_line_freqs_hz if np.isfinite(x)))
                                if family_name:
                                    harmonic_line_label = family_name
                            render_info = _summary_render_info(
                                spectrogram_db=display_sxx_db,
                                freqs=freqs,
                                times_sec=times_axis,
                                detection_start_sec=float(start_s),
                                detection_end_sec=float(end_s),
                                min_freq_hz=float(min_f),
                                max_freq_hz=float(max_f),
                                station=str(ctx.station or "unknown_station"),
                                channel=str(ctx.channel),
                                recording_start_utc=ctx.start_time,
                                annotation_lines=_build_render_annotation_lines(
                                    start_time_utc=ctx.start_time + timedelta(seconds=float(start_s)),
                                    correlation=float(max_corr),
                                    features=features,
                                    detection_config=dc,
                                    prob_tp_stage1=p1,
                                    prob_tp_stage2=p2,
                                    primary_harmonic_family=best_family_preview if isinstance(best_family_preview, dict) else None,
                                ),
                                harmonic_line_freqs_hz=harmonic_line_freqs_hz,
                                harmonic_line_label=harmonic_line_label,
                                correlation_matrix=stacked if detection_source == "Stacked Correlation" else None,
                                individual_detections=collect_summary_member_detection_json_records(filtered, times_axis, freqs, 0.0, ctx.start_time),
                            )
                            candidates.append(
                            build_summary_candidate_with_car_and_outside(
                                chunk_idx=0,
                                start_seconds=float(start_s),
                                end_seconds=float(end_s),
                                min_freq=min_f,
                                max_freq=max_f,
                                correlation=max_corr,
                                station=ctx.station or "unknown_station",
                                network=ctx.network,
                                channel=ctx.channel,
                                features=features,
                                prob_tp=ml_prob,
                                start_time=ctx.start_time,
                                prob_tp_stage1=p1,
                                prob_tp_stage2=p2,
                                raw_detections=raw_before_full,
                                summary_member_detections=filtered,
                                times=times_axis,
                                freqs=freqs,
                                signal=ctx.signal,
                                sample_rate=ctx.sample_rate,
                                dc=dc,
                                sum_t0=float(start_s),
                                sum_t1=float(end_s),
                                sum_f0=min_f,
                                sum_f1=max_f,
                                chunk_start_time=0.0,
                                spectrogram_render=render_info,
                            )
                        )
    else:
        total_duration = float(times_axis[-1] - times_axis[0])
        num_chunks = int(np.ceil(total_duration / chunk_duration))
        for chunk_idx in range(num_chunks):
            chunk_start_time = float(times_axis[0] + chunk_idx * chunk_duration)
            chunk_end_time = min(chunk_start_time + chunk_duration, float(times_axis[-1]))
            col_start = int(np.searchsorted(times_axis, chunk_start_time))
            col_end = int(np.searchsorted(times_axis, chunk_end_time))
            if col_end <= col_start:
                continue
            chunk_responses = {name: corr[:, col_start:col_end] for name, corr in template_responses.items()}
            detections, _ = detect_all_templates(
                responses=chunk_responses,
                high_mode=threshold_mode,
                high_value=high_threshold,
                low_mode=threshold_mode,
                low_value=low_threshold,
                max_detections_per_template=int(args.max_detections_per_template),
            )
            for det in detections:
                det.peak_col += col_start
                det.bbox_cols = (det.bbox_cols[0] + col_start, det.bbox_cols[1] + col_start)
            raw_before_slice = list(detections)
            filtered = filter_detections_for_chunk(
                detections=detections,
                times=times_axis,
                freqs=freqs,
                corr_matrix=chunk_responses.get("stacked_corr_matrix") if isinstance(chunk_responses, dict) else None,
                signal=ctx.signal,
                sample_rate=ctx.sample_rate,
                detection_config=ctx.detection_config,
                harmonic_spec=harmonic_spec,
                verbose=args.verbose,
            )
            filtered = _merge_overlapping_filtered_detections(
                filtered,
                times_axis,
                freqs,
                ctx.detection_config,
            )
            if filtered:
                start_s = min(float(times_axis[d.bbox_cols[0]]) for d in filtered)
                end_s = max(float(times_axis[d.bbox_cols[1]]) for d in filtered)
                min_row = min(d.bbox_rows[0] for d in filtered)
                max_row = max(d.bbox_rows[1] for d in filtered)
                min_row = max(0, min(min_row, len(freqs) - 1))
                max_row = max(0, min(max_row, len(freqs) - 1))
                min_f = float(freqs[min_row])
                max_f = float(freqs[max_row])
                max_corr = max(float(d.peak_value) for d in filtered)
                if summary_candidate_passes_max_correlation_threshold(
                    max_corr, ctx.detection_config, verbose=args.verbose, chunk_idx=chunk_idx, stats=ctx.rejection_stats
                ) and summary_candidate_passes_filters(min_f, ctx.detection_config, verbose=args.verbose, chunk_idx=chunk_idx, max_freq=max_f, stats=ctx.rejection_stats):
                    dc = ctx.detection_config
                    gap_hz = float(largest_bbox_freq_gap_between_detections_hz(filtered, freqs))
                    if _summary_hz_gap_allowed_by_config(
                        gap_hz,
                        dc,
                        verbose=args.verbose,
                        context=f"full-mode time-chunk {chunk_idx} summary (CLI)",
                        stats=ctx.rejection_stats,
                    ):
                        if run_features:
                            min_col = int(np.searchsorted(times_axis, start_s))
                            max_col = int(np.searchsorted(times_axis, end_s))
                            min_col = max(0, min(min_col, len(times_axis) - 1))
                            max_col = max(0, min(max_col, len(times_axis) - 1))
                            min_row = max(0, min(min_row, len(freqs) - 1))
                            max_row = max(0, min(max_row, len(freqs) - 1))
                            features = compute_summary_features_from_arrays(
                                display_sxx_db=raw_sxx_db,
                                times=times_axis,
                                freqs=freqs,
                                min_col=min_col,
                                max_col=max_col,
                                min_row=min_row,
                                max_row=max_row,
                                chunk_detections=filtered,
                                real_signal_chunk=ctx.signal,
                                sample_rate=ctx.sample_rate,
                                start_seconds=start_s,
                                end_seconds=end_s,
                                feature_fmin_hz=dc.get("feature_freq_min_hz"),
                                feature_fmax_hz=dc.get("feature_freq_max_hz"),
                            )
                        else:
                            features = {}
                        features = _features_with_summary_raw_detection_largest_hz_gap(features, gap_hz)
                        if not summary_candidate_passes_feature_filters(
                            features,
                            dc,
                            verbose=args.verbose,
                            chunk_idx=chunk_idx,
                        ):
                            continue
                        ok_ml, ml_prob, p1, p2 = tp_model_evaluate_summary(
                            features,
                            dc,
                            ctx.detection_config_path,
                            f"full-mode time-chunk {chunk_idx} summary (CLI)",
                            accept_below_threshold=accept_low_tp,
                        )
                        if ok_ml:
                            candidates.append(
                                build_summary_candidate_with_car_and_outside(
                                    chunk_idx=chunk_idx,
                                    start_seconds=float(start_s),
                                    end_seconds=float(end_s),
                                    min_freq=min_f,
                                    max_freq=max_f,
                                    correlation=max_corr,
                                    station=ctx.station or "unknown_station",
                                    network=ctx.network,
                                    channel=ctx.channel,
                                    features=features,
                                    prob_tp=ml_prob,
                                    start_time=ctx.start_time,
                                    prob_tp_stage1=p1,
                                    prob_tp_stage2=p2,
                                    raw_detections=raw_before_slice,
                                    summary_member_detections=filtered,
                                    times=times_axis,
                                    freqs=freqs,
                                    signal=ctx.signal,
                                    sample_rate=ctx.sample_rate,
                                    dc=dc,
                                    sum_t0=float(start_s),
                                    sum_t1=float(end_s),
                                    sum_f0=min_f,
                                    sum_f1=max_f,
                                    chunk_start_time=0.0,
                                )
                            )
                            if stop_after_first and min_consecutive <= 1:
                                break
            del detections, filtered, chunk_responses
            gc.collect()

    timings["run_detector_over_correlation_matrix"] = time.perf_counter() - detector_start
    valid_indices = valid_chunk_indices(candidates, min_consecutive)
    out = [cand for cand in candidates if cand.chunk_idx in valid_indices]
    _log_post_filter_candidate_drops(candidates, out, min_consecutive=min_consecutive)
    if stop_after_first and len(out) > 1:
        print(
            f"[SUMMARY POST-FILTER] stop_after_first_summary_json=true "
            f"keeping 1 of {len(out)} post-filter candidate(s); "
            f"suppressing {len(out) - 1} additional candidate(s)"
        )
    if stop_after_first and out:
        return out[:1]
    return out


# -----------------------------
# Chunked mode
# -----------------------------


def effective_signal_chunk_duration_seconds(ctx: RuntimeContext) -> float:
    """
    Seconds of *real* audio per chunk for ``build_chunk_tasks_from_single_wav`` (tiling the waveform).

    Precedence:
      1) ``template_chunking.chunk_duration_seconds`` from the GANON ``--config`` if > 0
      2) ``detection_config.chunk_duration`` if > 0 (legacy fallback when (1) is unset)
      3) 5.0s default

    ``detection_config.chunk_duration`` is also read in ``run_full_mode`` as the time step (seconds)
    along the **correlation map** when slicing detections; that is independent of this waveform tile
    length. When both are set, waveform chunking follows ``template_chunking`` so the two can differ.
    """
    tmpl = float(ctx.template_chunking_cfg.get("chunk_duration_seconds", 0.0) or 0.0)
    if tmpl > 0.0:
        return tmpl
    det = float(ctx.detection_config.get("chunk_duration", 0.0) or 0.0)
    if det > 0.0:
        return det
    return 5.0


def build_chunk_tasks_from_single_wav(ctx: RuntimeContext, args: argparse.Namespace) -> list[dict[str, Any]]:
    chunk_duration = effective_signal_chunk_duration_seconds(ctx)
    overlap_fraction = 0.0
    if getattr(args, "ndc_fetch_duration_seconds", None) is not None and getattr(ctx, "source_kind", "") == "ndc":
        det_cd = float(ctx.detection_config.get("chunk_duration", 0.0) or 0.0)
        if det_cd > 0.0:
            chunk_duration = det_cd
        overlap_fraction = 0.5
    det_cd = float(ctx.detection_config.get("chunk_duration", 0.0) or 0.0)
    tmpl_cd = float(ctx.template_chunking_cfg.get("chunk_duration_seconds", 0.0) or 0.0)
    if tmpl_cd > 0.0 and abs(chunk_duration - tmpl_cd) < 1e-9:
        src = "template_chunking.chunk_duration_seconds (--config)"
    elif det_cd > 0.0 and abs(chunk_duration - det_cd) < 1e-9:
        src = "detection_config.chunk_duration (fallback; correlation-map step in full mode)"
    else:
        src = "default(5.0s)"
    pad_enabled = bool(ctx.template_chunking_cfg.get("pad_wav_with_zeros", False))
    pad_seconds = float(ctx.template_chunking_cfg.get("pad_seconds_each_side", 27.5)) if pad_enabled else 0.0
    chunk_samples = int(round(chunk_duration * ctx.sample_rate))
    hop_samples = chunk_samples
    if overlap_fraction > 0.0:
        hop_samples = max(1, int(round(chunk_samples * (1.0 - overlap_fraction))))
    pad_samples = int(round(pad_seconds * ctx.sample_rate))
    tasks: list[dict[str, Any]] = []
    start_positions = list(range(0, len(ctx.signal), hop_samples)) if hop_samples > 0 else [0]
    if start_positions:
        last_start = max(0, len(ctx.signal) - chunk_samples)
        if start_positions[-1] != last_start:
            start_positions.append(last_start)
    else:
        start_positions = [0]
    start_positions = sorted(set(int(s) for s in start_positions if s < len(ctx.signal)))
    for chunk_idx, start_sample in enumerate(start_positions):
        end_sample = min(start_sample + chunk_samples, len(ctx.signal))
        real_signal_chunk = ctx.signal[start_sample:end_sample]
        if real_signal_chunk is None or len(real_signal_chunk) < 8:
            continue
        if pad_enabled and pad_samples > 0:
            signal_chunk = np.pad(real_signal_chunk, (pad_samples, pad_samples), mode="constant")
            pad_seconds_local = pad_seconds
        else:
            signal_chunk = real_signal_chunk
            pad_seconds_local = 0.0
        _log_chunk_identity(
            chunk_idx=chunk_idx,
            start_sample=int(start_sample),
            end_sample=int(end_sample),
            pad_samples=int(pad_samples if pad_enabled and pad_samples > 0 else 0),
            sample_rate=float(ctx.sample_rate),
            real_signal_chunk=real_signal_chunk,
            signal_chunk=signal_chunk,
        )
        tasks.append({
            "chunk_idx": chunk_idx,
            "signal_chunk": signal_chunk,
            "real_signal_chunk": real_signal_chunk,
            "sample_rate": ctx.sample_rate,
            "decimation_factor": ctx.decimation_factor,
            "window_seconds": ctx.window_seconds,
            "overlap_percent": ctx.overlap_percent,
            "horizontal_whiten": ctx.horizontal_whiten,
            "vertical_whiten": ctx.vertical_whiten,
            "vertical_whiten_mode": str(ctx.spectrogram_config.get("vertical_whiten_mode", "global") or "global"),
            "vertical_whiten_band_hz": float(ctx.spectrogram_config.get("vertical_whiten_band_hz", 0.0) or 0.0),
            "smooth_sigma_freq": float(ctx.spectrogram_config.get("spectrogram_smooth_sigma_freq", 0.0) or 0.0),
            "smooth_sigma_time": float(ctx.spectrogram_config.get("spectrogram_smooth_sigma_time", 0.0) or 0.0),
            "gap_fill_percentile": float(ctx.spectrogram_config.get("spectrogram_gap_fill_percentile", 97.5) or 97.5),
            "gap_fill_max_gap_seconds": float(ctx.spectrogram_config.get("spectrogram_gap_fill_max_gap_seconds", 0.0) or 0.0),
            "pad_seconds": pad_seconds_local,
            "template_bank": ctx.template_bank,
            "chunk_start_time": float(start_sample / ctx.sample_rate),
            "module_root": args.module_root,
            "roi_seconds": ctx.roi_seconds,
            "gap_whitening_min_seconds": float(ctx.detection_config.get("gap_whitening_min_seconds", 2.0)),
            "apply_internal_zero_gap_mask": False,
            "start_sample": int(start_sample),
            "end_sample": int(end_sample),
            "pad_samples": int(pad_samples if pad_enabled and pad_samples > 0 else 0),
        })
    return tasks


def build_labeled_json_spectrogram_export_tasks(
    ctx: RuntimeContext, args: argparse.Namespace
) -> list[dict[str, Any]]:
    """
    One spectrogram export task per labeled JSON: the entire QST-fetched waveform as ``chunk_idx=0``.

    ``build_chunk_tasks_from_single_wav`` would tile the clip using ``template_chunking.chunk_duration_seconds``
    (then ``detection_config.chunk_duration`` as fallback), which can still yield multiple tiles per QST
    window. Labeled-json export is expected to be **one** NPZ+JSON per input summary file.
    """
    real_signal_chunk = np.asarray(ctx.signal)
    if real_signal_chunk.size < 8:
        return []
    pad_enabled = bool(ctx.template_chunking_cfg.get("pad_wav_with_zeros", False))
    pad_seconds = (
        float(ctx.template_chunking_cfg.get("pad_seconds_each_side", 27.5)) if pad_enabled else 0.0
    )
    if pad_enabled and pad_seconds > 0.0:
        pad_samples = int(round(pad_seconds * ctx.sample_rate))
        signal_chunk = np.pad(real_signal_chunk, (pad_samples, pad_samples), mode="constant")
        pad_seconds_local = pad_seconds
    else:
        signal_chunk = real_signal_chunk
        pad_seconds_local = 0.0
    return [
        {
            "chunk_idx": 0,
            "signal_chunk": signal_chunk,
            "real_signal_chunk": real_signal_chunk,
            "sample_rate": ctx.sample_rate,
            "decimation_factor": ctx.decimation_factor,
            "window_seconds": ctx.window_seconds,
            "overlap_percent": ctx.overlap_percent,
            "horizontal_whiten": ctx.horizontal_whiten,
            "vertical_whiten": ctx.vertical_whiten,
            "smooth_sigma_freq": float(ctx.spectrogram_config.get("spectrogram_smooth_sigma_freq", 0.0) or 0.0),
            "smooth_sigma_time": float(ctx.spectrogram_config.get("spectrogram_smooth_sigma_time", 0.0) or 0.0),
            "gap_fill_percentile": float(ctx.spectrogram_config.get("spectrogram_gap_fill_percentile", 97.5) or 97.5),
            "gap_fill_max_gap_seconds": float(ctx.spectrogram_config.get("spectrogram_gap_fill_max_gap_seconds", 0.0) or 0.0),
            "pad_seconds": pad_seconds_local,
            "template_bank": ctx.template_bank,
            "chunk_start_time": 0.0,
            "module_root": args.module_root,
            "roi_seconds": ctx.roi_seconds,
            "gap_whitening_min_seconds": float(
                ctx.detection_config.get("gap_whitening_min_seconds", 2.0)
            ),
        }
    ]


def build_chunk_tasks_from_wav_dir(ctx: RuntimeContext, args: argparse.Namespace) -> list[dict[str, Any]]:
    """Build metadata-only tasks; audio is loaded per chunk in the worker (see ``defer_wav_directory_load``)."""
    from data_loader import load_wav_file

    wav_dir = ctx.source_wav_dir or args.wav_dir
    if not wav_dir:
        raise RuntimeError("No WAV directory was provided for chunk source mode")
    wav_files = sorted_wav_files_from_dir(wav_dir)
    pad_enabled = bool(ctx.template_chunking_cfg.get("pad_wav_with_zeros", False))
    pad_seconds_cfg = float(ctx.template_chunking_cfg.get("pad_seconds_each_side", 27.5)) if pad_enabled else 0.0
    pad_seconds_local = float(pad_seconds_cfg) if pad_enabled and pad_seconds_cfg > 0.0 else 0.0
    use_pad = bool(pad_enabled and pad_seconds_local > 0.0)

    tasks: list[dict[str, Any]] = []
    first_start_time: datetime | None = None
    fs_ref = float(ctx.sample_rate)

    for chunk_idx, wav_path in enumerate(wav_files):
        p = Path(wav_path)
        n_i, fs_i = _wav_frame_count_and_fs(p, load_wav_file)
        if abs(fs_i - fs_ref) > 1e-6:
            raise RuntimeError(f"Sample rate mismatch in directory WAVs: {fs_i} != {fs_ref}")
        if n_i < 8:
            continue
        meta = parse_standard_wav_filename(str(p)) or {}
        if meta.get("start_time") is not None:
            start_time = meta["start_time"]
        else:
            data_u, _fs_u, st_u, _dur_u = load_wav_file(str(p))
            if data_u is None or st_u is None:
                raise RuntimeError(f"Could not determine start time for {p}")
            start_time = st_u
        if first_start_time is None:
            first_start_time = start_time
        chunk_start_time = (start_time - first_start_time).total_seconds()
        tasks.append({
            "chunk_idx": chunk_idx,
            "wav_path": str(p.resolve()),
            "chunk_start_time": float(chunk_start_time),
            "defer_wav_directory_load": True,
            "sample_rate_ref": fs_ref,
            "pad_seconds": pad_seconds_local,
            "pad_enabled": use_pad,
            "decimation_factor": ctx.decimation_factor,
            "window_seconds": ctx.window_seconds,
            "overlap_percent": ctx.overlap_percent,
            "horizontal_whiten": ctx.horizontal_whiten,
            "vertical_whiten": ctx.vertical_whiten,
            "smooth_sigma_freq": float(ctx.spectrogram_config.get("spectrogram_smooth_sigma_freq", 0.0) or 0.0),
            "smooth_sigma_time": float(ctx.spectrogram_config.get("spectrogram_smooth_sigma_time", 0.0) or 0.0),
            "gap_fill_percentile": float(ctx.spectrogram_config.get("spectrogram_gap_fill_percentile", 97.5) or 97.5),
            "gap_fill_max_gap_seconds": float(ctx.spectrogram_config.get("spectrogram_gap_fill_max_gap_seconds", 0.0) or 0.0),
            "template_bank": ctx.template_bank,
            "module_root": args.module_root,
            "roi_seconds": ctx.roi_seconds,
            "gap_whitening_min_seconds": float(ctx.detection_config.get("gap_whitening_min_seconds", 2.0)),
        })
    return tasks


def stitch_chunk_spectrograms(results: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    if not results:
        return None
    results = sorted(results, key=lambda x: x["chunk_idx"])
    freq_ref = None
    stitched_spec_parts: list[np.ndarray] = []
    stitched_times_parts: list[np.ndarray] = []
    for result in results:
        freqs_chunk = np.asarray(result["freqs"])
        if freq_ref is None:
            freq_ref = freqs_chunk
        elif len(freq_ref) != len(freqs_chunk) or not np.allclose(freq_ref, freqs_chunk):
            raise RuntimeError("Chunk spectrogram frequency axes do not match")
        stitched_spec_parts.append(np.asarray(result["display_sxx_db"]))
        tl = np.asarray(result["times_local"], dtype=float)
        stitched_times_parts.append(tl + float(result["chunk_start_time"]))
    stitched_display_sxx_db = np.hstack(stitched_spec_parts)
    stitched_times = (
        np.concatenate(stitched_times_parts) if stitched_times_parts else np.array([], dtype=float)
    )
    n_cols = stitched_display_sxx_db.shape[1]
    if stitched_times.size != n_cols:
        print(
            f"[STITCH] stitched_times length {stitched_times.size} != matrix cols {n_cols}; "
            "clamping or padding to matrix width."
        )
        if stitched_times.size > n_cols:
            stitched_times = stitched_times[:n_cols]
        elif stitched_times.size < n_cols:
            if stitched_times.size >= 2:
                dt_fill = float(np.median(np.diff(stitched_times)))
            elif stitched_times.size == 1:
                dt_fill = 0.05
            else:
                dt_fill = 0.01
            dt_fill = max(dt_fill, 1e-9)
            base = float(stitched_times[-1]) if stitched_times.size else 0.0
            n_need = n_cols - stitched_times.size
            extra = base + dt_fill * np.arange(1, n_need + 1, dtype=float)
            stitched_times = np.concatenate([stitched_times, extra]) if stitched_times.size else extra
    return stitched_display_sxx_db, freq_ref, stitched_times


def _chunk_detection_pool_workers(requested_cap: int, n_tasks: int) -> int:
    """Match template pool parallelism by default (up to choose_workers cap, e.g. 8). Set GANON_CHUNK_DETECTION_WORKERS to lower RAM use."""
    raw = os.environ.get("GANON_CHUNK_DETECTION_WORKERS", "").strip()
    if raw:
        try:
            w = max(1, int(raw))
        except ValueError:
            w = requested_cap
    else:
        w = requested_cap
    return min(max(1, w), max(1, requested_cap), max(1, n_tasks))


def _run_chunked_mode_wav_directory_sequential(
    ctx: RuntimeContext,
    args: argparse.Namespace,
    timings: dict[str, float],
    tasks: list[dict[str, Any]],
    harmonic_spec: Any,
    threshold_mode: str,
    high_threshold: float,
    low_threshold: float,
    min_consecutive: int,
    run_features: bool,
    stop_after_first: bool,
) -> list[SummaryCandidate]:
    """
    WAV-directory mode: template match + detection one file at a time.

    The multiprocessing template pool would otherwise force either (a) holding every tile's
    padded waveform in ``tasks`` before submit, or (b) retaining every chunk's spectrogram in
    ``results`` while workers finish — both blow RAM on ~10k+ tiles.
    """
    wd = ctx.source_wav_dir or args.wav_dir
    print(
        f"[WAV-DIR] Sequential per-file pipeline: {len(tasks)} chunk(s) from {Path(str(wd)).resolve()} "
        f"(one tile in memory at a time; no batch of all spectrograms).",
        flush=True,
    )
    if args.save_stitched_spectrogram_npz:
        print(
            "[WAV-DIR] Skipping --save-stitched-spectrogram-npz (requires all chunk spectrograms in RAM).",
            flush=True,
        )

    candidates: list[SummaryCandidate] = []
    n_nonempty_template = 0
    t_tmpl_acc = 0.0
    t_det_acc = 0.0
    n_tasks = len(tasks)
    log_detail = 5

    for i, task in enumerate(tasks):
        wp = task.get("wav_path")
        if n_tasks >= 5000 and i > 0 and i % 2000 == 0:
            print(f"[WAV-DIR] progress: {i}/{n_tasks} chunks", flush=True)

        t_a = time.perf_counter()
        result = _template_chunk_worker(task)
        t_tmpl_acc += time.perf_counter() - t_a

        if result is None:
            if wp and i < log_detail:
                print(
                    f"[WAV-DIR] templates skipped (no usable ROI): {Path(wp).name}  "
                    f"chunk_idx={task['chunk_idx']}",
                    flush=True,
                )
            continue
        n_nonempty_template += 1
        if wp and i < log_detail:
            print(
                f"[WAV-DIR] templates OK: {Path(wp).name}  chunk_idx={result['chunk_idx']}",
                flush=True,
            )

        _log_template_response_summary(result.get("template_responses"), int(result.get("chunk_idx", -1)))
        if not result.get("template_responses"):
            _dvprint(f"[SUMMARY REJECT] {_chunk_label(int(result.get('chunk_idx', -1)))} no template responses available")
            del result
            continue

        tdet: dict[str, Any] = {
            "chunk_idx": result["chunk_idx"],
            "chunk_start_time": result["chunk_start_time"],
            "template_responses": result["template_responses"],
            "times_local": result["times_local"],
            "freqs": result["freqs"],
            "real_signal_chunk": result["real_signal_chunk"],
            "display_sxx_db": result["display_sxx_db"],
            "threshold_mode": threshold_mode,
            "high_value": high_threshold,
            "low_value": low_threshold,
            "max_detections_per_template": int(args.max_detections_per_template),
            "module_root": args.module_root,
        }
        if result.get("raw_sxx_db") is not None:
            tdet["raw_sxx_db"] = result["raw_sxx_db"]
        if result.get("wav_path"):
            tdet["wav_path"] = result["wav_path"]

        t_b = time.perf_counter()
        det_result = _detect_chunk_worker(tdet)
        t_det_acc += time.perf_counter() - t_b

        if wp and i < log_detail:
            print(
                f"[WAV-DIR] detection pass: {Path(wp).name}  chunk_idx={det_result['chunk_idx']}",
                flush=True,
            )

        chunk_cands = _try_summary_candidate_from_chunk_result(
            det_result, ctx, harmonic_spec, run_features, args
        )
        if chunk_cands:
            candidates.extend(chunk_cands)
        del result, tdet, det_result
        gc.collect()

        if stop_after_first and min_consecutive <= 1 and chunk_cands:
            break

    if n_nonempty_template == 0:
        raise RuntimeError("All chunk template jobs failed")

    timings["run_templates"] = t_tmpl_acc
    timings["create_initial_spectrogram"] = 0.0
    timings["create_correlation_matrix"] = 0.0
    timings["run_detector_over_correlation_matrix"] = t_det_acc

    valid_indices = valid_chunk_indices(candidates, min_consecutive)
    out = [cand for cand in candidates if cand.chunk_idx in valid_indices]
    if stop_after_first and out:
        return out[:1]
    return out


def run_chunked_mode(ctx: RuntimeContext, args: argparse.Namespace, timings: dict[str, float]) -> list[SummaryCandidate]:
    harmonic_text = str(ctx.detection_config.get("harmonics_allowed", ""))
    harmonic_spec = parse_harmonic_spec(harmonic_text) if harmonic_text.strip() else None
    threshold_mode = str(ctx.detection_config.get("threshold_mode", "percentile"))
    high_threshold = float(ctx.detection_config.get("high_threshold", 99.5))
    low_threshold = float(ctx.detection_config.get("low_threshold", 98.0))
    min_consecutive = int(ctx.detection_config.get("min_consecutive_chunks", 1))
    run_features = bool(ctx.detection_config.get("run_features", True))
    stop_after_first = bool(ctx.detection_config.get("stop_after_first_summary_json", False))

    chunk_source = str(ctx.template_chunking_cfg.get("chunk_source", "loaded_wav")).lower().strip()

    t0 = time.perf_counter()
    if chunk_source == "wav_directory":
        tasks = build_chunk_tasks_from_wav_dir(ctx, args)
    else:
        tasks = build_chunk_tasks_from_single_wav(ctx, args)
    if not tasks:
        raise RuntimeError("No valid chunks were prepared")

    max_workers = choose_workers(args.max_workers)
    max_workers = _effective_chunk_pool_workers_for_qst_outer_parallelism(max_workers)
    if chunk_source == "wav_directory":
        return _run_chunked_mode_wav_directory_sequential(
            ctx,
            args,
            timings,
            tasks,
            harmonic_spec,
            threshold_mode,
            high_threshold,
            low_threshold,
            min_consecutive,
            run_features,
            stop_after_first,
        )

    if args.verbose:
        print(f"[CHUNK TEMPLATES] source={chunk_source} tasks={len(tasks)} max_workers={max_workers}")
    _dvprint(f"[CHUNK TEMPLATES] source={chunk_source} tasks={len(tasks)} max_workers={max_workers}")
    results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(_template_chunk_worker, task): task for task in tasks}
        for future in as_completed(future_map):
            task = future_map[future]
            result = future.result()
            wp = task.get("wav_path")
            if result is not None:
                results.append(result)
                if chunk_source == "wav_directory" and wp:
                    print(
                        f"[WAV-DIR] templates OK: {Path(wp).name}  chunk_idx={result['chunk_idx']}",
                        flush=True,
                    )
                elif args.verbose:
                    print(f"[CHUNK TEMPLATES] finished chunk={result['chunk_idx']}")
            elif chunk_source == "wav_directory" and wp:
                print(
                    f"[WAV-DIR] templates skipped (no usable ROI): {Path(wp).name}  "
                    f"chunk_idx={task['chunk_idx']}",
                    flush=True,
                )
            elif args.verbose:
                print(f"[CHUNK TEMPLATES] empty result for chunk={task['chunk_idx']}")

    if not results:
        raise RuntimeError("All chunk template jobs failed")

    results.sort(key=lambda x: x["chunk_idx"])
    timings["run_templates"] = time.perf_counter() - t0
    timings["create_initial_spectrogram"] = 0.0
    timings["create_correlation_matrix"] = 0.0

    if args.save_stitched_spectrogram_npz:
        stitched = stitch_chunk_spectrograms(results)
        if stitched is not None:
            stitched_display_sxx_db, stitched_freqs, stitched_times = stitched
            save_spectrogram_npz(args.save_stitched_spectrogram_npz, stitched_display_sxx_db, stitched_freqs, stitched_times, ctx.start_time)

    detector_start = time.perf_counter()
    det_tasks = []
    for result in results:
        _log_template_response_summary(result.get("template_responses"), int(result.get("chunk_idx", -1)))
        if not result["template_responses"]:
            _dvprint(f"[SUMMARY REJECT] {_chunk_label(int(result.get('chunk_idx', -1)))} no template responses available")
            continue
        tdet: dict[str, Any] = {
            "chunk_idx": result["chunk_idx"],
            "chunk_start_time": result["chunk_start_time"],
            "template_responses": result["template_responses"],
            "times_local": result["times_local"],
            "freqs": result["freqs"],
            "real_signal_chunk": result["real_signal_chunk"],
            "display_sxx_db": result["display_sxx_db"],
            "threshold_mode": threshold_mode,
            "high_value": high_threshold,
            "low_value": low_threshold,
            "max_detections_per_template": int(args.max_detections_per_template),
            "module_root": args.module_root,
        }
        if result.get("raw_sxx_db") is not None:
            tdet["raw_sxx_db"] = result["raw_sxx_db"]
        if result.get("wav_path"):
            tdet["wav_path"] = result["wav_path"]
        det_tasks.append(tdet)

    det_results: list[dict[str, Any]] = []
    candidates: list[SummaryCandidate] = []

    if det_tasks:
        if stop_after_first and min_consecutive <= 1:
            for task in sorted(det_tasks, key=lambda t: int(t["chunk_idx"])):
                wp = task.get("wav_path")
                if chunk_source == "wav_directory" and wp:
                    print(
                        f"[WAV-DIR] detecting: {Path(wp).name}  chunk_idx={task['chunk_idx']}",
                        flush=True,
                    )
                result = _detect_chunk_worker(task)
                det_results.append(result)
                chunk_cands = _try_summary_candidate_from_chunk_result(
                    result, ctx, harmonic_spec, run_features, args
                )
                if chunk_cands:
                    candidates.extend(chunk_cands)
                    break
                if chunk_source == "wav_directory" and wp:
                    print(
                        f"[WAV-DIR] detection done (no summary): {Path(wp).name}  chunk_idx={result['chunk_idx']}",
                        flush=True,
                    )
                elif args.verbose:
                    print(f"[CHUNK DETECTION] finished chunk={result['chunk_idx']} (no summary)")
        else:
            det_workers = _chunk_detection_pool_workers(max_workers, len(det_tasks))
            if det_workers < max_workers:
                _dvprint(
                    f"[CHUNK DETECTION] GANON_CHUNK_DETECTION_WORKERS cap: using {det_workers} worker(s) "
                    f"(max_workers={max_workers})"
                )
            with ProcessPoolExecutor(max_workers=det_workers) as executor:
                future_map = {executor.submit(_detect_chunk_worker, task): task for task in det_tasks}
                for future in as_completed(future_map):
                    dtask = future_map[future]
                    result = future.result()
                    det_results.append(result)
                    wp = dtask.get("wav_path")
                    if chunk_source == "wav_directory" and wp:
                        print(
                            f"[WAV-DIR] detection done: {Path(wp).name}  chunk_idx={result['chunk_idx']}",
                            flush=True,
                        )
                    elif args.verbose:
                        print(f"[CHUNK DETECTION] finished chunk={result['chunk_idx']}")
            det_results.sort(key=lambda x: x["chunk_idx"])

            for result in det_results:
                chunk_cands = _try_summary_candidate_from_chunk_result(
                    result, ctx, harmonic_spec, run_features, args
                )
                if chunk_cands:
                    candidates.extend(chunk_cands)
                gc.collect()

    del results, det_results
    gc.collect()
    timings["run_detector_over_correlation_matrix"] = time.perf_counter() - detector_start
    valid_indices = valid_chunk_indices(candidates, min_consecutive)
    out = [cand for cand in candidates if cand.chunk_idx in valid_indices]
    if stop_after_first and out:
        return out[:1]
    return out


def _safe_labeled_export_stem(stem: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in str(stem))[:200]


def run_labeled_json_chunk_spectrogram_export(
    ctx: RuntimeContext,
    args: argparse.Namespace,
    *,
    out_dir: Path,
    stem: str,
    extra_fields: dict[str, Any],
    timings: dict[str, float],
) -> int:
    """
    For labeled-json QST windows: one whitened spectrogram for the **entire** fetched clip (``chunk_idx=0``),
    write ``{stem}_spectrogram_chunk_000000.npz`` + matching JSON (one pair per input label JSON).
    """
    export_t0 = time.perf_counter()
    tasks_full = build_labeled_json_spectrogram_export_tasks(ctx, args)
    include_raw = bool(getattr(args, "labeled_json_export_include_raw_sxx", False))
    tasks: list[dict[str, Any]] = []
    for t in tasks_full:
        d = {k: v for k, v in t.items() if k != "template_bank"}
        d["export_include_raw_sxx"] = include_raw
        tasks.append(d)
    if not tasks:
        raise RuntimeError("No valid time chunks for spectrogram export")

    max_workers = choose_workers(args.max_workers)
    max_workers = _effective_chunk_pool_workers_for_qst_outer_parallelism(max_workers)
    print(
        f"[LABELED EXPORT] spectrogram-only: n_chunks={len(tasks)} (full QST clip per label JSON) "
        f"max_workers={max_workers} (no detection; NPZ + JSON per chunk)"
    )
    results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(spectrogram_export_chunk_worker, t): t for t in tasks}
        for future in as_completed(future_map):
            r = future.result()
            if r is not None:
                results.append(r)
    if not results:
        raise RuntimeError("All chunk spectrogram export jobs failed (empty ROI or too-short chunks?)")

    results.sort(key=lambda x: int(x["chunk_idx"]))
    timings["labeled_spectrogram_export_chunks"] = time.perf_counter() - export_t0

    safe_stem = _safe_labeled_export_stem(stem)
    out_dir.mkdir(parents=True, exist_ok=True)
    recording_start = ctx.start_time
    n_written = 0
    for r in results:
        cidx = int(r["chunk_idx"])
        npz_name = f"{safe_stem}_spectrogram_chunk_{cidx:06d}.npz"
        json_name = f"{safe_stem}_spectrogram_chunk_{cidx:06d}.json"
        npz_path = out_dir / npz_name

        npz_kw: dict[str, Any] = {
            "display_sxx_db": np.asarray(r["display_sxx_db"]),
            "freqs": np.asarray(r["freqs"]),
            "times_sec_from_clip_start": np.asarray(r["times_sec_from_clip_start"]),
            "sample_rate": float(r["sample_rate"]),
        }
        if "raw_sxx_db" in r:
            npz_kw["raw_sxx_db"] = np.asarray(r["raw_sxx_db"])
        np.savez_compressed(npz_path, **npz_kw)

        chunk_start_sec = float(r["chunk_start_sec"])
        real_dur = float(r["real_duration_sec"])
        t0_abs = recording_start + timedelta(seconds=chunk_start_sec)
        t1_abs = t0_abs + timedelta(seconds=real_dur)

        arrays = ["display_sxx_db", "freqs", "times_sec_from_clip_start", "sample_rate"]
        if "raw_sxx_db" in npz_kw:
            arrays.append("raw_sxx_db")
        payload: dict[str, Any] = {
            "Schema": "ganon_labeled_chunk_spectrogram_v1",
            "StartTime": t0_abs.isoformat(),
            "EndTime": t1_abs.isoformat(),
            "RecordingStartUtc": recording_start.isoformat(),
            "Station": ctx.station or "",
            "Network": ctx.network or "",
            "Channel": ctx.channel or "",
            "ChunkIndex": cidx,
            "ChunkStartSec": chunk_start_sec,
            "RealChunkDurationSec": real_dur,
            "SpectrogramNpz": npz_name,
            "SpectrogramNpzArrays": arrays,
            "SpectrogramNotes": (
                "times_sec_from_clip_start: spectrogram column centers in seconds from RecordingStartUtc; "
                "display_sxx_db: whitened dB spectrogram aligned to those times."
            ),
            "SampleRate": float(r["sample_rate"]),
            "NumFreqBins": int(np.asarray(r["freqs"]).size),
            "NumTimeColumns": int(np.asarray(r["display_sxx_db"]).shape[1]),
        }
        for k, v in extra_fields.items():
            if k not in payload:
                payload[k] = v

        with open(out_dir / json_name, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        n_written += 1

    return n_written


def run_detection_pipeline(ctx: RuntimeContext, args: argparse.Namespace, timings: dict[str, float]) -> list[SummaryCandidate]:
    """Run full or chunked detection after ``ctx`` is built (single WAV, QST, or preloaded QST window)."""
    chunk_cfg = ctx.template_chunking_cfg or {}
    chunk_mode = bool(chunk_cfg.get("enabled", False)) or bool(args.wav_dir)
    chunk_source_cfg = str(chunk_cfg.get("chunk_source", "loaded_wav")).lower().strip()
    if args.wav_dir:
        effective_chunk_source = "wav_directory"
    elif args.qst or getattr(args, "labeled_json_dir", None):
        effective_chunk_source = f"qst (chunk_source={chunk_source_cfg})"
    else:
        effective_chunk_source = chunk_source_cfg

    if chunk_mode:
        eff_single = effective_signal_chunk_duration_seconds(ctx)
        det_cd = float(ctx.detection_config.get("chunk_duration", 0.0) or 0.0)
        tmpl_cd = float(chunk_cfg.get("chunk_duration_seconds", 0.0) or 0.0)
        if args.wav_dir:
            pass
    else:
        pass

    # stop_after_first_summary_json: informational print removed (was [STOP] ...).
    if args.wav_dir and (args.save_combined_wav or args.save_combined_spectrogram_npz):
        print(
            "[WAV-DIR] Skipping --save-combined-wav / --save-combined-spectrogram-npz: stitching the whole "
            "directory into one waveform is disabled in lightweight directory mode (avoids OOM). "
            "Use a single --wav for those exports, or omit these flags.",
            flush=True,
        )

    _log_detector_config(ctx, args, chunk_mode=chunk_mode, effective_chunk_source=effective_chunk_source)
    if args.verbose:
        print(f"station={ctx.station!r} network={ctx.network!r} channel={ctx.channel!r}")
        print(f"source_kind={ctx.source_kind!r} chunk_mode={chunk_mode}")
        if args.qst or getattr(args, "labeled_json_dir", None):
            pass
        print(f"template_chunking_cfg={ctx.template_chunking_cfg}")
        print(f"run_features={bool(ctx.detection_config.get('run_features', True))}")
        if ctx.roi_seconds is not None:
            print(f"roi_seconds={ctx.roi_seconds}")

    if chunk_mode:
        return run_chunked_mode(ctx, args, timings)
    return run_full_mode(ctx, args, timings)


