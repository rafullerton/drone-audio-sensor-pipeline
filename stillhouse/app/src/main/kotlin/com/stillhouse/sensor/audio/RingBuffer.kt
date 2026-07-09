package com.stillhouse.sensor.audio

/**
 * Fixed-capacity RAM ring of 16 kHz mono PCM16 with per-sample time addressing.
 *
 * Capture appends decimated samples; the detector reads the newest window; the
 * event engine extracts arbitrary [fromMs, toMs] slices for upload — including
 * the 60 s pre-roll, which is always present because the ring holds far more than
 * 60 s. Nothing is ever written to disk here: this is the "audio stays in RAM
 * until a detection earns its upload" surface (encrypted disk is only the uplink
 * spool, downstream).
 *
 * Time addressing: samples are contiguous, so a sample's capture time is
 * `baseCapturedMs + (absoluteSampleIndex - baseSampleIndex) * 1000 / sampleRate`.
 * `baseCapturedMs` is stamped once from the corrected clock at first append and
 * re-anchored on gaps; callers convert a wall-clock window to a sample range via
 * [rangeForMs].
 *
 * Thread-safety: single-writer (capture loop) / multi-reader (detector + event
 * engine). All access is guarded by the intrinsic lock — copies out are cheap
 * relative to the detector, and it keeps the invariant simple.
 */
class RingBuffer(
    private val sampleRate: Int,
    capacitySeconds: Int,
    private val clock: () -> Long,
) {
    private val capacity = sampleRate * capacitySeconds
    private val buf = ShortArray(capacity)
    private var writeIdx = 0            // next write position (mod capacity)
    private var totalWritten = 0L       // absolute count of samples ever appended
    private var baseCapturedMs = 0L     // capture time of absolute sample 0 of the current anchor
    private var baseSampleIndex = 0L    // absolute index the anchor time refers to
    private val lock = Any()

    /** Absolute index of the oldest sample still resident (older ones overwritten). */
    private fun oldestAbs(): Long = maxOf(0L, totalWritten - capacity)

    /** Append [n] freshly-captured, already-decimated samples from [src]. */
    fun append(src: ShortArray, n: Int) {
        if (n <= 0) return
        synchronized(lock) {
            if (totalWritten == 0L) {
                // Anchor the timeline: the first sample of this batch was captured
                // ~n/sampleRate seconds before now (read latency is small; good enough
                // for pre/post-roll windowing which is second-granular).
                baseCapturedMs = clock() - (n * 1000L / sampleRate)
                baseSampleIndex = 0L
            }
            var i = 0
            while (i < n) {
                val chunk = minOf(n - i, capacity - writeIdx)
                System.arraycopy(src, i, buf, writeIdx, chunk)
                writeIdx = (writeIdx + chunk) % capacity
                i += chunk
            }
            totalWritten += n
        }
    }

    /** Re-anchor the clock (e.g. after a capture restart) so time addressing stays true. */
    fun reanchor(capturedMs: Long) {
        synchronized(lock) {
            baseCapturedMs = capturedMs
            baseSampleIndex = totalWritten
        }
    }

    private fun absToMs(abs: Long): Long =
        baseCapturedMs + (abs - baseSampleIndex) * 1000L / sampleRate

    private fun msToAbs(ms: Long): Long =
        baseSampleIndex + (ms - baseCapturedMs) * sampleRate / 1000L

    /** Newest [windowMs] with the capture time of its first sample, or null if not enough audio yet. */
    fun latestSlice(windowMs: Long): Slice? {
        synchronized(lock) {
            val want = (windowMs * sampleRate / 1000L).toInt()
            if (totalWritten < want) return null
            val absFrom = totalWritten - want
            return Slice(copyAbs(absFrom, want), absToMs(absFrom), sampleRate)
        }
    }

    /**
     * Extract [fromMs, toMs] (inclusive of start), clamped to what's resident.
     * Returns the samples plus the ACTUAL capturedMs of the first returned sample
     * (which may be > fromMs if the requested start already scrolled out of the
     * ring). Null if the range is entirely gone or empty.
     */
    data class Slice(val pcm: ShortArray, val startCapturedMs: Long, val sampleRate: Int)

    fun extract(fromMs: Long, toMs: Long): Slice? {
        synchronized(lock) {
            if (toMs <= fromMs || totalWritten == 0L) return null
            var absFrom = msToAbs(fromMs).coerceAtLeast(oldestAbs())
            val absTo = msToAbs(toMs).coerceAtMost(totalWritten)
            if (absTo <= absFrom) return null
            val n = (absTo - absFrom).toInt()
            return Slice(copyAbs(absFrom, n), absToMs(absFrom), sampleRate)
        }
    }

    /** True if [ms] is still within the resident window (pre-roll availability check). */
    fun covers(ms: Long): Boolean = synchronized(lock) {
        totalWritten > 0 && msToAbs(ms) >= oldestAbs() && msToAbs(ms) <= totalWritten
    }

    /** Capture time of the newest resident sample, or 0 if empty. */
    fun newestMs(): Long = synchronized(lock) { if (totalWritten == 0L) 0L else absToMs(totalWritten) }

    private fun copyAbs(absStart: Long, n: Int): ShortArray {
        val out = ShortArray(n)
        val startIdx = ((absStart % capacity) + capacity).toInt() % capacity
        var i = 0
        var idx = startIdx
        while (i < n) {
            val chunk = minOf(n - i, capacity - idx)
            System.arraycopy(buf, idx, out, i, chunk)
            idx = (idx + chunk) % capacity
            i += chunk
        }
        return out
    }
}
