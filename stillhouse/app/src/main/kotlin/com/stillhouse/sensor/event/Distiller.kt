package com.stillhouse.sensor.event

import android.util.Log
import com.stillhouse.sensor.StillhouseConfig
import com.stillhouse.sensor.detect.DetectionResult

/**
 * The event state machine — the still where a stream of per-window detector
 * verdicts is distilled into discrete drone *events* and the messages/audio each
 * event should send.
 *
 * ```
 *  ARMED ──fire──▶ EVENT ──(no fire for POSTROLL_S)──▶ ARMED
 *    │               │
 *    │               ├─ on entry:  DETECTION message  + request audio from
 *    │               │             (firstDetection − PREROLL_S)
 *    │               ├─ every STILL_ACTIVE_MS while active: STILL_ACTIVE message
 *    │               │   ("is it still seeing the drone?")
 *    │               └─ on exit:   CLEARED message + finalize audio through
 *    │                             (lastDetection + POSTROLL_S)
 * ```
 *
 * The single POSTROLL_S constant does double duty: it's both the silence that
 * declares an event over AND the 60 s audio tail after the last detection.
 * Message emission is via the [Sink] so the service can route DETECTION/
 * STILL_ACTIVE/CLEARED to the priority lane and AudioRequest to the (lower
 * priority, spoolable) audio lane.
 *
 * Not thread-safe by itself: [onResult] and [tick] are called from the single
 * detector-harness dispatcher; the service serializes them.
 */
class Distiller(
    private val sink: Sink,
    private val now: () -> Long,
) {
    enum class Phase { ARMED, EVENT }

    interface Sink {
        /** A management-plane message (priority lane, preempts audio). */
        fun onMessage(msg: EventMessage)
        /** Request event audio for [fromMs, toMs] be queued for upload (audio lane). */
        fun onAudioRequest(eventId: String, fromMs: Long, toMs: Long)
    }

    var phase = Phase.ARMED; private set

    private var eventId: String = ""
    private var firstDetectionMs = 0L
    private var lastDetectionMs = 0L
    private var lastStillActiveMs = 0L
    private var peakCorrelation = 0f
    private var hitsSinceLastMsg = 0
    private var audioUploadedThroughMs = 0L   // high-water of requested audio for this event

    /** Feed one detector verdict. */
    fun onResult(r: DetectionResult) {
        if (r.fired) {
            if (phase == Phase.ARMED) beginEvent(r) else continueEvent(r)
        }
        // Non-firing windows during an event do nothing except let the tick()
        // clock decide when POSTROLL_S of silence has elapsed.
    }

    /**
     * Time-driven housekeeping — call on the detector cadence (or a timer). Emits
     * the periodic STILL_ACTIVE and closes the event after POSTROLL_S of silence.
     */
    fun tick() {
        if (phase != Phase.EVENT) return
        val t = now()
        if (t - lastStillActiveMs >= StillhouseConfig.STILL_ACTIVE_MS) {
            emitStillActive(t)
        }
        val postrollMs = StillhouseConfig.POSTROLL_S * 1000L
        if (t - lastDetectionMs >= postrollMs) {
            endEvent()
        } else {
            // Keep the requested audio tail growing to (lastDetection + postroll)
            // as the event continues, so the uploader always has the latest bound.
            requestAudioThrough(lastDetectionMs + postrollMs)
        }
    }

    private fun beginEvent(r: DetectionResult) {
        phase = Phase.EVENT
        eventId = "evt-" + java.util.UUID.randomUUID().toString().take(12)
        firstDetectionMs = r.windowEndMs
        lastDetectionMs = r.windowEndMs
        lastStillActiveMs = now()
        peakCorrelation = r.correlation
        hitsSinceLastMsg = 1
        audioUploadedThroughMs = 0L
        Log.i(TAG, "EVENT start $eventId corr=${r.correlation} prob=${r.probTp}")

        sink.onMessage(EventMessage.detection(eventId, r))
        // Pre-roll: request from 60 s before the first detection.
        val fromMs = firstDetectionMs - StillhouseConfig.PREROLL_S * 1000L
        val throughMs = lastDetectionMs + StillhouseConfig.POSTROLL_S * 1000L
        sink.onAudioRequest(eventId, fromMs, throughMs)
        audioUploadedThroughMs = throughMs
    }

    private fun continueEvent(r: DetectionResult) {
        lastDetectionMs = r.windowEndMs
        peakCorrelation = maxOf(peakCorrelation, r.correlation)
        hitsSinceLastMsg++
    }

    private fun emitStillActive(t: Long) {
        sink.onMessage(
            EventMessage.stillActive(eventId, peakCorrelation, hitsSinceLastMsg, firstDetectionMs, lastDetectionMs)
        )
        lastStillActiveMs = t
        hitsSinceLastMsg = 0
        peakCorrelation = 0f   // peak is per-interval for the "still seeing it" update
    }

    private fun requestAudioThrough(throughMs: Long) {
        if (throughMs > audioUploadedThroughMs) {
            // Extend only the tail (uploader dedups overlapping ranges by ts).
            sink.onAudioRequest(eventId, audioUploadedThroughMs, throughMs)
            audioUploadedThroughMs = throughMs
        }
    }

    private fun endEvent() {
        val throughMs = lastDetectionMs + StillhouseConfig.POSTROLL_S * 1000L
        requestAudioThrough(throughMs)
        sink.onMessage(EventMessage.cleared(eventId, firstDetectionMs, lastDetectionMs))
        Log.i(TAG, "EVENT end $eventId dur=${(lastDetectionMs - firstDetectionMs) / 1000}s")
        phase = Phase.ARMED
    }

    companion object { private const val TAG = "Distiller" }
}
