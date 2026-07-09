package com.stillhouse.sensor.detect

import android.content.Context
import android.util.Log
import com.stillhouse.sensor.StillhouseConfig
import java.io.Closeable

/** One detector decision over one window. */
data class DetectionResult(
    val fired: Boolean,        // matched a template AND cleared the TP/FP gate
    val correlation: Float,    // best template correlation [0,1]
    val probTp: Float,         // TP/FP gate probability [0,1]
    val freqBandHz: Float,     // dominant matched harmonic band
    val windowStartMs: Long,   // capture time of the window's first sample
    val windowEndMs: Long,     // capture time of the window's last sample
)

/**
 * On-device Specter: the native GANON matcher gated by the exported TP/FP model.
 *
 * `score()` runs the two-stage cascade the cloud Specter validator runs — first
 * the native correlation/peak match, then the RandomForest/HGB probability gate
 * (exported to ONNX, run here via onnxruntime-android). A window "fires" only if
 * a template peak is found AND `probTp >= threshold`, matching the cloud
 * confirm rule. The template bank and the ONNX gate are baked into the APK assets
 * (Phase 4: pack updates via signed config).
 *
 * PLACEHOLDER note: until the native matcher and the ONNX export land (Phase 1),
 * `score()` runs the native placeholder and, if the ONNX model is absent, treats
 * the placeholder correlation as the probability. Parity against the frozen
 * fixtures is the ship gate.
 */
class SpecterDetector private constructor(
    private val gate: TpFpGate?,
) : Closeable {

    fun score(pcm: ShortArray, sampleRate: Int, windowStartMs: Long): DetectionResult {
        val out = SpecterNative.nativeScore(pcm, sampleRate)
        val peakFound = out[0] >= 0.5f
        val correlation = out[1]
        val nFeat = out[4].toInt()
        val features = FloatArray(nFeat) { out[5 + it] }

        val probTp = when {
            !peakFound -> 0f
            gate != null -> gate.probability(features)
            else -> correlation   // placeholder: no ONNX model yet
        }
        val windowMs = pcm.size * 1000L / sampleRate
        return DetectionResult(
            fired = peakFound && probTp >= StillhouseConfig.PROB_TP_THRESHOLD,
            correlation = correlation,
            probTp = probTp,
            freqBandHz = out[2],
            windowStartMs = windowStartMs,
            windowEndMs = windowStartMs + windowMs,
        )
    }

    override fun close() { gate?.close() }

    companion object {
        private const val TAG = "SpecterDetector"
        private const val TEMPLATE_ASSET = "specter/templates_shaw_drones_2temps.bin"
        private const val GATE_ASSET = "specter/ganon_tp_fp_gate.onnx"

        fun create(context: Context): SpecterDetector {
            SpecterNative.ensureLoaded()
            runCatching {
                context.assets.open(TEMPLATE_ASSET).use { it.readBytes() }
            }.onSuccess { SpecterNative.nativeLoadTemplates(it) }
                .onFailure { Log.w(TAG, "template bank asset missing ($TEMPLATE_ASSET) — placeholder bank") }

            val gate = runCatching { TpFpGate.fromAsset(context, GATE_ASSET) }
                .onFailure { Log.w(TAG, "TP/FP ONNX gate missing ($GATE_ASSET) — using correlation as prob") }
                .getOrNull()
            return SpecterDetector(gate)
        }
    }
}
