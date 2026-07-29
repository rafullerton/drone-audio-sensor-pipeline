package com.dronesensor.app.detect

import android.content.Context
import android.util.Log
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform

/**
 * The REAL GANON v6p, on-device. Runs the actual `jwehlen-cell/ganon-v4` package
 * + the real joblib TP/FP models inside an embedded CPython (Chaquopy) — the same
 * `GanonDetector(...).detect(pcm16, sr)` the cloud validator runs, so a phone
 * decision is numerically identical to a cloud decision. No port, no
 * reimplementation.
 *
 * Kotlin ↔ Python via [ganon_bridge.py]: `init()` loads config + detection config
 * + template bank + gate ONCE; `score(pcm_bytes, sr)` returns
 * [fired, correlation, prob_tp(-1 if None), n_candidates].
 *
 * GANON applies its own TP/FP gate at the configured threshold internally, so
 * `fired` is authoritative here — we do NOT re-threshold. GANON resamples to
 * 8 kHz internally, so the 16 kHz window is passed through unchanged.
 */
class GanonChaquopyDetector private constructor(private val bridge: PyObject) : EdgeDetector {

    override fun score(pcm: ShortArray, sampleRate: Int, windowStartMs: Long): DetectionResult {
        val out = bridge.callAttr("score", pcm.toBytesLe(), sampleRate).asList()
        val fired = out[0].toDouble() >= 0.5
        val corr = out[1].toDouble().toFloat()
        val prob = out[2].toDouble().toFloat()          // -1 => GANON returned None
        val windowMs = pcm.size * 1000L / sampleRate
        return DetectionResult(
            fired = fired,
            correlation = corr,
            probTp = if (prob < 0f) corr else prob,     // surface corr when the gate abstained
            freqBandHz = 0f,                            // GANON dict carries per-candidate bands; not surfaced
            windowStartMs = windowStartMs,
            windowEndMs = windowStartMs + windowMs,
        )
    }

    /** Phase 3: swap in a pushed config/template bank. `detectionConfig`/`templateBank`
     *  may be absolute paths (a template downloaded to the app's writable dir) or
     *  bare ganon_pkg names. The bridge builds the new detector first and only swaps
     *  on success, so a failed reload keeps the running config (baked-in fallback);
     *  this call still throws on failure so the caller can log + leave state as-is. */
    fun reload(detectionConfig: String, templateBank: String, configVersion: Int): String =
        bridge.callAttr("reload", detectionConfig, templateBank, "", configVersion).toString()

    /** The currently-loaded GANON config identity as a JSON string (config_version,
     *  config/detection_config/template_bank names, source) — surfaced in SoH. */
    fun configInfo(): String = bridge.callAttr("config_info").toString()

    override fun close() { /* Python stays warm for the process lifetime */ }

    companion object {
        private const val TAG = "GanonChaquopy"

        /** Start Python (idempotent), load ganon_bridge, init the detector. Throws
         *  if Chaquopy or the staged GANON package is missing — the caller falls
         *  back to the native detector. */
        fun create(context: Context): GanonChaquopyDetector {
            if (!Python.isStarted()) Python.start(AndroidPlatform(context))
            val py = Python.getInstance()
            val bridge = py.getModule("ganon_bridge")
            val status = bridge.callAttr("init").toString()
            Log.i(TAG, "GANON on-device init: $status")
            return GanonChaquopyDetector(bridge)
        }
    }
}
