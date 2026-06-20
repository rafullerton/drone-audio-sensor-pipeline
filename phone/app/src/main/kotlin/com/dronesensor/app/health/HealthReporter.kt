package com.dronesensor.app.health

import android.content.Context
import com.dronesensor.app.audio.AudioFrameProducer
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
    private val iotHub: IotHubManager,
    private val locationProvider: LocationProvider?,
    private val intervalMs: Long,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var job: Job? = null
    private val sohUploader = SohUploader(context)

    fun start() {
        if (job?.isActive == true) return
        job = scope.launch {
            while (isActive) {
                val m = uploader.metrics.value
                val location = locationProvider?.state?.value
                val json = DeviceHealthSnapshot.captureJson(
                    context = context,
                    deviceId = DeviceIdentity.get(context).deviceId,
                    droppedFrames = producer.droppedFrames.value,
                    reconnectCount = m.reconnects,
                    framesSent = m.framesSent,
                    lastSequence = m.lastAckedSequence,
                    microphoneActive = producer.isActive.value,
                    location = location,
                )
                iotHub.sendTelemetry(json)
                // Also persist the SoH subset to twin REPORTED properties so
                // last-known health survives without telemetry routing and the
                // admin can read battery/temp/RSSI straight off the twin.
                val reportedSoh = DeviceHealthSnapshot.reportedSoh(context, location)
                iotHub.reportTwin(reportedSoh)
                // Transport-neutral SIGNED SoH (the IoT-replacement path). Runs
                // alongside the IoT path during transition; best-effort, never
                // throws. Becomes the sole SoH channel once /v1/soh is live and
                // the IoT calls above are removed at cutover.
                sohUploader.post(reportedSoh, System.currentTimeMillis(), location)
                delay(intervalMs)
            }
        }
    }

    fun stop() {
        job?.cancel()
        job = null
    }
}
