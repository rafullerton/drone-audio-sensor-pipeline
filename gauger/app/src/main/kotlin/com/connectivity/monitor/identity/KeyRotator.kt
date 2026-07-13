// GENERATED COPY of phone/.../identity/KeyRotator.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.identity

import android.content.Context
import android.util.Log
import com.connectivity.monitor.config.AppConfig
import com.connectivity.monitor.net.TlsClients
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.UUID

/**
 * Self-rolling Barrel Proof key (Bonded side of rotation).
 *
 * Periodically learns this device's `key_expires_at` from Rickhouse
 * (`/v1/enrollment/status`, signed by the current key), and when within
 * [LEAD_MS] of expiry rolls the key: generate a new Keystore key, send the new
 * public key **signed by the current key** to `/v1/enrollment/rotate`, wait for
 * the Azure-signed ACK, and only then switch the active key to the new one
 * (DeviceIdentity.commitRotation). On any failure the new key is discarded and
 * the current key keeps working — rotation never interrupts signing.
 *
 * Endpoints derive from the configured ingest URL (`…/v1/bursts` ->
 * `…/v1/enrollment/{status,rotate}`); the relay forwards them opaquely.
 */
class KeyRotator(
    private val context: Context,
    /** Fired when the server persistently reports this device's key is unknown
     *  (admin deprovisioned it) so the owner can reset + re-enroll. */
    private val onDeprovisioned: (() -> Unit)? = null,
) {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val config = AppConfig.get(context)
    private val identity = DeviceIdentity.get(context)
    private var job: Job? = null
    @Volatile private var keyExpiresAtMs: Long = 0L  // 0 = unknown
    private var unknownKidMisses = 0
    private var deprovisionFired = false

    fun start() {
        if (job?.isActive == true) return
        job = scope.launch {
            while (isActive) {
                runCatching { tick() }.onFailure { Log.w(TAG, "rotator tick failed: ${it.message}") }
                delay(CHECK_INTERVAL_MS)
            }
        }
    }

    fun stop() {
        job?.cancel(); job = null
    }

    private fun tick() {
        val base = enrollmentBase() ?: return
        learnExpiry(base)  // refresh each tick (cheap; also picks up server-side changes)
        val now = System.currentTimeMillis()
        if (keyExpiresAtMs != 0L && now >= keyExpiresAtMs - LEAD_MS) rotate(base)
    }

    private fun enrollmentBase(): String? {
        val u = config.ingestUrl
        if (!u.startsWith("https://", ignoreCase = true)) return null
        return u.replace(Regex("/v1/bursts/?$"), "/v1/enrollment")
    }

    private fun learnExpiry(base: String) {
        val payload = JSONObject()
            .put("device_id", identity.deviceId)
            .put("public_key_jwk", DeviceJws.publicKeyJwk(identity.activePublicKey()))
        val header = JSONObject().put("alg", "ES256").put("typ", "status").put("kid", identity.kid())
        val jws = Es256Jws.signCompact(header.toString(), payload.toString().toByteArray(),
            identity::signSha256Der)
        val req = Request.Builder().url("$base/status")
            .post(jws.toByteArray(Charsets.US_ASCII).toRequestBody(JOSE))
            .apply { config.ingestToken.takeIf { it.isNotBlank() }?.let { header("Authorization", "Bearer $it") } }
            .build()
        val ack = TlsClients.forHost("$base/status").newCall(req).execute().use { r ->
            when {
                // Healthy response (active or pending) — clear the deprovision
                // tracker so a LATER deprovision can fire again.
                r.isSuccessful -> { unknownKidMisses = 0; deprovisionFired = false; r.body?.string() }
                // A 400/404 from /status means the server doesn't know this kid —
                // i.e. the device was deprovisioned. Debounce, then hand off to the
                // owner to reset + re-enroll (fires once until re-enrolled).
                r.code == 400 || r.code == 404 -> {
                    if (!deprovisionFired && ++unknownKidMisses >= DEPROVISION_MISSES) {
                        deprovisionFired = true
                        Log.w(TAG, "status HTTP ${r.code} x$unknownKidMisses — device deprovisioned; re-enrolling")
                        onDeprovisioned?.invoke()
                    }
                    null
                }
                else -> { Log.w(TAG, "$base/status -> HTTP ${r.code}"); null }
            }
        } ?: return
        val p = payloadOf(ack)
        // Adopt a server-assigned device id if it differs (e.g. just after an admin
        // approved this phone) so the displayed/reported name stays correct. Site is
        // server-authoritative (derived from the device-id codeword) — not stored here.
        val assignedId = p.optString("device_id").orEmpty()
        if (assignedId.isNotBlank() && assignedId != identity.deviceId) {
            identity.overrideDeviceId(assignedId)
            Log.i(TAG, "adopted assigned device id=$assignedId")
        }
        val exp = p.optLong("key_expires_at", 0L)
        if (exp > 0) {
            keyExpiresAtMs = exp * 1000
            Log.i(TAG, "key expires in ${(keyExpiresAtMs - System.currentTimeMillis()) / 1000}s")
        }
    }

    private fun rotate(base: String) {
        val newAlias = identity.beginRotation()
        try {
            val newJwk = DeviceJws.publicKeyJwk(identity.publicKeyOf(newAlias))
            val payload = JSONObject()
                .put("device_id", identity.deviceId)
                .put("new_public_key_jwk", newJwk)
                .put("requested_ttl_s", REQUEST_TTL_S)
                .put("nonce", UUID.randomUUID().toString())
            // Continuity: the rotate request is signed by the CURRENT (old) key.
            val header = JSONObject().put("alg", "ES256").put("typ", "rotate").put("kid", identity.kid())
            val jws = Es256Jws.signCompact(header.toString(), payload.toString().toByteArray(),
                identity::signSha256Der)
            val ack = post("$base/rotate", jws)
            if (ack == null) { identity.abortRotation(newAlias); return }
            val p = payloadOf(ack)
            if (p.optString("status") != "rotated") { identity.abortRotation(newAlias); return }
            identity.commitRotation(newAlias)  // switch to the new key (+ delete old)
            keyExpiresAtMs = p.optLong("key_expires_at", 0L) * 1000
            Log.i(TAG, "rotated: new kid=${identity.kid().take(12)}… expires in " +
                "${(keyExpiresAtMs - System.currentTimeMillis()) / 1000}s")
        } catch (t: Throwable) {
            Log.w(TAG, "rotate failed (keeping current key): ${t.message}")
            identity.abortRotation(newAlias)
        }
    }

    private fun post(url: String, jws: String): String? {
        val req = Request.Builder().url(url)
            .post(jws.toByteArray(Charsets.US_ASCII).toRequestBody(JOSE))
            .apply {
                config.ingestToken.takeIf { it.isNotBlank() }?.let { header("Authorization", "Bearer $it") }
            }
            .build()
        TlsClients.forHost(url).newCall(req).execute().use { r ->
            if (!r.isSuccessful) { Log.w(TAG, "$url -> HTTP ${r.code}"); return null }
            return r.body?.string()
        }
    }

    private fun payloadOf(compactJws: String): JSONObject =
        JSONObject(Es256Jws.b64UrlDecode(compactJws.split(".")[1]).decodeToString())

    companion object {
        private const val TAG = "KeyRotator"
        private const val CHECK_INTERVAL_MS = 120_000L   // check every 2 min
        private const val LEAD_MS = 3_600_000L           // roll 1 h before expiry
        private const val REQUEST_TTL_S = 7200           // request a 2 h key (server clamps)
        private const val DEPROVISION_MISSES = 2         // consecutive unknown-kid /status before re-enroll
        private val JOSE = "application/jose".toMediaType()
    }
}
