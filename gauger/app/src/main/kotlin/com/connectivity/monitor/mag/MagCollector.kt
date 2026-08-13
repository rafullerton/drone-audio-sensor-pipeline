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
import com.connectivity.monitor.MonitorConfig
import java.io.ByteArrayOutputStream
import java.util.zip.GZIPOutputStream
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * Continuous magnetometer capture for the Gauger monitor.
 *
 * Unlike the one-shot [com.connectivity.monitor.health.ImuProbe] burst, this is a
 * real time series: 50 Hz x 3 axes, buffered in memory and shipped once a minute
 * as ONE compressed binary frame. JSON is not an option at this rate — see
 * [MagFrame] for the wire format and the measured size argument.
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
class MagCollector(private val context: Context) {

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
    private var ring = ShortArray(RING_SAMPLES * 3)
    private var ringCount = 0          // samples currently held
    private var ringHead = 0           // next write slot, in samples
    private var droppedSamples = 0L    // overwritten because delivery fell behind
    private var firstEventNs = 0L
    private var lastEventNs = 0L
    private var eventsSeen = 0L

    @Volatile private var running = false
    @Volatile private var rateHz = MonitorConfig.MAG_RATE_HZ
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
                ringHead = (ringHead + 1) % RING_SAMPLES
                if (ringCount < RING_SAMPLES) ringCount++ else droppedSamples++
            }
        }
    }

    /** uT -> int16 counts at 0.01 uT/LSB, clamped. Earth's field is ~25-65 uT, so
     *  +/-327 uT of headroom covers any realistic disturbance without wrapping. */
    private fun clampToShort(uT: Float): Short {
        val c = (uT * MonitorConfig.MAG_SCALE).roundToInt()
        return c.coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt()).toShort()
    }

    fun isSupported(): Boolean = sensor != null

    /** Register the batched listener. Idempotent; safe with no magnetometer. */
    fun start(rate: Int = MonitorConfig.MAG_RATE_HZ) {
        val m = sm ?: return
        val s = sensor ?: run { Log.w(TAG, "no magnetometer — mag capture disabled"); return }
        if (running) return
        rateHz = rate.coerceIn(1, MonitorConfig.MAG_RATE_HZ_MAX)

        val t = runCatching { HandlerThread("mag-collector").apply { start() } }.getOrNull() ?: return
        thread = t
        handler = Handler(t.looper)

        fifoMax = runCatching { s.fifoMaxEventCount }.getOrDefault(0)
        fifoReserved = runCatching { s.fifoReservedEventCount }.getOrDefault(0)
        val samplingUs = 1_000_000 / rateHz
        batchLatencyUs = safeBatchLatencyUs(fifoReserved, fifoMax, rateHz)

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
            val start = ((ringHead - n) % RING_SAMPLES + RING_SAMPLES) % RING_SAMPLES
            for (i in 0 until n) {
                val src = ((start + i) % RING_SAMPLES) * 3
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

        return MagFrame(
            body = gzip(packLe(samples)),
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

        /** Samples held in memory. Sized at [MonitorConfig.MAG_BUFFER_SECONDS] of
         *  headroom at the max rate, so several failed deliveries can still be
         *  recovered before the oldest data is overwritten (and counted). */
        private val RING_SAMPLES =
            MonitorConfig.MAG_BUFFER_SECONDS * MonitorConfig.MAG_RATE_HZ_MAX

        /**
         * Longest batch window the hardware can hold WITHOUT dropping events.
         *
         * Uses the RESERVED count (guaranteed to this sensor) when the platform
         * reports one, else the shared max, then halves it: the FIFO is shared, we
         * may not be the only batching client, and an overrun is silent data loss.
         * Capped at the delivery interval — batching longer than we ship buys
         * nothing but latency. Returns 0 (unbatched) when there is no FIFO.
         */
        fun safeBatchLatencyUs(reserved: Int, max: Int, rateHz: Int): Int {
            val capacity = if (reserved > 0) reserved else max
            if (capacity <= 0 || rateHz <= 0) return 0
            val safeSeconds = (capacity.toDouble() / rateHz) * MonitorConfig.MAG_FIFO_MARGIN
            val cappedSeconds = min(safeSeconds, MonitorConfig.MAG_DELIVERY_SECONDS.toDouble())
            return max(0.0, cappedSeconds * 1_000_000.0).toInt()
        }
    }
}

/** One compressed magnetometer frame, ready to POST. */
data class MagFrame(
    val body: ByteArray,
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
    /** Wire codec id: interleaved x,y,z int16 little-endian at 0.01 uT/LSB, gzipped. */
    val codec: String get() = "mag-i16-gz"

    // data class + ByteArray: identity equality is wrong, so spell it out.
    override fun equals(other: Any?): Boolean = this === other
    override fun hashCode(): Int = System.identityHashCode(this)
}
