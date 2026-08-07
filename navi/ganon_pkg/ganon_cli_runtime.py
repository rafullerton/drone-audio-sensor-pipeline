from __future__ import annotations

import argparse
import copy
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np


def _resolve_runtime_source(
    args: argparse.Namespace,
    main_cfg: dict[str, Any],
    load_wav_file: Any,
    *,
    preloaded: tuple[np.ndarray, float, datetime, float, str, str, str] | None = None,
    probe_wav_directory_for_context: Any,
    fetch_qst_audio_to_signal: Any,
    fetch_iei_audio_to_signal: Any,
    load_ndc_signal: Any,
    parse_standard_wav_filename: Any,
) -> tuple[np.ndarray, float, datetime | None, float, str, str, str, str, str | None, str | None]:
    if preloaded is not None:
        signal, fs, start_time, duration, station, network, channel = preloaded
        return np.asarray(signal), fs, start_time, duration, station, network, channel, "qst", None, None

    if args.wav_dir:
        signal, fs, start_time, duration, station, network, channel = probe_wav_directory_for_context(
            load_wav_file, args.wav_dir
        )
        return (
            signal,
            fs,
            start_time,
            duration,
            station,
            network,
            channel,
            "wav_directory",
            None,
            str(Path(args.wav_dir).expanduser().resolve()),
        )

    if args.qst:
        signal, fs, start_time, duration, station, network, channel = fetch_qst_audio_to_signal(args)
        return signal, fs, start_time, duration, station, network, channel, "qst", None, None

    if args.iei:
        signal, fs, start_time, duration, station, network, channel = fetch_iei_audio_to_signal(args, main_cfg)
        return signal, fs, start_time, duration, station, network, channel, "iei", None, None

    if args.ndc:
        signal, fs, start_time, duration, station, network, channel = load_ndc_signal(args, main_cfg)
        return signal, fs, start_time, duration, station, network, channel, "ndc", None, None

    data, fs, start_time, duration = load_wav_file(args.wav)
    if data is None:
        raise RuntimeError(f"Failed to load WAV file: {args.wav}")
    meta = parse_standard_wav_filename(args.wav) or {}
    station = str(meta.get("station", ""))
    network = str(meta.get("network", ""))
    channel = str(meta.get("channel", ""))
    if meta.get("start_time") is not None:
        start_time = meta["start_time"]
    return (
        np.asarray(data),
        fs,
        start_time,
        duration,
        station,
        network,
        channel,
        "single_wav",
        str(Path(args.wav).expanduser().resolve()),
        None,
    )


def _apply_runtime_template_chunk_source(
    template_chunking_cfg: dict[str, Any],
    args: argparse.Namespace,
    *,
    preloaded: tuple[np.ndarray, float, datetime, float, str, str, str] | None = None,
) -> None:
    if preloaded is not None or args.qst or args.iei or args.ndc:
        template_chunking_cfg.setdefault("chunk_source", "loaded_wav")
    elif args.wav_dir:
        template_chunking_cfg["chunk_source"] = "wav_directory"
        template_chunking_cfg["enabled"] = bool(template_chunking_cfg.get("enabled", True))


def load_runtime_context(
    args: argparse.Namespace,
    *,
    preloaded: tuple[np.ndarray, float, datetime, float, str, str, str] | None = None,
    reuse_configs_templates: tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None = None,
    EPOCH: Any,
    RuntimeContext: Any,
    load_main_config: Any,
    load_json: Any,
    compute_time_roi_seconds: Any,
    probe_wav_directory_for_context: Any,
    fetch_qst_audio_to_signal: Any,
    fetch_iei_audio_to_signal: Any,
    load_ndc_signal: Any,
    parse_standard_wav_filename: Any,
) -> tuple[Any, dict[str, float]]:
    timings: dict[str, float] = {}
    t0 = time.perf_counter()
    module_root = str(Path(args.module_root).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from data_loader import load_wav_file
    from template_bank_io import load_template_bank
    timings["initialize"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    if reuse_configs_templates is not None:
        main_cfg = copy.deepcopy(reuse_configs_templates[0])
        det_cfg = reuse_configs_templates[1]
        timings["read_configs"] = 0.0
    else:
        main_cfg = load_main_config(args.config)
        det_cfg = load_json(args.detection_config)
        timings["read_configs"] = time.perf_counter() - t0

    spec_cfg = main_cfg.get("spectrogram", {})
    template_chunking_cfg = dict(main_cfg.get("template_chunking", {}))

    t0 = time.perf_counter()
    signal, fs, start_time, duration, station, network, channel, source_kind, source_wav, source_wav_dir = _resolve_runtime_source(
        args,
        main_cfg,
        load_wav_file,
        preloaded=preloaded,
        probe_wav_directory_for_context=probe_wav_directory_for_context,
        fetch_qst_audio_to_signal=fetch_qst_audio_to_signal,
        fetch_iei_audio_to_signal=fetch_iei_audio_to_signal,
        load_ndc_signal=load_ndc_signal,
        parse_standard_wav_filename=parse_standard_wav_filename,
    )
    timings["read_wav"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    if reuse_configs_templates is not None:
        template_bank = reuse_configs_templates[2]
        if not template_bank:
            raise RuntimeError("Template bank is empty")
        timings["read_templates"] = 0.0
    else:
        template_bank = load_template_bank(args.template_bank)
        if not template_bank:
            raise RuntimeError("Template bank is empty")
        timings["read_templates"] = time.perf_counter() - t0

    _apply_runtime_template_chunk_source(
        template_chunking_cfg,
        args,
        preloaded=preloaded,
    )

    if (
        bool(getattr(args, "qst_chunk_pipeline", False))
        and preloaded is not None
        and bool(getattr(args, "qst_pipeline_disable_template_chunking", False))
    ):
        template_chunking_cfg["enabled"] = False

    roi_seconds = compute_time_roi_seconds(
        roi_start_utc=args.roi_start_utc,
        roi_end_utc=args.roi_end_utc,
        data_start_time=start_time if start_time is not None else EPOCH,
        data_duration_seconds=float(duration),
    )

    ctx = RuntimeContext(
        signal=np.asarray(signal),
        sample_rate=float(fs),
        start_time=start_time if start_time is not None else EPOCH,
        duration_seconds=float(duration),
        station=station,
        network=network,
        channel=channel,
        decimation_factor=int(spec_cfg.get("default_decimation", 1)),
        window_seconds=float(spec_cfg.get("default_window_seconds", 0.25)),
        overlap_percent=float(spec_cfg.get("default_overlap_percent", 90)),
        vertical_whiten=bool(spec_cfg.get("vertical_whiten", False)),
        horizontal_whiten=bool(spec_cfg.get("horizontal_whiten", False)),
        spectrogram_config=dict(spec_cfg),
        template_chunking_cfg=template_chunking_cfg,
        detection_config=det_cfg,
        template_bank=template_bank,
        roi_seconds=roi_seconds,
        source_kind=source_kind,
        source_wav=source_wav,
        source_wav_dir=source_wav_dir,
        detection_config_path=Path(args.detection_config).expanduser().resolve(),
    )
    return ctx, timings
