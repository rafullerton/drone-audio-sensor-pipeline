// GENERATED COPY of phone/.../mag/MagCollector.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.mag

import android.content.Context
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import com.connectivity.monitor.stream.FlacEncoder
import java.io.ByteArrayOutputStream
import java.util.zip.GZIPOutputStream
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * Continuous magnetometer capture.
 *
 * SHARED: this is the Bonded original; Gauger takes a generated copy via
 * gauger/tools/port_shared.sh. The only difference between them is CADENCE —
 * Gauger drains on its 60 s SoH heartbeat, Bonded on its 5 s audio-burst cadence,
 * passed in as `deliverySeconds`. Shorter frames cost ~24% more bytes/minute
 * (measured: 9.2 vs 7.4 KB/min) because the FLAC container overhead is amortised
 * over fewer samples; on Bonded that is paid for by the radio already being up.
 *
 * Unlike the one-shot [com.connectivity.monitor.health.ImuProbe] burst, this is a real
 * time series: 50 Hz x 3 axes, buffered in memory and shipped as ONE compressed
 * binary frame per delivery. JSON is not an option at this rate — see [MagFrame]
 * for the wire format and the measured size argument.
 *
 * ## Hardware batching (the whole point)
 * A 50 Hz listener that wakes the application processor 50 times a second on a
 * battery-powered monitor is untenable. Instead the sensor is registered with a
 * `maxReportLatencyUs`, which tells the sensor hub to accumulate events in its
 * **hardware FIFO** and hand them over in one wakeup. The AP sleeps in between;
 * event timestamps are stamped by the hub, so batching costs no time resolution.
 *
 * ## "A frequency that doesn't drop data"
 * The FIFO is finite. Ask for a longer batch than it can hold and the hub silently
 * overwrites the oldest events — the classic way to lose data while believing you
 * are batching. So the batch window is DERIVED from the hardware, never assumed:
 *
 *     safe_batch_seconds = fifoReservedEventCount / rateHz   (then halved for margin)
 *     maxReportLatencyUs = min(delivery interval, safe_batch_seconds)
 *
 * [Sensor.getFifoReservedEventCount] is used rather than `fifoMaxEventCount`
 * because the max is shared across every app batching on the device, while the
 * reserved count is what THIS sensor is guaranteed. A device reporting a zero FIFO
 * has no batching support at all: we then register unbatched (latency 0) and still
 * buffer in memory, which is correct, just less power-efficient.
 *
 * Nothing here is silent. Every frame carries the requested rate, the rate actually
 * observed from event timestamps, the FIFO the decision was based on, and a count
 * of samples dropped from our own buffer — so "is it dropping data?" is answered by
 * the telemetry instead of by inference.
 */
class MagCollector(
    private val context: Context,
    /** Delivery period in seconds. It CAPS the hardware batch window — batching for
     *  longer than we ship buys latency and nothing else. Gauger drains on its SoH
     *  heartbeat (60 s); Bonded drains on the audio burst cadence (5 s), where the
     *  radio is already up so a frame rides along for free. */
    private val deliverySeconds: Int = DELIVERY_SECONDS_DEFAULT,
    /** Seconds of samples held in RAM before the oldest are overwritten (counted,
     *  never silent). Sized independently of delivery so a run of failed uploads
     *  still has headroom. */
    bufferSeconds: Int = BUFFER_SECONDS_DEFAULT,
) {
    private val ringSamples = bufferSeconds * RATE_HZ_MAX

    private val sm: SensorManager? =
        runCatching { ContextCompat.getSystemService(context, SensorManager::class.java) }.getOrNull()
    private val sensor: Sensor? =
        runCatching { sm?.getDefaultSensor(Sensor.TYPE_MAGNETIC_FIELD) }.getOrNull()

    private var thread: HandlerThread? = null
    private var handler: Handler? = null

    // ---- in-memory ring (written on the sensor thread, drained at delivery) ----
    // Interleaved x,y,z as int16 counts at MAG_SCALE (0.01 uT/LSB). A short[] rather
    // than objects: 3000 samples/frame would otherwise be 3000 allocations a minute.
    private val lock = Any()
    private var ring = ShortArray(ringSamples * 3)
    private var ringCount = 0          // samples currently held
    private var ringHead = 0           // next write slot, in samples
    private var droppedSamples = 0L    // overwritten because delivery fell behind
    private var firstEventNs = 0L
    private var lastEventNs = 0L
    private var eventsSeen = 0L

    @Volatile private var running = false
    @Volatile private var rateHz = RATE_HZ_DEFAULT
    @Volatile private var batchLatencyUs = 0
    @Volatile private var fifoReserved = 0
    @Volatile private var fifoMax = 0

    private val listener = object : SensorEventListener {
        override fun onAccuracyChanged(s: Sensor?, accuracy: Int) {}
        override fun onSensorChanged(e: SensorEvent?) {
            val v = e?.values ?: return
            if (v.size < 3) return
            synchronized(lock) {
                if (firstEventNs == 0L) firstEventNs = e.timestamp
                lastEventNs = e.timestamp
                eventsSeen++
                val base = ringHead * 3
                ring[base] = clampToShort(v[0])
                ring[base + 1] = clampToShort(v[1])
                ring[base + 2] = clampToShort(v[2])
                ringHead = (ringHead + 1) % ringSamples
                if (ringCount < ringSamples) ringCount++ else droppedSamples++
            }
        }
    }

    /** uT -> int16 counts at 0.01 uT/LSB, clamped. Earth's field is ~25-65 uT, so
     *  +/-327 uT of headroom covers any realistic disturbance without wrapping. */
    private fun clampToShort(uT: Float): Short {
        val c = (uT * SCALE).roundToInt()
        return c.coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt()).toShort()
    }

    fun isSupported(): Boolean = sensor != null

    /** Register the batched listener. Idempotent; safe with no magnetometer. */
    fun start(rate: Int = RATE_HZ_DEFAULT) {
        val m = sm ?: return
        val s = sensor ?: run { Log.w(TAG, "no magnetometer — mag capture disabled"); return }
        if (running) return
        rateHz = rate.coerceIn(1, RATE_HZ_MAX)

        val t = runCatching { HandlerThread("mag-collector").apply { start() } }.getOrNull() ?: return
        thread = t
        handler = Handler(t.looper)

        fifoMax = runCatching { s.fifoMaxEventCount }.getOrDefault(0)
        fifoReserved = runCatching { s.fifoReservedEventCount }.getOrDefault(0)
        val samplingUs = 1_000_000 / rateHz
        batchLatencyUs = safeBatchLatencyUs(fifoReserved, fifoMax, rateHz, deliverySeconds)

        running = runCatching {
            m.registerListener(listener, s, samplingUs, batchLatencyUs, handler)
        }.getOrDefault(false)

        if (!running) {
            Log.w(TAG, "magnetometer registration REJECTED (rate=${rateHz}Hz batch=${batchLatencyUs}us)")
            stop()
            return
        }
        Log.i(TAG, "magnetometer @ ${rateHz}Hz, batch=${batchLatencyUs / 1000}ms " +
                   "(fifo reserved=$fifoReserved max=$fifoMax)")
    }

    fun stop() {
        runCatching { if (running) sm?.unregisterListener(listener) }
        running = false
        runCatching { thread?.quitSafely() }
        thread = null
        handler = null
    }

    /** Re-register at a new rate (signed config `mag_rate_hz`), preserving the buffer. */
    fun setRate(rate: Int) {
        if (rate == rateHz && running) return
        val wasRunning = running
        stop()
        if (wasRunning) start(rate)
    }

    /**
     * Take everything buffered so far as one frame and clear the buffer.
     * Returns null when there is nothing to send (no sensor, or no samples yet).
     */
    fun drainFrame(): MagFrame? {
        val m = sm
        if (m == null || sensor == null) return null
        val samples: ShortArray
        val n: Int
        val dropped: Long
        val firstNs: Long
        val lastNs: Long
        synchronized(lock) {
            n = ringCount
            if (n == 0) return null
            samples = ShortArray(n * 3)
            // Oldest-first: the ring may have wrapped, so start at head-count.
            val start = ((ringHead - n) % ringSamples + ringSamples) % ringSamples
            for (i in 0 until n) {
                val src = ((start + i) % ringSamples) * 3
                val dst = i * 3
                samples[dst] = ring[src]
                samples[dst + 1] = ring[src + 1]
                samples[dst + 2] = ring[src + 2]
            }
            dropped = droppedSamples
            firstNs = firstEventNs
            lastNs = lastEventNs
            ringCount = 0
            ringHead = 0
            droppedSamples = 0
            firstEventNs = 0
            lastEventNs = 0
        }

        // Sensor timestamps are elapsed-realtime nanos; convert the FIRST sample to
        // wall clock using the current offset so the frame is placeable in time even
        // though the hub stamped it while the AP slept.
        val nowMs = System.currentTimeMillis()
        val nowElapsedNs = SystemClock.elapsedRealtimeNanos()
        val capturedMs = nowMs - ((nowElapsedNs - firstNs) / 1_000_000L)
        val spanMs = ((lastNs - firstNs) / 1_000_000L).coerceAtLeast(0L)
        // Rate ACTUALLY achieved, from the hub's own timestamps — the honest answer
        // to "are we getting 50 Hz?", independent of what we asked for.
        val observedHz = if (spanMs > 0) (n - 1) * 1000.0 / spanMs else 0.0

        val (body, codec, declaredRate) = encodeFrame(samples, n)
        return MagFrame(
            body = body,
            codec = codec,
            declaredRate = declaredRate,
            samples = n,
            rateHz = rateHz,
            observedHz = observedHz,
            durationMs = spanMs.toInt(),
            capturedMs = capturedMs,
            droppedSamples = dropped,
            batchLatencyMs = batchLatencyUs / 1000,
            fifoReserved = fifoReserved,
            fifoMax = fifoMax,
        )
    }

    /** Fields describing capture health, merged into the SoH heartbeat. */
    fun sohFields(): Map<String, Any?> {
        val out = LinkedHashMap<String, Any?>()
        out["magSupported"] = (sensor != null)
        if (sensor == null) {
            out["magStatus"] = "no-sensor"
            return out
        }
        out["magStatus"] = if (running) "ok" else "stopped"
        out["magRateHz"] = rateHz
        out["magBatchMs"] = batchLatencyUs / 1000
        out["magFifoReserved"] = fifoReserved
        out["magFifoMax"] = fifoMax
        // Zero FIFO means the platform cannot batch: capture still works, but the AP
        // wakes per sample. Surfaced so a hot/short-lived unit is explicable.
        if (fifoMax <= 0) out["magBatching"] = "unsupported"
        synchronized(lock) {
            out["magBuffered"] = ringCount
            out["magEventsTotal"] = eventsSeen
        }
        return out
    }

    /**
     * Compress one frame. Returns (body, codec, declaredSampleRate).
     *
     * FLAC, not gzip: the payload is int16, which is exactly what FLAC's linear
     * prediction + Rice coding is built for. Measured on realistic data it is ~30%
     * smaller than gzip (~7.6 KB vs ~10.8 KB per minute) and bit-exact lossless.
     *
     * Laid out PLANAR as one MONO stream — all X, then all Y, then all Z — rather
     * than three streams or three channels, because:
     *   - the body stays a single, plain, valid FLAC file that any tool can decode
     *     and the archive can hold without a custom container;
     *   - Bonded's proven encoder is mono-only, so this needs no changes to it;
     *   - it costs ONE MediaCodec instance per frame instead of three. That matters:
     *     this encoder exists in its current shape because MediaCodec FLAC once hung
     *     indefinitely, so it carries a 3 s deadline and a fallback. Three codec
     *     instantiations a minute would triple the exposure to that.
     * Interleaved x,y,z would break the per-axis correlation the predictor feeds on
     * (measured worse), and planar costs only ~3% over three separate streams.
     *
     * If FLAC is unavailable or faults, fall back to the gzip format ALREADY
     * DEPLOYED and understood by the pipeline — a degraded frame is still a frame a
     * consumer can read, and `codec` says which it got.
     */
    private fun encodeFrame(samples: ShortArray, n: Int): Triple<ByteArray, String, Int> {
        val planar = ShortArray(n * 3)
        for (axis in 0 until 3) {
            val off = axis * n
            for (i in 0 until n) planar[off + i] = samples[i * 3 + axis]
        }
        val pcm = packLe(planar)
        // Prefer declaring the TRUE 50 Hz. Some MediaCodec FLAC encoders reject a
        // rate that far below audio; the sample DATA is identical either way (the
        // rate is only a header field), so fall back to a rate every encoder takes
        // and let the signed manifest stay authoritative on the real rate.
        for (rate in intArrayOf(rateHz, FLAC_FALLBACK_RATE_HZ)) {
            val (bytes, label) = runCatching { FlacEncoder(rate).encode(pcm) }
                .getOrDefault(ByteArray(0) to "")
            if (label == "flac" && bytes.isNotEmpty()) {
                return Triple(patchFlacTotalSamples(bytes, n * 3), CODEC_FLAC, rate)
            }
        }
        Log.w(TAG, "FLAC unavailable for mag frame — falling back to gzip")
        return Triple(gzip(pcm), CODEC_GZIP, rateHz)
    }

    /**
     * Write the true sample count into STREAMINFO.
     *
     * MediaCodec is a STREAMING encoder: it emits the header before it knows how
     * long the stream will be and never seeks back, so it leaves
     * `total_samples = 0` — which the FLAC spec defines as "unknown". That is legal,
     * but it makes the file hostile to ordinary tools: libsndfile reports
     * `frames = 2^63-1` and then FAILS every read path (whole-file, block-wise and
     * seek), rather than degrading. Verified against real device output.
     *
     * Since the archived `.flac` outlives the request that carried its manifest, it
     * should be openable on its own by anything that speaks FLAC. Patching the
     * count here — where the true value is known — is one 5-byte write, and it also
     * makes the per-axis split recoverable from the file alone (`total / 3`).
     *
     * STREAMINFO layout: "fLaC", a 4-byte block header, then a 34-byte body whose
     * bytes 10..17 pack 20b sample_rate | 3b channels-1 | 5b bits-1 | 36b total.
     * The 36-bit field is therefore the low 36 bits of bytes 13..17.
     *
     * Defensive throughout: anything unexpected returns the input untouched. A
     * frame with an awkward header is far better than a corrupted one.
     */
    private fun patchFlacTotalSamples(flac: ByteArray, totalSamples: Int): ByteArray {
        if (totalSamples <= 0 || flac.size < HDR_MIN) return flac
        if (flac[0] != 'f'.code.toByte() || flac[1] != 'L'.code.toByte() ||
            flac[2] != 'a'.code.toByte() || flac[3] != 'C'.code.toByte()
        ) return flac
        if ((flac[4].toInt() and 0x7F) != 0) return flac        // first block must be STREAMINFO
        val blockLen = ((flac[5].toInt() and 0xFF) shl 16) or
            ((flac[6].toInt() and 0xFF) shl 8) or (flac[7].toInt() and 0xFF)
        if (blockLen != STREAMINFO_LEN) return flac

        val off = 8 + 13
        var packed = 0L
        for (i in 0 until 5) packed = (packed shl 8) or (flac[off + i].toLong() and 0xFF)
        // Already populated by some other encoder — leave it alone.
        if ((packed and MASK_36) != 0L) return flac
        val patched = (packed and MASK_36.inv()) or (totalSamples.toLong() and MASK_36)
        val out = flac.copyOf()
        for (i in 0 until 5) out[off + i] = ((patched shr (8 * (4 - i))) and 0xFF).toByte()
        return out
    }

    private fun packLe(s: ShortArray): ByteArray {
        val b = ByteArray(s.size * 2)
        var j = 0
        for (v in s) {
            val i = v.toInt()
            b[j++] = (i and 0xFF).toByte()
            b[j++] = ((i shr 8) and 0xFF).toByte()
        }
        return b
    }

    private fun gzip(raw: ByteArray): ByteArray {
        val bos = ByteArrayOutputStream(raw.size / 2)
        GZIPOutputStream(bos).use { it.write(raw) }
        return bos.toByteArray()
    }

    companion object {
        private const val TAG = "MagCollector"

        /** Body is ONE mono FLAC stream, planar int16: all X, then all Y, then all Z.
         *  `samples` in the manifest is the PER-AXIS count (total frames = samples*3). */
        const val CODEC_FLAC = "mag-i16-flac"
        /** Degraded path when the FLAC encoder faults. NOT legacy: a handset with a
         *  bad codec ships this indefinitely. Gzipped INTERLEAVED int16. */
        const val CODEC_GZIP = "mag-i16-gz"
        /** Declared when an encoder refuses the true rate. Header metadata only —
         *  the manifest's `sample_rate` remains authoritative. */
        private const val FLAC_FALLBACK_RATE_HZ = 8000

        // STREAMINFO patching (see patchFlacTotalSamples).
        private const val STREAMINFO_LEN = 34
        private const val HDR_MIN = 4 + 4 + STREAMINFO_LEN
        private const val MASK_36 = 0xFFFFFFFFFL

        /** Capture rate. 50 Hz x 3 axes is a real time series, not telemetry: it
         *  ships as one gzipped/FLAC int16 frame per delivery, NOT as SoH fields. */
        const val RATE_HZ_DEFAULT = 50
        /** Upper bound accepted from the signed config (`mag_rate_hz`). Also sizes
         *  the in-memory ring, so raising it costs memory even at a lower rate. */
        const val RATE_HZ_MAX = 100
        /** int16 counts per microtesla: 0.01 uT/LSB -> +/-327 uT, ~30x finer than
         *  the sensor's noise floor, so the quantisation is lossless in practice. */
        const val SCALE = 100.0f
        /** Default delivery period. Gauger overrides nothing (its SoH heartbeat is
         *  60 s); Bonded passes its 5 s burst cadence. */
        const val DELIVERY_SECONDS_DEFAULT = 60
        /** Default RAM headroom: ~5 missed 60 s deliveries. At the max rate this is
         *  100 Hz * 300 s * 3 axes * 2 B = 180 KB. */
        const val BUFFER_SECONDS_DEFAULT = 300
        /** Fraction of the sensor FIFO we fill before a flush. The FIFO is shared
         *  with other batching apps and an overrun is SILENT loss in hardware, so
         *  only half of the guaranteed reservation is used. */
        const val FIFO_MARGIN = 0.5

        /**
         * Longest batch window the hardware can hold WITHOUT dropping events.
         *
         * Uses the RESERVED count (guaranteed to this sensor) when the platform
         * reports one, else the shared max, then halves it: the FIFO is shared, we
         * may not be the only batching client, and an overrun is silent data loss.
         * Capped at the delivery interval — batching longer than we ship buys
         * nothing but latency. Returns 0 (unbatched) when there is no FIFO.
         */
        fun safeBatchLatencyUs(reserved: Int, max: Int, rateHz: Int,
                               deliverySeconds: Int = DELIVERY_SECONDS_DEFAULT): Int {
            val capacity = if (reserved > 0) reserved else max
            if (capacity <= 0 || rateHz <= 0) return 0
            val safeSeconds = (capacity.toDouble() / rateHz) * FIFO_MARGIN
            val cappedSeconds = min(safeSeconds, deliverySeconds.toDouble())
            return max(0.0, cappedSeconds * 1_000_000.0).toInt()
        }
    }
}

/** One compressed magnetometer frame, ready to POST. */
data class MagFrame(
    val body: ByteArray,
    /** [MagCollector.CODEC_FLAC] normally; [MagCollector.CODEC_GZIP] if FLAC faulted. */
    val codec: String,
    /** Rate written into the FLAC header, which may differ from [rateHz] if the
     *  encoder refused the true rate. Consumers must trust the manifest, not this. */
    val declaredRate: Int,
    val samples: Int,
    val rateHz: Int,
    val observedHz: Double,
    val durationMs: Int,
    val capturedMs: Long,
    val droppedSamples: Long,
    val batchLatencyMs: Int,
    val fifoReserved: Int,
    val fifoMax: Int,
) {
    // data class + ByteArray: identity equality is wrong, so spell it out.
    override fun equals(other: Any?): Boolean = this === other
    override fun hashCode(): Int = System.identityHashCode(this)
}
