package com.dronesensor.app.health

import android.content.Context
import com.dronesensor.app.audio.AudioFrameProducer
import com.dronesensor.app.audio.AudioWatchdog
import com.dronesensor.app.identity.DeviceIdentity
import com.dronesensor.app.iot.IotHubManager
import com.dronesensor.app.location.LocationProvider
import com.dronesensor.app.stream.AudioUploader
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Emits a SoH telemetry message to IoT Hub every [intervalMs] (default 60 s —
 * the cost-aware cadence). Independent of the audio data plane, so the
 * management dashboard keeps seeing a heartbeat even if uploads stall.
 */
class HealthReporter(
    private val context: Context,
    private val producer: AudioFrameProducer,
    private val uploader: AudioUploader,
    private val iotHub: IotHubManager?,
    private val locationProvider: LocationProvider?,
    private val intervalMs: Long,
    private val watchdog: AudioWatchdog? = null,
    // Bonded 4.0: extra SoH fields describing the on-device edge detector + its
    // GANON config (capture_mode, ganon backend/config/thresholds, phase, spool).
    // Default empty — a raw-only phone reports no edge block.
    private val edgeSoh: () -> Map<String, Any?> = { emptyMap() },
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var job: Job? = null
    private val sohUploader = SohUploader(context)
    // Bonded 4.4: IMU status ("is this phone still sitting how it was placed?").
    // Owned here, at the SoH-loop level, because the significant-motion latch has to
    // outlive any single report — see [ImuProbe].
    private val imu = ImuProbe(context)

    fun start() {
        if (job?.isActive == true) return
        imu.start()
        job = scope.launch {
            while (isActive) {
                val m = uploader.metrics.value
                val location = locationProvider?.state?.value
                val pendingCrash = CrashReporter.take(context)
                val json = DeviceHealthSnapshot.captureJson(
                    context = context,
                    deviceId = DeviceIdentity.get(context).deviceId,
                    droppedFrames = producer.droppedFrames.value,
                    reconnectCount = m.reconnects,
                    framesSent = m.framesSent,
                    lastSequence = m.lastAckedSequence,
                    microphoneActive = producer.isActive.value,
                    location = location,
                    pendingCrash = pendingCrash,
                )
                val reportedSoh = DeviceHealthSnapshot.reportedSoh(
                    context, location, pendingCrash,
                    captureActive = producer.isActive.value,
                    captureRestarts = watchdog?.restartCount?.value,
                    captureEscalations = watchdog?.escalationCount?.value,
                    captureRecycles = watchdog?.recycleCount?.value,
                    audioInput = producer.audioInput.value,
                ) + edgeSoh() +  // on-device edge/GANON-config block (empty if raw-only)
                    // One-shot IMU burst + drain of the between-heartbeat motion latch.
                    // Blocks this thread ≤0.6 s against a 60 s cadence (~1% duty).
                    (runCatching { imu.sampleAndDrain() }.getOrNull() ?: emptyMap())
                // IoT path (legacy) — wrapped so a flaky IoT connection can't kill
                // the loop before the signed SoH path runs. This decoupling is the
                // point of the cutover: the new path must not depend on IoT working.
                runCatching { iotHub?.sendTelemetry(json) }
                runCatching { iotHub?.reportTwin(reportedSoh) }
                // Transport-neutral SIGNED SoH (the IoT-replacement path) — POST a
                // device-signed SoH to /v1/soh. Becomes the sole SoH channel once
                // the IoT calls above are removed at cutover.
                sohUploader.post(reportedSoh, System.currentTimeMillis(), location)
                delay(intervalMs)
            }
        }
    }

    /** Post one signed SoH immediately, out-of-band from the [intervalMs] loop —
     *  used right after a forced GPS fix (`locate` command) so the fresh, accurate
     *  coord reaches the dashboard at once instead of waiting up to a full cycle. */
    fun reportNow() {
        scope.launch {
            val location = locationProvider?.state?.value
            val reportedSoh = DeviceHealthSnapshot.reportedSoh(
                context, location, CrashReporter.take(context),
                captureActive = producer.isActive.value,
                captureRestarts = watchdog?.restartCount?.value,
                captureEscalations = watchdog?.escalationCount?.value,
                captureRecycles = watchdog?.recycleCount?.value,
                audioInput = producer.audioInput.value,
            ) + edgeSoh() +
                (runCatching { imu.sampleAndDrain() }.getOrNull() ?: emptyMap())
            runCatching { sohUploader.post(reportedSoh, System.currentTimeMillis(), location) }
        }
    }

    fun stop() {
        job?.cancel()
        job = null
        runCatching { imu.stop() }
    }
}
