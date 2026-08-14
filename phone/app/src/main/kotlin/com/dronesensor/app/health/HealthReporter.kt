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
    // Bonded 4.5: magnetometer PLUMBING health (status, rate, batch window, FIFO).
    // The per-frame quality numbers ride the frame manifest, but those vanish when
    // no frames flow — which is exactly when you need to know why. This stays in the
    // heartbeat so a stopped or unsupported sensor is still visible.
    private val magSoh: () -> Map<String, Any?> = { emptyMap() },
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var job: Job? = null
    private val sohUploader = SohUploader(context)
    // Bonded 4.5: the IMU MOVED OUT of this heartbeat. It is now sampled at the 5 s
    // audio-burst cadence and rides in the magnetometer frame's manifest, so both
    // arrive at the DATA frequency instead of waiting up to 60 s here.
    // The probe must have exactly ONE owner, because sampleAndDrain() DRAINS the
    // significant-motion latch — two callers would race and each see only a
    // fraction of the events. AudioCaptureService owns it now.

    fun start() {
        if (job?.isActive == true) return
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
                ) + edgeSoh() + magSoh()   // edge/GANON block (empty if raw-only) + mag plumbing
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
            ) + edgeSoh() + magSoh()
            runCatching { sohUploader.post(reportedSoh, System.currentTimeMillis(), location) }
        }
    }

    fun stop() {
        job?.cancel()
        job = null
    }
}
