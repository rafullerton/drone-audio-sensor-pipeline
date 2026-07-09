package com.stillhouse.sensor.event

import com.stillhouse.sensor.StillhouseConfig
import com.stillhouse.sensor.detect.DetectionResult
import org.json.JSONObject

/**
 * The three edge detection-message kinds, on the priority lane. Each carries an
 * `event_id` so the cloud can stitch DETECTION -> STILL_ACTIVE... -> CLEARED into
 * one track and correlate it with the event audio that follows.
 *
 * Wire form is the JSON body of a signed JWS (schema "detection"); the signer
 * adds device_id/kid, so those aren't duplicated here. `validator` is the edge
 * label (Cask) so the cloud/admin/TAK can tell an on-phone detection apart from
 * the cloud Phantom/Specter validators.
 */
// abstract (not sealed): the upload queue rehydrates persisted messages as its
// own EventMessage subclass from another package, which a sealed hierarchy forbids.
abstract class EventMessage(val kind: String) {

    abstract fun toJson(): JSONObject

    /** First detection of an event — highest priority, fires TAK. */
    class Detection(
        val eventId: String, val capturedMs: Long,
        val correlation: Float, val probTp: Float, val freqBandHz: Float,
    ) : EventMessage("detection") {
        override fun toJson() = base(eventId, kind).apply {
            put("captured_ms", capturedMs)
            put("correlation", correlation.toDouble())
            put("prob_tp", probTp.toDouble())
            put("freq_band_hz", freqBandHz.toDouble())
        }
    }

    /** Periodic "is it still seeing the drone" update while an event is active. */
    class StillActive(
        val eventId: String, val peakCorrelation: Float, val hitsInInterval: Int,
        val firstDetectionMs: Long, val lastDetectionMs: Long,
    ) : EventMessage("still_active") {
        override fun toJson() = base(eventId, kind).apply {
            put("peak_correlation", peakCorrelation.toDouble())
            put("hits_in_interval", hitsInInterval)
            put("first_detection_ms", firstDetectionMs)
            put("last_detection_ms", lastDetectionMs)
        }
    }

    /** Event over (no detection for the post-roll silence). */
    class Cleared(
        val eventId: String, val firstDetectionMs: Long, val lastDetectionMs: Long,
    ) : EventMessage("cleared") {
        override fun toJson() = base(eventId, kind).apply {
            put("first_detection_ms", firstDetectionMs)
            put("last_detection_ms", lastDetectionMs)
            put("duration_s", (lastDetectionMs - firstDetectionMs) / 1000)
        }
    }

    companion object {
        private fun base(eventId: String, kind: String) = JSONObject()
            .put("v", 1)
            .put("type", "detection")
            .put("kind", kind)
            .put("event_id", eventId)
            .put("validator", StillhouseConfig.EDGE_VALIDATOR_NAME)

        fun detection(eventId: String, r: DetectionResult) =
            Detection(eventId, r.windowEndMs, r.correlation, r.probTp, r.freqBandHz)

        fun stillActive(eventId: String, peak: Float, hits: Int, firstMs: Long, lastMs: Long) =
            StillActive(eventId, peak, hits, firstMs, lastMs)

        fun cleared(eventId: String, firstMs: Long, lastMs: Long) =
            Cleared(eventId, firstMs, lastMs)
    }
}
