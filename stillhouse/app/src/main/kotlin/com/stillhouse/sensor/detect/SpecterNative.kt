package com.stillhouse.sensor.detect

/**
 * JNI binding to the native Specter matcher (libspecter.so). The matcher does the
 * heavy STFT + template cross-correlation (native for the G8 time budget); this
 * class is just the thin Kotlin edge. The TP/FP gate is applied separately in
 * Kotlin via onnxruntime — see [SpecterDetector].
 */
internal object SpecterNative {
    @Volatile private var loaded = false

    fun ensureLoaded() {
        if (loaded) return
        synchronized(this) { if (!loaded) { System.loadLibrary("specter"); loaded = true } }
    }

    /** Load the template bank (flattened bytes baked into assets). */
    external fun nativeLoadTemplates(bank: ByteArray): Boolean

    /**
     * Score one PCM16 window. Returns a flat float array:
     * [peakFound, correlation, freqBandHz, peakDurationS, nFeatures, features...].
     */
    external fun nativeScore(pcm: ShortArray, sampleRate: Int): FloatArray
}
