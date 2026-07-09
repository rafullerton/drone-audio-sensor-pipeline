package com.stillhouse.sensor.net

import android.content.Context
import android.util.Log
import com.stillhouse.sensor.StillhouseConfig
import com.stillhouse.sensor.config.AppConfig
import com.stillhouse.sensor.event.EventMessage
import com.stillhouse.sensor.identity.DeviceIdentity
import com.stillhouse.sensor.location.GeoPoint
import com.stillhouse.sensor.net.TlsClients
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject

/**
 * Signs and POSTs a detection message to `/v1/detections`. Uses the same Barrel
 * Proof ES256 JWS the burst/SoH paths use (schema "detection"), so the cloud
 * verifies identity + integrity the same way. Small payload (hundreds of bytes)
 * so it goes through even on a poor link — which is why detection messages take
 * priority over the fat audio bursts.
 *
 * Returns true on 2xx. The queue decides retry/spill; this just sends one.
 */
class DetectionSender(private val context: Context) {

    fun send(msg: EventMessage, location: GeoPoint?): Boolean {
        val url = StillhouseConfig.detectionUrl(context) ?: return false
        if (!url.startsWith("https://", ignoreCase = true)) {
            Log.e(TAG, "refusing detection upload: URL must be https"); return false
        }
        return try {
            val identity = DeviceIdentity.get(context)
            val payload = msg.toJson().apply {
                put("device_id", identity.deviceId)
                if (location != null) {
                    put("latitude", location.latitude)
                    put("longitude", location.longitude)
                    put("altitude", location.altitude)
                }
            }
            val header = protectedHeader(identity.kid())
            val jws = identity.signJws(header, payload.toString().toByteArray(Charsets.UTF_8))
            val request = Request.Builder()
                .url(url)
                .post(jws.toByteArray(Charsets.US_ASCII).toRequestBody(JOSE))
                .apply {
                    AppConfig.get(context).ingestToken.takeIf { it.isNotBlank() }
                        ?.let { header("Authorization", "Bearer $it") }
                }
                .build()
            TlsClients.forHost(url).newCall(request).execute().use { it.isSuccessful }
        } catch (t: Throwable) {
            Log.w(TAG, "detection send failed: ${t.message}"); false
        }
    }

    private fun protectedHeader(kid: String): String = JSONObject()
        .put("alg", "ES256").put("typ", "device-jws").put("kid", kid).put("schema", SCHEMA).toString()

    companion object {
        private const val TAG = "DetectionSender"
        private const val SCHEMA = "detection"
        private val JOSE = "application/jose".toMediaType()
    }
}
