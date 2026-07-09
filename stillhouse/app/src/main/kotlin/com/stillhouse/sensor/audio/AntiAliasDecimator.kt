// GENERATED COPY of phone/.../audio/AntiAliasDecimator.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.audio

import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.roundToInt
import kotlin.math.sin

/**
 * Streaming integer-decimating low-pass for proper anti-aliasing.
 *
 * The mic runs at a native rate (48 kHz on modern phones); capturing straight to
 * 16 kHz lets the device's resampler fold mic energy above the 8 kHz Nyquist back
 * into the band (aliasing seen at ~6.5–8 kHz). This applies a steep windowed-sinc
 * FIR low-pass BEFORE decimating by [factor], so >Nyquist content is removed
 * first. Filter history carries across [process] calls so burst boundaries don't
 * introduce discontinuities.
 *
 * Polyphase: the FIR is evaluated only at the kept (every [factor]-th) output
 * sample, so cost is ~outputRate × taps, not inputRate × taps.
 */
class AntiAliasDecimator(
    inputRateHz: Int,
    private val factor: Int,
    cutoffHz: Double,
    numTaps: Int = 97,
) {
    private val taps: DoubleArray = designLowpass(inputRateHz, cutoffHz, numTaps)
    private val history = DoubleArray(taps.size)  // ring of most-recent input samples
    private var head = 0                           // next write position
    private var phase = 0                          // input-sample counter mod factor

    /** Max decimated outputs produced from [nIn] input samples (buffer sizing). */
    fun maxOutputs(nIn: Int): Int = nIn / factor + 1

    /**
     * Feed [n] input PCM16 samples from [input]; write decimated PCM16 into [out]
     * starting at [outOffset]. Returns the number of output samples written.
     * [out] must have room for at least [maxOutputs] (n) samples.
     */
    fun process(input: ShortArray, n: Int, out: ShortArray, outOffset: Int): Int {
        val taps = this.taps
        val hist = this.history
        val size = hist.size
        var o = outOffset
        for (i in 0 until n) {
            hist[head] = input[i].toDouble()
            head = if (head + 1 == size) 0 else head + 1
            if (++phase == factor) {
                phase = 0
                var acc = 0.0
                var idx = head - 1
                if (idx < 0) idx += size
                for (k in taps.indices) {
                    acc += taps[k] * hist[idx]
                    idx = if (idx == 0) size - 1 else idx - 1
                }
                out[o++] = acc.roundToInt().coerceIn(-32768, 32767).toShort()
            }
        }
        return o - outOffset
    }

    private companion object {
        /** Blackman-windowed sinc low-pass, DC-normalized to unity gain. */
        fun designLowpass(fs: Int, fc: Double, n: Int): DoubleArray {
            val taps = DoubleArray(n)
            val m = (n - 1).toDouble()
            val wc = 2.0 * PI * fc / fs
            var sum = 0.0
            for (i in 0 until n) {
                val x = i - m / 2.0
                val sinc = if (x == 0.0) wc / PI else sin(wc * x) / (PI * x)
                val w = 0.42 - 0.5 * cos(2.0 * PI * i / m) + 0.08 * cos(4.0 * PI * i / m)
                taps[i] = sinc * w
                sum += taps[i]
            }
            for (i in 0 until n) taps[i] /= sum
            return taps
        }
    }
}
