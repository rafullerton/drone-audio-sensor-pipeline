package com.stillhouse.sensor.net

import android.content.Context
import android.util.Log
import com.stillhouse.sensor.config.AppConfig
import com.stillhouse.sensor.identity.DeviceIdentity
import com.stillhouse.sensor.identity.DeviceJws
import com.stillhouse.sensor.net.TlsClients
import okhttp3.Headers.Companion.toHeaders
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.util.UUID

/**
 * Sends one event-audio burst to **`/v1/segments`** — the pre-vetted audio path
 * that BYPASSES the cloud detector, Specter, resampler, and voice gate (this
 * audio was already detected on-device; re-running the cascade would waste
 * compute and could double-fire TAK). Same signed contract as `/v1/bursts`
 * (Barrel Proof JWS binding the FLAC via audio_sha256, x-* headers), so the
 * archiver stores it verbatim — it just lands on the archiver-only ring. The
 * difference from Bonded: only fires during an event, and to /v1/segments.
 */
class AudioBurstSender(private val context: Context) {

    private val bootId = UUID.randomUUID().toString()

    /** `…/v1/bursts` -> `…/v1/segments` (the cascade-bypass audio endpoint). */
    private fun segmentUrl(ingestUrl: String): String =
        ingestUrl.replace(Regex("/v1/bursts/?$"), "/v1/segments")

    data class Burst(
        val flac: ByteArray, val sequence: Long, val capturedMs: Long,
        val sampleRate: Int, val durationMs: Int, val codec: String,
        val lat: Double?, val lon: Double?, val alt: Double?,
    )

    fun send(b: Burst): Boolean {
        val ingest = AppConfig.get(context).ingestUrl
        if (!ingest.startsWith("https://", ignoreCase = true)) {
            Log.e(TAG, "refusing burst upload: ingestUrl must be https"); return false
        }
        val url = segmentUrl(ingest)
        return try {
            val identity = DeviceIdentity.get(context)
            val manifest = DeviceJws.burstManifest(
                deviceId = identity.deviceId,
                messageId = UUID.randomUUID().toString(),
                bootId = bootId,
                sequence = b.sequence,
                capturedMs = b.capturedMs,
                sampleRate = b.sampleRate,
                durationMs = b.durationMs,
                codec = b.codec,
                latitude = b.lat, longitude = b.lon, altitude = b.alt,
                audioSha256 = DeviceJws.sha256B64Url(b.flac),
            )
            val header = DeviceJws.protectedHeader(identity.kid(), DeviceJws.SCHEMA_BURST)
            val jws = identity.signJws(header, manifest.toByteArray(Charsets.UTF_8))
            val headers = buildMap {
                put("X-Device-JWS", jws)
                put("x-device-id", identity.deviceId)
                put("x-seq", b.sequence.toString())
                put("x-captured-ms", b.capturedMs.toString())
                put("x-sample-rate", b.sampleRate.toString())
                put("x-duration-ms", b.durationMs.toString())
                put("x-codec", b.codec)
                b.lat?.let { put("x-lat", it.toString()) }
                b.lon?.let { put("x-lon", it.toString()) }
                AppConfig.get(context).ingestToken.takeIf { it.isNotBlank() }?.let { put("Authorization", "Bearer $it") }
            }.toHeaders()
            val request = Request.Builder().url(url).headers(headers)
                .post(b.flac.toRequestBody(OCTET)).build()
            TlsClients.forHost(url).newCall(request).execute().use { it.isSuccessful }
        } catch (t: Throwable) {
            Log.w(TAG, "burst ${b.sequence} send failed: ${t.message}"); false
        }
    }

    companion object {
        private const val TAG = "AudioBurstSender"
        private val OCTET = "application/octet-stream".toMediaType()
    }
}
