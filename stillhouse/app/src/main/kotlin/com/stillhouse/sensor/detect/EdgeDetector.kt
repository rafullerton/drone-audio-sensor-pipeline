package com.stillhouse.sensor.detect

import java.io.Closeable

/**
 * One on-device detector backend. Two implementations:
 *  - [GanonChaquopyDetector] — the REAL GANON v6p via embedded Python (Chaquopy);
 *    numerically identical to the cloud validator. Default.
 *  - [SpecterDetector] — the native matcher (currently a placeholder pending the
 *    C++ port); a lightweight fallback selectable via config.
 *
 * The [DetectorHarness] scores through this interface, so the backend is a config
 * switch (StillhouseConfig.DETECTOR_BACKEND) with no other code change.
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
