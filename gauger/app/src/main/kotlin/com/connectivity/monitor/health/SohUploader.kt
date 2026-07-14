// GENERATED COPY of phone/.../health/SohUploader.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.health

import android.content.Context
import android.util.Log
import com.connectivity.monitor.config.AppConfig
import com.connectivity.monitor.identity.DeviceIdentity
import com.connectivity.monitor.identity.DeviceJws
import com.connectivity.monitor.location.GeoPoint
import com.connectivity.monitor.net.TlsClients
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody

/**
 * Signed SoH uplink (management plane, transport-neutral). Replaces the IoT-Hub
 * twin/telemetry path: every 60-second SoH report is signed with the device's
 * Keystore key (ES256 JWS) and POSTed over HTTPS to `/v1/soh` off the same base
 * URL as audio, so a single comm reaches Azure whether direct or via a relay.
 *
 * The endpoint is derived from the configured ingest URL (`…/v1/bursts` ->
 * `…/v1/soh`); the per-host TLS policy is the shared [TlsClients]. Best-effort:
 * a failure is logged and never throws (SoH must not crash the reporter); during
 * transition this runs alongside the IoT path, which stays authoritative until
 * the Azure `/v1/soh` endpoint is live.
 */
class SohUploader(private val context: Context) {

    private val config = AppConfig.get(context)

    /** Sign [soh] and POST it. Returns true on a 2xx, false otherwise. */
    fun post(soh: Map<String, Any?>, capturedMs: Long, location: GeoPoint?): Boolean {
        val url = sohUrl() ?: return false
        if (!url.startsWith("https://", ignoreCase = true)) {
            Log.e(TAG, "refusing SoH upload: URL must be https")
            return false
        }
        return try {
            val identity = DeviceIdentity.get(context)
            val merged = if (location == null) soh else soh + mapOf(
                "latitude" to location.latitude,
                "longitude" to location.longitude,
                "altitude" to location.altitude,
            )
            val manifest = DeviceJws.sohManifest(identity.deviceId, capturedMs, merged)
            val header = DeviceJws.protectedHeader(identity.kid(), DeviceJws.SCHEMA_SOH)
            val jws = identity.signJws(header, manifest.toByteArray(Charsets.UTF_8))

            val request = Request.Builder()
                .url(url)
                .post(jws.toByteArray(Charsets.US_ASCII).toRequestBody(JOSE))
                .apply {
                    config.ingestToken.takeIf { it.isNotBlank() }
                        ?.let { header("Authorization", "Bearer $it") }
                }
                .build()
            TlsClients.forHost(url).newCall(request).execute().use { it.isSuccessful }
        } catch (t: Throwable) {
            Log.w(TAG, "SoH upload failed: ${t.message}")
            false
        }
    }

    /** `…/v1/bursts` -> `…/v1/soh`; null if no ingest URL is configured. */
    private fun sohUrl(): String? {
        val ingest = config.ingestUrl
        if (ingest.isBlank()) return null
        return ingest.replace(Regex("/v1/bursts/?$"), "/v1/soh")
    }

    companion object {
        private const val TAG = "SohUploader"
        private val JOSE = "application/jose".toMediaType()
    }
}
