package com.dronesensor.app.detect

import java.io.Closeable

/**
 * One on-device detector backend. Two implementations:
 *  - [GanonChaquopyDetector] — the REAL GANON v6p via embedded Python (Chaquopy);
 *    numerically identical to the cloud validator. Default.
 *  - [SpecterDetector] — the native matcher (currently a placeholder pending the
 *    C++ port); a lightweight fallback selectable via config.
 *
 * The [DetectorHarness] scores through this interface, so the backend is a config
 * switch (EdgeConfig.DETECTOR_BACKEND) with no other code change.
 */
interface EdgeDetector : Closeable {
    fun score(pcm: ShortArray, sampleRate: Int, windowStartMs: Long): DetectionResult
    override fun close() {}
}

/** LE-byte view of a PCM16 window (Chaquopy takes ByteArray -> Python bytes). */
internal fun ShortArray.toBytesLe(): ByteArray {
    val out = ByteArray(size * 2)
    var b = 0
    for (s in this) {
        out[b] = (s.toInt() and 0xFF).toByte()
        out[b + 1] = ((s.toInt() shr 8) and 0xFF).toByte()
        b += 2
    }
    return out
}

/** One detector decision over one window. (Extracted from the native SpecterDetector,
 *  which Bonded 4.0 does not ship — the GANON Chaquopy backend is the only backend.) */
data class DetectionResult(
    val fired: Boolean,        // matched a template AND cleared the TP/FP gate
    val correlation: Float,    // best template correlation [0,1]
    val probTp: Float,         // TP/FP gate probability [0,1]
    val freqBandHz: Float,     // dominant matched harmonic band
    val windowStartMs: Long,   // capture time of the window's first sample
    val windowEndMs: Long,     // capture time of the window's last sample
)
