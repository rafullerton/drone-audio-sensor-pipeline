package com.dronesensor.app

import android.content.Context
import com.dronesensor.app.config.AppConfig

/**
 * Stillhouse-specific tunables and endpoint derivation, kept OUT of the ported
 * [AppConfig] so that class stays a verbatim copy of Bonded's (the shared
 * enrollment/config/SoH plumbing depends on its exact field set). Values here are
 * the edge-detection design constants; the few that the cloud may want to steer
 * are overridable via the signed `/v1/device-config` response (ConfigPoller).
 */
object EdgeConfig {

    // ---- Capture ----
    const val SAMPLE_RATE_HZ = 16_000            // Specter is a 16 kHz-band detector
    const val NATIVE_CAPTURE_HZ = 48_000
    const val ANTIALIAS_CUTOFF_HZ = 7_400.0

    // ---- Ring buffer ----
    // Holds enough history to always satisfy the 60 s pre-roll plus detector
    // windows and uplink lag. 10 min @ 16 kHz PCM16 = ~19.2 MB.
    const val RING_SECONDS = 600

    // ---- Detector (GANON v6p on-device) ----
    // GANON's science window is 8.2 s; "sliding window of half the window Specter
    // expects for cycle time" => hop = window / 2 = 4.1 s.
    const val WINDOW_MS = 8_200L
    const val HOP_MS = 4_100L
    // Confirm gate on the TP/FP model probability — only used by the native
    // placeholder path; the real GANON applies its own gate internally.
    const val PROB_TP_THRESHOLD = 0.60f
    // Backend: "ganon" = the REAL GANON v6p via embedded Python (Chaquopy;
    // numerically identical to the cloud) — DEFAULT. "native" = the C++ placeholder
    // matcher (lighter, not drone-accurate) as a fallback. Overridable via the
    // signed /v1/device-config (ConfigPoller) if we ever want to switch remotely.
    const val DETECTOR_BACKEND = "ganon"

    // ---- Event engine (Distiller) ----
    const val PREROLL_S = 60                     // upload starts 60 s BEFORE first detection
    const val POSTROLL_S = 60                    // ...and ends 60 s AFTER the last detection
    // "no new detection for POSTROLL_S" both declares the event over AND bounds
    // the tail — same 60 s doing double duty.
    const val STILL_ACTIVE_MS = 30_000L          // "still seeing it" heartbeat cadence during an event

    // ---- Uplink burst framing (event audio) ----
    const val BURST_MS = 5_000                   // event audio uploaded as 5 s signed FLAC bursts

    // ---- Encrypted disk spool (low-bandwidth resilience) ----
    // When the uplink can't keep up, event audio spools to Keystore-encrypted
    // disk and drains oldest-first. Cap the spool so a long outage can't fill
    // storage; drop-oldest past the cap.
    const val SPOOL_MAX_BYTES = 512L * 1024 * 1024   // ~4.5 h of 16 kHz FLAC

    // ---- On-edge detection label ----
    // Edge detections are tagged distinctly from the cloud validators (Phantom /
    // Specter) so the operator can see they came from the phone. They DO fire TAK.
    const val EDGE_VALIDATOR_NAME = "Cask"
    // The on-device GANON generation, reported in SoH alongside the config identity.
    const val GANON_VERSION = "v6p"

    // ---- GANON config identity (SoH read-back) ----
    // Mirrors the defaults ganon_bridge.init() loads. Reported per-phone in SoH so
    // the admin can see each edge phone's running GANON config. Phase 3 (the
    // `_ganon_target` config push) replaces these with the *actually loaded* config
    // reported from the bridge, and GANON_CONFIG_SOURCE flips "baked-in" -> "pushed".
    const val GANON_DETECTION_CONFIG = "cascade_SF_drone_8.2WAV_stage10.0_stage20.0.json"
    const val GANON_TEMPLATE_BANK = "templates_shaw_drones_2temps.npz"
    const val GANON_CONFIG_SOURCE = "baked-in"

    /** `…/v1/bursts` -> `…/v1/detections` (the new signed edge-detection endpoint). */
    fun detectionUrl(ctx: Context): String? {
        val ingest = AppConfig.get(ctx).ingestUrl
        if (ingest.isBlank()) return null
        return ingest.replace(Regex("/v1/bursts/?$"), "/v1/detections")
    }
}
