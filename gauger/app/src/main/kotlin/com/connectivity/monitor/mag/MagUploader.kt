// GENERATED COPY of phone/.../mag/MagUploader.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.mag

import android.content.Context
import android.util.Log
import com.connectivity.monitor.config.AppConfig
import com.connectivity.monitor.identity.DeviceIdentity
import com.connectivity.monitor.identity.DeviceJws
import com.connectivity.monitor.net.TlsClients
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject

/**
 * Ships one [MagFrame] to `/v1/mag`, following the same contract as an audio burst:
 * the COMPRESSED BINARY rides as the raw HTTP body, and a signed manifest travels
 * in the `X-Device-JWS` header, bound to the body by `body_sha256` so neither can
 * be swapped under a valid signature.
 *
 * Deliberately NOT the SoH shape: at 50 Hz this is data-plane traffic, and putting
 * it in the JSON heartbeat would base64url-inflate it 33% inside the JWS (measured:
 * ~91 KB/minute of JSON-in-JWS vs ~11 KB for this frame).
 *
 * The manifest is built here rather than in `identity/DeviceJws.kt` on purpose:
 * that file is a GENERATED copy shared with Bonded, and Bonded 4.4 is already
 * OTA-armed — editing it would desync the armed binary from the repo for a field
 * Bonded does not send.
 */
class MagUploader(private val context: Context) {

    private val config = AppConfig.get(context)

    /** POST the frame. Returns true on 2xx. Never throws — capture must not die.
     *  Coordinates are passed as plain values rather than a platform type: Gauger
     *  holds an [android.location.Location], Bonded a GeoPoint from its continuous
     *  LocationProvider, and this file is shared verbatim between them. */
    fun post(frame: MagFrame, lat: Double? = null, lon: Double? = null,
             alt: Double? = null, extra: Map<String, Any?>? = null): Boolean {
        val url = magUrl() ?: return false
        if (!url.startsWith("https://", ignoreCase = true)) {
            Log.e(TAG, "refusing mag upload: URL must be https")
            return false
        }
        return try {
            val identity = DeviceIdentity.get(context)
            val manifest = manifest(identity.deviceId, frame, lat, lon, alt, extra)
            val header = DeviceJws.protectedHeader(identity.kid(), SCHEMA_MAG)
            val jws = identity.signJws(header, manifest.toByteArray(Charsets.UTF_8))

            val request = Request.Builder()
                .url(url)
                .header("X-Device-JWS", jws)
                .header("X-Device-Id", identity.deviceId)
                .header("X-Codec", frame.codec)
                .header("X-Sample-Rate", frame.rateHz.toString())
                .header("X-Duration-Ms", frame.durationMs.toString())
                .post(frame.body.toRequestBody(OCTET))
                .apply {
                    config.ingestToken.takeIf { it.isNotBlank() }
                        ?.let { header("Authorization", "Bearer $it") }
                }
                .build()
            TlsClients.forHost(url).newCall(request).execute().use { it.isSuccessful }
        } catch (t: Throwable) {
            Log.w(TAG, "mag upload failed: ${t.message}")
            false
        }
    }

    private fun manifest(deviceId: String, f: MagFrame,
                         lat: Double?, lon: Double?, alt: Double?,
                         extra: Map<String, Any?>?): String =
        JSONObject()
            .put("v", 1)
            .put("type", TYPE_MAG)
            .put("device_id", deviceId)
            .put("captured_ms", f.capturedMs)
            .put("sample_rate", f.rateHz)
            .put("duration_ms", f.durationMs)
            .put("samples", f.samples)   // PER AXIS; total int16 values = samples * 3
            .put("channels", 3)
            .put("scale", 0.01)          // uT per LSB
            .put("codec", f.codec)
            // How the axes sit in the decoded sample sequence:
            //   "planar"      -> all X, then all Y, then all Z   (mag-i16-flac)
            //   "interleaved" -> x,y,z,x,y,z...                  (mag-i16-gz)
            .put("layout", if (f.codec == MagCollector.CODEC_FLAC) "planar" else "interleaved")
            // The rate in the FLAC header, when an encoder refused the true rate.
            // `sample_rate` above is authoritative; this is here so a decode that
            // reads the header can be reconciled instead of looking wrong.
            .apply { if (f.declaredRate != f.rateHz) put("declared_rate", f.declaredRate) }
            // Capture health travels WITH the data, so a frame is self-describing
            // even after it is archived away from the SoH timeline.
            .put("observed_hz", (Math.round(f.observedHz * 10.0) / 10.0))
            .put("dropped_samples", f.droppedSamples)
            .put("batch_ms", f.batchLatencyMs)
            // Extra per-frame fields. Bonded rides its IMU snapshot here so both
            // arrive at the DATA cadence rather than waiting on the slower SoH; the
            // ingest copies the signed payload verbatim, so nothing downstream
            // changes to carry them.
            .apply { extra?.forEach { (k, v) -> if (v != null) put(k, v) } }
            .apply {
                if (lat != null) put("latitude", lat)
                if (lon != null) put("longitude", lon)
                if (alt != null) put("altitude", alt)
            }
            // NAME IS DELIBERATE. The ingest verifier binds a signed body by looking
            // up exactly `audio_sha256` (verify.py::verify) and does NOT inspect
            // `type`. Reusing the field name means the mag frame rides the EXISTING,
            // security-critical verify path with zero changes to it — the hash just
            // happens to cover magnetometer bytes rather than audio.
            .put("audio_sha256", DeviceJws.sha256B64Url(f.body))
            .toString()

    /** `…/v1/bursts` -> `…/v1/mag`; null if no ingest URL is configured. */
    private fun magUrl(): String? {
        val ingest = config.ingestUrl
        if (ingest.isBlank()) return null
        return ingest.replace(Regex("/v1/bursts/?$"), "/v1/mag")
    }

    companion object {
        private const val TAG = "MagUploader"
        const val SCHEMA_MAG = "mag_frame"
        private const val TYPE_MAG = "mag_frame"
        private val OCTET = "application/octet-stream".toMediaType()
    }
}
