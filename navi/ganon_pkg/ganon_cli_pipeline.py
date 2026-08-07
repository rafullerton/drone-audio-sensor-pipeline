from __future__ import annotations

import argparse
import io
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from typing import Any


def labeled_json_batch_workers(requested: int, n_files: int) -> int:
    """Parallel worker count for ``--labeled-json-dir`` (capped by number of JSON files)."""
    if n_files <= 0:
        return 1
    if requested == 1:
        return 1
    if requested > 1:
        return max(1, min(int(requested), n_files))
    cpu = os.cpu_count() or 4
    return max(1, min(16, max(4, cpu * 2), n_files))


def qst_pipeline_batch_workers(requested: int, n_segments: int) -> int:
    """
    Parallel segment count for ``--qst-chunk-pipeline`` (ThreadPoolExecutor).

    Auto (``--qst-pipeline-max-workers 0``) uses a **moderate** cap so many segments run at once,
    while ``run_chunked_mode`` shrinks inner template/detection process pools when
    ``GANON_QST_PIPELINE_OUTER_WORKERS`` is set (see ``run_qst_chunk_pipeline_cli``) so
    ``outer_threads × inner_processes`` does not oversubscribe the host.
    """
    if n_segments <= 0:
        return 1
    if requested == 1:
        return 1
    if requested > 1:
        return max(1, min(int(requested), n_segments))
    cpu = os.cpu_count() or 8
    cap = min(12, max(4, (cpu * 3 + 2) // 4))
    return max(1, min(cap, n_segments))


def _effective_chunk_pool_workers_for_qst_outer_parallelism(base_workers: int) -> int:
    """
    When the QST chunk pipeline runs multiple segment jobs concurrently, each job's
    ``run_chunked_mode`` would otherwise spawn full-sized process pools. The pipeline sets
    ``GANON_QST_PIPELINE_OUTER_WORKERS`` to the segment thread count; this caps inner pools to
    about ``CPU // outer`` so the machine stays responsive and stragglers are less likely.
    """
    raw = (os.environ.get("GANON_QST_PIPELINE_OUTER_WORKERS") or "").strip()
    if not raw:
        return int(base_workers)
    try:
        outer = int(raw)
    except ValueError:
        return int(base_workers)
    if outer <= 1:
        return int(base_workers)
    cpu = os.cpu_count() or 8
    inner_cap = max(1, cpu // max(1, outer))
    return max(1, min(int(base_workers), inner_cap))


_labeled_json_log_lock = threading.Lock()


def _labeled_json_log(msg: str) -> None:
    with _labeled_json_log_lock:
        print(msg, flush=True)


def _run_labeled_json_one_file(
    jp: Path,
    args: argparse.Namespace,
    *,
    secret: str,
    half_sec: float,
    out_dir: Path,
    load_json: Any,
    human_label_tp_fp: Any,
    parse_json_iso_datetime: Any,
    format_qst_utc_z: Any,
    resolve_qst_source_id: Any,
    fetch_qst_audio_core: Any,
    load_runtime_context: Any,
    run_labeled_json_chunk_spectrogram_export: Any,
    run_detection_pipeline: Any,
    write_summary_jsons: Any,
) -> tuple[str, str]:
    """
    Process one label JSON: QST fetch, then either detection summaries or chunk spectrogram export.

    Returns ``(status, detail)`` where ``status`` is ``ok``, ``skip``, or ``fail``.
    """
    pad = timedelta(seconds=half_sec)
    try:
        data = load_json(jp)
    except (OSError, json.JSONDecodeError) as exc:
        return ("skip", f"{jp.name}: cannot read JSON ({exc})")

    hl = human_label_tp_fp(data.get("HumanLabel"))
    if hl is None:
        return ("skip", f"{jp.name}: HumanLabel is not TP or FP")

    try:
        t_start = parse_json_iso_datetime(data.get("StartTime"))
        t_end = parse_json_iso_datetime(data.get("EndTime"))
    except (ValueError, TypeError) as exc:
        return ("skip", f"{jp.name}: StartTime/EndTime ({exc})")

    if t_end <= t_start:
        return ("skip", f"{jp.name}: EndTime must be after StartTime")

    mid = t_start + (t_end - t_start) / 2
    w0 = mid - pad
    w1 = mid + pad
    station = str(data.get("Station") or args.qst_station or "").strip()
    channel = str(data.get("Channel") or args.qst_channel or "").strip()
    if not station or not channel:
        return (
            "skip",
            f"{jp.name}: need Station and Channel in JSON or --qst-station / --qst-channel",
        )

    source_id = resolve_qst_source_id(args, data)
    if not source_id:
        return (
            "skip",
            f"{jp.name}: no QST source_id (set SourceId in JSON or "
            "--qst-source-id or QST_SOURCE_ID / GANON_QST_SOURCE_ID)",
        )

    _labeled_json_log(
        f"[LABELED] {jp.name}  label={hl}  mid={format_qst_utc_z(mid)}  "
        f"QST=[{format_qst_utc_z(w0)} .. {format_qst_utc_z(w1)}]  "
        f"station={station!r} channel={channel!r} source_id={source_id!r}"
    )
    try:
        sig, sr, t_req0, dur, st_ret, net_ret, ch_ret = fetch_qst_audio_core(
            w0,
            w1,
            station=station,
            channel=channel,
            source_id=source_id,
            keycloak_url=str(args.qst_keycloak_url),
            client_id=str(args.qst_client_id),
            api_base=str(args.qst_api_base),
            timeout=float(args.qst_timeout),
            secret=secret,
        )
    except Exception as exc:
        return ("fail", f"{jp.name}: QST ({exc})")

    try:
        ctx, timings = load_runtime_context(
            args,
            preloaded=(sig, sr, t_req0, dur, st_ret, net_ret, ch_ret),
        )
    except Exception as exc:
        return ("fail", f"{jp.name}: context ({exc})")

    if getattr(args, "labeled_json_export_chunk_spectrograms", False):
        try:
            n_chunks = run_labeled_json_chunk_spectrogram_export(
                ctx,
                args,
                out_dir=out_dir,
                stem=jp.stem,
                extra_fields={
                    "HumanLabel": hl,
                    "SourceLabeledJson": str(jp.resolve()),
                },
                timings=timings,
            )
        except Exception as exc:
            return ("fail", f"{jp.name}: spectrogram export ({exc})")
        _labeled_json_log(
            f"[LABELED] {jp.name} -> exported {n_chunks} chunk spectrogram record(s) (NPZ+JSON)"
        )
        return ("ok", jp.name)

    try:
        candidates = run_detection_pipeline(ctx, args, timings)
    except Exception as exc:
        return ("fail", f"{jp.name}: detection ({exc})")

    stop_one = bool(ctx.detection_config.get("stop_after_first_summary_json", False))
    written = write_summary_jsons(
        candidates=candidates,
        output_dir=out_dir,
        start_time=ctx.start_time,
        max_files=1 if stop_one else None,
        full_recording_span=stop_one,
        recording_duration_seconds=float(ctx.duration_seconds),
        extra_json_fields={
            "HumanLabel": hl,
            "SourceLabeledJson": str(jp.resolve()),
        },
        filename_stem_prefix=jp.stem,
        drop_duplicate_staging_overlaps=bool(ctx.detection_config.get("drop_duplicate_staging_overlaps", False)),
    )
    _labeled_json_log(f"[LABELED] {jp.name} -> wrote {len(written)} JSON(s)")
    return ("ok", jp.name)


def run_labeled_json_dir_cli(args: argparse.Namespace, deps: dict[str, Any]) -> int:
    """Process TP/FP labeled JSONs: midpoint of StartTime/EndTime, QST ±half-window, run detector, write JSONs."""
    root = Path(str(args.labeled_json_dir)).expanduser().resolve()
    if not root.is_dir():
        print(f"[ERROR] Not a directory: {root}", file=sys.stderr)
        return 1

    secret = (os.environ.get("QST_CLIENT_SECRET") or os.environ.get("GANON_QST_CLIENT_SECRET", "")).strip()
    if not secret:
        print(
            "[ERROR] Set QST_CLIENT_SECRET or GANON_QST_CLIENT_SECRET for --labeled-json-dir.",
            file=sys.stderr,
        )
        return 1

    half_sec = float(getattr(args, "labeled_qst_half_window_seconds", 4.0))
    if half_sec <= 0:
        print("[ERROR] --labeled-qst-half-window-seconds must be > 0", file=sys.stderr)
        return 1
    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    paths = sorted(root.glob("*.json"))
    if not paths:
        print(f"[WARN] No *.json files under {root}")
        return 0

    n_ok = 0
    n_skip = 0
    n_fail = 0
    req_workers = int(getattr(args, "labeled_json_max_workers", 0) or 0)
    n_workers = labeled_json_batch_workers(req_workers, len(paths))
    if n_workers > 1:
        print(
            f"[LABELED] parallel: max_workers={n_workers} "
            f"(set --labeled-json-max-workers 1 for sequential; 0 = auto)"
        )
        with ThreadPoolExecutor(max_workers=n_workers) as executor:
            future_map = {
                executor.submit(
                    _run_labeled_json_one_file,
                    jp,
                    args,
                    secret=secret,
                    half_sec=half_sec,
                    out_dir=out_dir,
                    **deps,
                ): jp
                for jp in paths
            }
            for fut in as_completed(future_map):
                jp = future_map[fut]
                try:
                    status, detail = fut.result()
                except Exception as exc:
                    _labeled_json_log(f"[FAIL] {jp.name}: unhandled ({exc})")
                    n_fail += 1
                    continue
                if status == "ok":
                    n_ok += 1
                elif status == "skip":
                    _labeled_json_log(f"[SKIP] {detail}")
                    n_skip += 1
                else:
                    _labeled_json_log(f"[FAIL] {detail}")
                    n_fail += 1
    else:
        for jp in paths:
            status, detail = _run_labeled_json_one_file(
                jp,
                args,
                secret=secret,
                half_sec=half_sec,
                out_dir=out_dir,
                **deps,
            )
            if status == "ok":
                n_ok += 1
            elif status == "skip":
                print(f"[SKIP] {detail}")
                n_skip += 1
            else:
                print(f"[FAIL] {detail}")
                n_fail += 1

    print(
        f"[LABELED] done: processed_ok={n_ok} skipped={n_skip} failed={n_fail} output_dir={out_dir}"
    )
    return 0 if n_fail == 0 else 1


def _run_qst_pipeline_segment(payload: dict[str, Any], deps: dict[str, Any]) -> tuple[str, str, int]:
    """One QST window: fetch, detect, write summary JSON(s), optionally save segment WAV."""
    chunk_idx = int(payload["chunk_idx"])
    t0 = payload["t0"]
    t1 = payload["t1"]
    args = payload["args"]
    secret = str(payload["secret"])
    reuse = payload["reuse"]
    wav_dir: Path | None = payload.get("wav_dir")
    out_dir: Path = payload["out_dir"]
    net_token = str(payload.get("wav_network") or "UNK").strip() or "UNK"
    segment_total = int(payload.get("segment_total") or 0)

    source_id = deps["resolve_qst_source_id"](args)
    station = str(payload.get("qst_station_override") or args.qst_station or "").strip()
    channel = str(payload.get("qst_channel_override") or args.qst_channel or "").strip()
    if not station or not channel:
        return (
            "fail",
            f"chunk {chunk_idx} UTC {deps['format_qst_utc_z'](t0)} .. {deps['format_qst_utc_z'](t1)}: missing station/channel",
            chunk_idx,
        )

    span = f"{deps['format_qst_utc_z'](t0)} .. {deps['format_qst_utc_z'](t1)}"
    nw = int(payload.get("pipeline_workers") or 1)
    seg_log = (os.environ.get("GANON_QST_PIPELINE_SEGMENT_LOG") or "").strip().lower()
    if seg_log in ("0", "false", "no", "off"):
        log_seg_start = False
    elif seg_log in ("1", "true", "yes", "all"):
        log_seg_start = True
    else:
        log_seg_start = nw <= 1
    if log_seg_start:
        print(
            f"[SEGMENT] start {chunk_idx + 1}/{segment_total} station={station} channel={channel} span={span}",
            flush=True,
        )

    try:
        sig, fs, _st_req, dur, station, _network, channel = deps["fetch_qst_audio_core"](
            t0,
            t1,
            station=station,
            channel=channel,
            source_id=source_id,
            keycloak_url=str(args.qst_keycloak_url),
            client_id=str(args.qst_client_id),
            api_base=str(args.qst_api_base),
            timeout=float(args.qst_timeout),
            secret=secret,
            verbose=False,
        )
    except Exception as exc:
        return ("fail", f"chunk {chunk_idx} UTC {span}: QST ({exc})", chunk_idx)

    preloaded = (sig, fs, t0, dur, station, net_token, channel)

    deps["_tp_cascade_set_last"](None)
    capture_logs = bool(payload.get("capture_logs", False))
    run_log = io.StringIO()
    try:
        if capture_logs:
            with redirect_stdout(run_log), redirect_stderr(run_log):
                ctx, _timings = deps["load_runtime_context"](
                    args,
                    preloaded=preloaded,
                    reuse_configs_templates=reuse,
                )
                candidates = deps["run_detection_pipeline"](ctx, args, {})
        else:
            ctx, _timings = deps["load_runtime_context"](
                args,
                preloaded=preloaded,
                reuse_configs_templates=reuse,
            )
            candidates = deps["run_detection_pipeline"](ctx, args, {})
    except Exception as exc:
        reason = deps["_tp_eval_reason_from_text"](run_log.getvalue())
        return (
            "fail",
            f"segment {chunk_idx + 1}/{segment_total} station={station} channel={channel} "
            f"start={deps['format_qst_utc_z'](t0)} end={deps['format_qst_utc_z'](t1)} status=fail detections=0 reason={reason} "
            f"pipeline_error=({exc})",
            chunk_idx,
        )

    fname: str | None = None
    if wav_dir is not None:
        fname = deps["build_standard_wav_filename_for_save"](
            net_token, station, channel, t0, float(ctx.duration_seconds)
        )
        try:
            deps["save_combined_wav"](str(wav_dir / fname), ctx.signal, ctx.sample_rate)
        except Exception as exc:
            return ("fail", f"chunk {chunk_idx} UTC {span}: wav ({exc})", chunk_idx)

    fields = {
        "QstChunkIndex": chunk_idx,
        "QstChunkStartUtc": deps["format_qst_utc_z"](t0),
        "QstChunkEndUtc": deps["format_qst_utc_z"](t1),
    }
    msrc = payload.get("map_source_wav_path")
    if msrc:
        fields["MapSourceWavPath"] = str(msrc)
    if fname is not None:
        fields["SavedWavFilename"] = fname
    hl_map = (str(payload.get("human_label") or "")).strip().upper()
    if hl_map not in ("TP", "FP"):
        hl_map = (str(getattr(args, "qst_human_label", None) or "")).strip().upper()
    if hl_map in ("TP", "FP"):
        fields["HumanLabel"] = hl_map
    stop_one = bool(ctx.detection_config.get("stop_after_first_summary_json", False))
    json_stem = (
        f"qstpipe_{chunk_idx:06d}_{deps['_summary_json_stem_fragment'](station)}"
        f"_{deps['_summary_json_stem_fragment'](channel)}_{deps['_summary_json_stem_fragment'](net_token)}"
    )
    if capture_logs:
        with redirect_stdout(run_log), redirect_stderr(run_log):
            deps["write_summary_jsons"](
                candidates=candidates,
                output_dir=out_dir,
                start_time=ctx.start_time,
                max_files=1 if stop_one else None,
                full_recording_span=stop_one,
                recording_duration_seconds=float(ctx.duration_seconds),
                extra_json_fields=fields,
                filename_stem_prefix=json_stem,
                drop_duplicate_staging_overlaps=bool(ctx.detection_config.get("drop_duplicate_staging_overlaps", False)),
            )
        tp_line = deps["_tp_cascade_get_last"]() or deps["_parse_last_tp_cascade_fields"](run_log.getvalue()) or {}
    else:
        deps["write_summary_jsons"](
            candidates=candidates,
            output_dir=out_dir,
            start_time=ctx.start_time,
            max_files=1 if stop_one else None,
            full_recording_span=stop_one,
            recording_duration_seconds=float(ctx.duration_seconds),
            extra_json_fields=fields,
            filename_stem_prefix=json_stem,
            drop_duplicate_staging_overlaps=bool(ctx.detection_config.get("drop_duplicate_staging_overlaps", False)),
        )
        tp_line = deps["_tp_cascade_get_last"]() or {}
    raw1, thr1 = deps["_tp_model_stage_config"](ctx.detection_config, 1)
    raw2, thr2 = deps["_tp_model_stage_config"](ctx.detection_config, 2)
    s1_prob = tp_line.get("stage1_prob", "NA")
    s1_thr = tp_line.get("stage1_thr", f"{thr1:.6f}" if raw1 else "NA")
    s1_pass = tp_line.get("stage1_pass", "not_evaluated")
    s2_eval = tp_line.get("stage2_eval", "no")
    s2_prob = tp_line.get("stage2_prob", "NA")
    s2_thr = tp_line.get("stage2_thr", f"{thr2:.6f}" if raw2 else "NA")
    s2_pass = "not_evaluated" if s2_eval != "yes" else ("yes" if tp_line.get("final_pass", "no") == "yes" and s1_pass == "yes" else "no")
    final_pass = tp_line.get("final_pass", "not_evaluated")
    detail = (
        f"segment {chunk_idx + 1}/{segment_total} station={station} channel={channel} "
        f"start={deps['format_qst_utc_z'](t0)} end={deps['format_qst_utc_z'](t1)} "
        f"stage1_prob={s1_prob} stage1_thr={s1_thr} stage1_pass={s1_pass} "
        f"stage2_eval={s2_eval} stage2_prob={s2_prob} stage2_thr={s2_thr} stage2_pass={s2_pass} "
        f"final_pass={final_pass}"
    )
    return ("ok", detail, chunk_idx)


def run_qst_chunk_pipeline_cli(args: argparse.Namespace, deps: dict[str, Any]) -> int:
    """
    Split a UTC span into fixed segments, fetch each from QST, run detections, write summary JSONs.
    Optionally save per-segment WAV files when ``--qst-pipeline-wav-dir`` is set.
    """
    secret = (os.environ.get("QST_CLIENT_SECRET") or os.environ.get("GANON_QST_CLIENT_SECRET", "")).strip()
    if not secret:
        print(
            "[ERROR] Set QST_CLIENT_SECRET or GANON_QST_CLIENT_SECRET for --qst-chunk-pipeline.",
            file=sys.stderr,
        )
        return 1
    try:
        dc = deps["load_json"](args.detection_config)
        print(f"[BATCH] {deps['_tp_cascade_thresholds_text'](dc)}")
    except Exception as exc:
        print(f"[BATCH] tp_gate=unknown (could not read detection config: {exc})", file=sys.stderr)

    wav_dir_arg = (str(getattr(args, "qst_pipeline_wav_dir", "") or "")).strip()
    wav_dir: Path | None = Path(wav_dir_arg).expanduser().resolve() if wav_dir_arg else None
    if wav_dir is not None:
        wav_dir.mkdir(parents=True, exist_ok=True)
    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    module_root = str(Path(args.module_root).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    load_template_bank = deps["load_template_bank"]

    main_cfg = deps["load_main_config"](args.config)
    det_cfg = deps["load_json"](args.detection_config)
    template_bank = load_template_bank(args.template_bank)
    if not template_bank:
        print("[ERROR] Template bank is empty.", file=sys.stderr)
        return 1
    reuse = (main_cfg, det_cfg, template_bank)

    net = getattr(args, "qst_filename_network", None)
    net = (str(net).strip() if net is not None else "") or "UNK"

    map_path_str = (str(getattr(args, "qst_chunk_map_file", None) or "")).strip()
    if map_path_str:
        map_path = Path(map_path_str).expanduser().resolve()
        try:
            map_rows = deps["read_qst_chunk_map_windows"](map_path)
        except Exception as exc:
            print(f"[ERROR] Map file: {exc}", file=sys.stderr)
            return 1
        if not map_rows:
            print("[ERROR] Map file has no data rows.", file=sys.stderr)
            return 1
        t0g = min(r[3] for r in map_rows)
        t1g = max(r[4] for r in map_rows)
        print(f"[BATCH] rows={len(map_rows)} map={map_path}", flush=True)
        n_segments = len(map_rows)
        payloads = [
            {
                "chunk_idx": wi,
                "t0": row[3],
                "t1": row[4],
                "args": args,
                "secret": secret,
                "reuse": reuse,
                "wav_dir": wav_dir,
                "out_dir": out_dir,
                "wav_network": net,
                "segment_total": n_segments,
                "qst_station_override": row[1],
                "qst_channel_override": row[2],
                "map_source_wav_path": row[0],
                "human_label": row[5],
            }
            for wi, row in enumerate(map_rows)
        ]
    else:
        t0g = deps["parse_qst_iso_utc"](str(args.qst_start_utc))
        t1g = deps["parse_qst_iso_utc"](str(args.qst_end_utc))
        chunk_sec = float(getattr(args, "qst_chunk_seconds", 8.0))
        windows = deps["iter_qst_pipeline_windows"](t0g, t1g, chunk_sec)
        if not windows:
            print("[ERROR] No pipeline windows (check time span and --qst-chunk-seconds).", file=sys.stderr)
            return 1
        print(
            f"[BATCH] rows={len(windows)} qst_span={deps['format_qst_utc_z'](t0g)}..{deps['format_qst_utc_z'](t1g)} "
            f"chunk_seconds={chunk_sec:g}",
            flush=True,
        )
        n_segments = len(windows)
        payloads = [
            {
                "chunk_idx": wi,
                "t0": a,
                "t1": b,
                "args": args,
                "secret": secret,
                "reuse": reuse,
                "wav_dir": wav_dir,
                "out_dir": out_dir,
                "wav_network": net,
                "segment_total": n_segments,
                "human_label": "",
            }
            for wi, a, b in windows
        ]

    req_w = int(getattr(args, "qst_pipeline_max_workers", 0) or 0)
    n_workers = qst_pipeline_batch_workers(req_w, n_segments)
    for p in payloads:
        p["capture_logs"] = n_workers <= 1
        p["pipeline_workers"] = n_workers
    wav_mode = f"wav_dir={wav_dir}" if wav_dir is not None else "wav_saving=disabled"
    print(f"[BATCH] output_root={out_dir}", flush=True)
    print(f"[BATCH] workers={n_workers} {wav_mode}", flush=True)
    if n_workers > 1:
        cpu_h = os.cpu_count() or 8
        approx_inner = max(1, cpu_h // max(1, int(n_workers)))
        print(
            f"[BATCH] inner template/detection process pools per segment ≲{approx_inner} "
            f"(CPU≈{cpu_h} / {n_workers} concurrent segments; avoids oversubscription).",
            flush=True,
        )

    n_ok = 0
    n_fail = 0
    prev_outer = os.environ.get("GANON_QST_PIPELINE_OUTER_WORKERS")
    os.environ["GANON_QST_PIPELINE_OUTER_WORKERS"] = str(max(1, int(n_workers)))
    try:
        if n_workers > 1:
            with ThreadPoolExecutor(max_workers=n_workers) as executor:
                future_map = {
                    executor.submit(_run_qst_pipeline_segment, p, deps): p for p in payloads
                }
                for fut in as_completed(future_map):
                    p = future_map[fut]
                    try:
                        status, detail, _ci = fut.result()
                    except Exception as exc:
                        seg_i = int(p["chunk_idx"]) + 1
                        print(
                            f"[RUN {seg_i}/{n_segments}] status=error internal_exception={exc!r}",
                            file=sys.stderr,
                        )
                        n_fail += 1
                        continue
                    if status == "ok":
                        n_ok += 1
                        print(f"[RUN {int(_ci) + 1}/{n_segments}] {detail}")
                    else:
                        n_fail += 1
                        print(f"[RUN {int(_ci) + 1}/{n_segments}] {detail}", file=sys.stderr)
        else:
            for p in payloads:
                status, detail, _ci = _run_qst_pipeline_segment(p, deps)
                if status == "ok":
                    n_ok += 1
                    print(f"[RUN {int(_ci) + 1}/{n_segments}] {detail}")
                else:
                    n_fail += 1
                    print(f"[RUN {int(_ci) + 1}/{n_segments}] {detail}", file=sys.stderr)
    finally:
        if prev_outer is None:
            os.environ.pop("GANON_QST_PIPELINE_OUTER_WORKERS", None)
        else:
            os.environ["GANON_QST_PIPELINE_OUTER_WORKERS"] = prev_outer

    print(f"[BATCH] done: ok={n_ok} fail={n_fail} (of {n_segments})")
    return 0 if n_fail == 0 else 1
