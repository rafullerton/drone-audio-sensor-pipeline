// GENERATED COPY of phone/.../health/ImuProbe.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.health

import android.content.Context
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.hardware.TriggerEvent
import android.hardware.TriggerEventListener
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.abs
import kotlin.math.acos
import kotlin.math.sqrt

/**
 * IMU status — "is the phone still sitting where and how it was placed?" for a
 * sensor that is supposed to be fixed.
 *
 * SHARED: this is the Bonded original; Gauger takes a generated copy via
 * gauger/tools/port_shared.sh. Bonded merges it in [HealthReporter] (60 s cadence),
 * Gauger in GaugerHealth.rich() off MonitorService (adaptive 45 s–5 min). Both own
 * the probe at the SoH-loop level because the motion latch must outlive one report.
 *
 * TWO complementary mechanisms, both reported at the normal SoH cadence (no new
 * uplink, no extra heartbeat):
 *
 *  1. **One-shot sample at each heartbeat** ([sample]) — accelerometer (+ gyroscope
 *     when present) are registered for a few hundred milliseconds, then unregistered.
 *     Gives the CURRENT resting attitude (orientation label + tilt) and whether the
 *     phone is being handled at that instant. Nothing stays registered between
 *     heartbeats, so steady-state cost is ~zero.
 *
 *  2. **Significant-motion latch** ([start]) — Android's `TYPE_SIGNIFICANT_MOTION`
 *     is a HARDWARE trigger sensor (batched in the sensor hub, no app wakeups, no
 *     permission). It is armed once and fires at most once, so it costs effectively
 *     nothing to leave armed; each fire bumps a counter, stamps the time, and re-arms.
 *     This is what catches a phone that was bumped, picked up, or knocked over
 *     BETWEEN heartbeats — the one-shot sample alone would never see it.
 *
 * Every read is wrapped so a missing or misbehaving sensor degrades to a status
 * string instead of taking the reporter down — same contract as the rest of the
 * health package.
 */
class ImuProbe(private val context: Context) {

    private val sm: SensorManager? =
        runCatching { ContextCompat.getSystemService(context, SensorManager::class.java) }.getOrNull()

    private val accel: Sensor? = sensor(Sensor.TYPE_ACCELEROMETER)
    private val gyro: Sensor? = sensor(Sensor.TYPE_GYROSCOPE)
    private val mag: Sensor? = sensor(Sensor.TYPE_MAGNETIC_FIELD)
    private val sigMotion: Sensor? = sensor(Sensor.TYPE_SIGNIFICANT_MOTION)

    // Callbacks are delivered on this thread, never the caller's: reportOnce() blocks
    // on the sample latch from the IO dispatcher, so delivery must not need that thread.
    private var thread: HandlerThread? = null
    private var handler: Handler? = null

    // ---- significant-motion latch (written on the sensor thread, drained at SoH) ----
    private val motionEvents = AtomicInteger(0)
    private val lastMotionMs = AtomicLong(0L)
    @Volatile private var armed = false

    private val trigger = object : TriggerEventListener() {
        override fun onTrigger(event: TriggerEvent?) {
            motionEvents.incrementAndGet()
            lastMotionMs.set(System.currentTimeMillis())
            armed = false                 // a trigger sensor fires ONCE — re-arm it
            Log.i(TAG, "significant motion")
            rearm()
        }
    }

    private fun sensor(type: Int): Sensor? = runCatching { sm?.getDefaultSensor(type) }.getOrNull()

    /** Start the sensor-callback thread and arm the significant-motion trigger.
     *  Safe to call when the device has no IMU at all — everything degrades to a
     *  status string on the next heartbeat. */
    fun start() {
        if (sm == null) return
        runCatching {
            val t = HandlerThread("imu-probe").apply { start() }
            thread = t
            handler = Handler(t.looper)
        }.onFailure { Log.w(TAG, "imu thread start failed: ${it.message}") }
        rearm()
    }

    fun stop() {
        runCatching { if (armed) sm?.cancelTriggerSensor(trigger, sigMotion) }
        armed = false
        runCatching { thread?.quitSafely() }
        thread = null
        handler = null
    }

    private fun rearm() {
        val s = sigMotion ?: return
        val m = sm ?: return
        runCatching {
            if (!armed) armed = m.requestTriggerSensor(trigger, s)
        }.onFailure { Log.w(TAG, "significant-motion arm failed: ${it.message}") }
    }

    /**
     * Take a one-shot IMU sample and drain the significant-motion latch. Blocks the
     * calling thread for at most [SAMPLE_WINDOW_MS]; call it from the SoH loop's IO
     * thread, exactly like the location last-known reads.
     *
     * Returns the `imu*` fields to merge into the heartbeat — never throws, and
     * always returns at least `imuStatus`.
     */
    fun sampleAndDrain(): Map<String, Any?> {
        val out = LinkedHashMap<String, Any?>()

        out["imuSensors"] = listOfNotNull(
            accel?.let { "accel" }, gyro?.let { "gyro" },
            mag?.let { "mag" }, sigMotion?.let { "sigmotion" },
        ).joinToString(",").ifEmpty { "none" }

        // Drain the between-heartbeat latch FIRST — it is valid even when the
        // one-shot sample fails, and it is the field that catches a disturbance the
        // snapshot structurally cannot see.
        val events = motionEvents.getAndSet(0)
        out["imuMotionEvents"] = events
        lastMotionMs.get().takeIf { it > 0L }?.let {
            out["imuLastMotionAgeS"] = ((System.currentTimeMillis() - it) / 1000L).coerceAtLeast(0)
        }
        if (sigMotion == null) out["imuMotionWatch"] = "unsupported"
        else if (!armed) out["imuMotionWatch"] = "disarmed"

        runCatching { collect(out) }.onFailure {
            out["imuStatus"] = "err-sample"
            out["imuError"] = it.message ?: it.javaClass.simpleName
        }
        return out
    }

    /** Register accel (+ gyro), gather a short burst, unregister, reduce to fields. */
    private fun collect(out: MutableMap<String, Any?>) {
        val m = sm
        val a = accel
        if (m == null || a == null) {
            out["imuStatus"] = if (m == null) "err-no-sensor-service" else "no-accel"
            return
        }
        val h = handler
        if (h == null) {
            out["imuStatus"] = "err-no-thread"
            return
        }

        val ax = ArrayList<FloatArray>(SAMPLE_TARGET)
        var gyroMaxDps = -1.0
        val done = CountDownLatch(1)

        val listener = object : SensorEventListener {
            override fun onAccuracyChanged(s: Sensor?, accuracy: Int) {}
            override fun onSensorChanged(e: SensorEvent?) {
                val v = e?.values ?: return
                when (e.sensor?.type) {
                    Sensor.TYPE_ACCELEROMETER -> {
                        if (v.size >= 3) {
                            synchronized(ax) {
                                if (ax.size < SAMPLE_TARGET) ax.add(floatArrayOf(v[0], v[1], v[2]))
                                if (ax.size >= SAMPLE_TARGET) done.countDown()
                            }
                        }
                    }
                    Sensor.TYPE_GYROSCOPE -> {
                        if (v.size >= 3) {
                            // rad/s -> deg/s; keep the worst rotation seen in the window.
                            val dps = Math.toDegrees(mag3(v[0], v[1], v[2]).toDouble())
                            if (dps > gyroMaxDps) gyroMaxDps = dps
                        }
                    }
                }
            }
        }

        try {
            val okA = m.registerListener(listener, a, SensorManager.SENSOR_DELAY_UI, h)
            if (!okA) { out["imuStatus"] = "err-register"; return }
            gyro?.let { runCatching { m.registerListener(listener, it, SensorManager.SENSOR_DELAY_UI, h) } }
            val got = done.await(SAMPLE_WINDOW_MS, TimeUnit.MILLISECONDS)
            val samples = synchronized(ax) { ax.toList() }
            if (samples.isEmpty()) {
                // Registered fine but the sensor never delivered inside the window.
                out["imuStatus"] = if (got) "err-empty" else "err-timeout"
                return
            }
            reduce(samples, gyroMaxDps, out)
        } finally {
            runCatching { m.unregisterListener(listener) }
        }
    }

    /** Reduce the burst to the reported fields. Mean vector = resting attitude;
     *  spread across the burst = is it being handled right now. */
    private fun reduce(samples: List<FloatArray>, gyroMaxDps: Double, out: MutableMap<String, Any?>) {
        var sx = 0.0; var sy = 0.0; var sz = 0.0
        var magMin = Double.MAX_VALUE; var magMax = 0.0
        for (s in samples) {
            sx += s[0]; sy += s[1]; sz += s[2]
            val mg = mag3(s[0], s[1], s[2]).toDouble()
            if (mg < magMin) magMin = mg
            if (mg > magMax) magMax = mg
        }
        val n = samples.size
        val mx = sx / n; val my = sy / n; val mz = sz / n
        val meanMag = sqrt(mx * mx + my * my + mz * mz)

        out["imuStatus"] = "ok"
        out["imuAccelMagG"] = round2(meanMag / SensorManager.GRAVITY_EARTH)
        out["imuSamples"] = n

        if (meanMag > 0.5) {
            // Angle between the device's +Z axis (screen normal) and gravity:
            // 0° = flat face-up, 90° = on edge / upright, 180° = flat face-down.
            val tilt = Math.toDegrees(acos((mz / meanMag).coerceIn(-1.0, 1.0)))
            out["imuTiltDeg"] = round1(tilt)
            out["imuOrientation"] = orientation(mx, my, mz, meanMag)
        } else {
            out["imuOrientation"] = "freefall?"    // no gravity vector to speak of
        }

        if (gyroMaxDps >= 0) out["imuGyroMagDps"] = round1(gyroMaxDps)

        // "Moving" = the gravity magnitude wobbled across the burst, or the gyro saw
        // real rotation. A phone at rest reads a rock-steady 1 g and ~0 °/s.
        val wobbleG = if (magMax > 0) (magMax - magMin) / SensorManager.GRAVITY_EARTH else 0.0
        out["imuAccelWobbleG"] = round2(wobbleG)
        out["imuMoving"] =
            wobbleG > MOVING_WOBBLE_G ||
            abs(meanMag / SensorManager.GRAVITY_EARTH - 1.0) > MOVING_WOBBLE_G ||
            (gyroMaxDps >= 0 && gyroMaxDps > MOVING_GYRO_DPS)
    }

    /** Coarse resting attitude. Dominant axis of the mean gravity vector, with a
     *  deadband so a phone propped at an angle reads "tilted" instead of flapping
     *  between two labels on every heartbeat. */
    private fun orientation(x: Double, y: Double, z: Double, magnitude: Double): String {
        val nx = x / magnitude; val ny = y / magnitude; val nz = z / magnitude
        val dominant = DOMINANT_AXIS_COS      // ~26° off-axis
        return when {
            nz >= dominant -> "face-up"
            nz <= -dominant -> "face-down"
            ny >= dominant -> "upright"        // standing on its bottom edge
            ny <= -dominant -> "inverted"      // standing on its top edge
            nx >= dominant -> "landscape-left"
            nx <= -dominant -> "landscape-right"
            else -> "tilted"
        }
    }

    private fun mag3(x: Float, y: Float, z: Float): Float =
        sqrt((x * x + y * y + z * z).toDouble()).toFloat()

    private fun round1(v: Double): Double = Math.round(v * 10.0) / 10.0
    private fun round2(v: Double): Double = Math.round(v * 100.0) / 100.0

    companion object {
        private const val TAG = "ImuProbe"

        /** Accelerometer samples to gather per heartbeat. SENSOR_DELAY_UI is ~60 ms,
         *  so this is a ~0.3 s burst — long enough to see handling wobble, short
         *  enough that the sensor is off again well inside one heartbeat. */
        private const val SAMPLE_TARGET = 5

        /** Hard cap on how long the SoH thread will wait for that burst. */
        private const val SAMPLE_WINDOW_MS = 600L

        /** Motion thresholds. Deliberately loose: this answers "is someone handling
         *  it", not "is it perfectly still" — sensor noise on a resting phone is
         *  well under 0.02 g / 1 °/s. */
        private const val MOVING_WOBBLE_G = 0.08
        private const val MOVING_GYRO_DPS = 3.0

        /** cos(~26°) — an axis must dominate by this much to name the orientation. */
        private const val DOMINANT_AXIS_COS = 0.9
    }
}
