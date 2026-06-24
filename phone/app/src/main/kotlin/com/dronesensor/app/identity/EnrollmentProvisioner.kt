package com.dronesensor.app.identity

import android.content.Context
import android.content.RestrictionsManager
import android.util.Log
import com.dronesensor.app.config.AppConfig
import com.dronesensor.app.net.TlsClients
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Knox batch enrollment (Case 1) — the "first boot under Knox" path.
 *
 * Knox pushes the APK + a per-phone **OTP** via managed configuration; this reads
 * the OTP from [RestrictionsManager] (`enrollment_otp`), and if it's new:
 *   1. gets a fresh enrollment challenge,
 *   2. generates a brand-new Keystore key (DeviceIdentity.beginRotation),
 *   3. signs a register request WITH THAT NEW KEY (proof of possession) carrying
 *      {device_id, otp, challenge, public_key_jwk, kid},
 *   4. POSTs /v1/enrollment/register; on `active` (auto-accept) commits the new
 *      key as active, else aborts. The consumed OTP is recorded so it runs once.
 *
 * No attestation is sent (the server's R&D verifier is permissive). The same path
 * covers (re)provision / key loss: re-push an OTP and the phone regenerates.
 */
class EnrollmentProvisioner(private val context: Context) {

    private val config = AppConfig.get(context)
    private val identity = DeviceIdentity.get(context)

    /** Read the managed-config OTP and enroll if it's new. Safe to call repeatedly;
     * the guard prevents a concurrent double-enroll (the managed-config change event
     * and an explicit trigger can both fire) from racing on a single-use OTP. */
    fun maybeEnroll() {
        val otp = readOtp()
        if (otp.isNullOrBlank()) return
        if (otp == config.lastConsumedOtp) { Log.d(TAG, "OTP already consumed; skip"); return }
        if (!enrolling.compareAndSet(false, true)) { Log.d(TAG, "enroll in progress; skip"); return }
        try {
            runCatching { enroll(otp) }.onFailure { Log.w(TAG, "enroll failed: ${it.message}") }
        } finally {
            enrolling.set(false)
        }
    }

    private val enrolling = AtomicBoolean(false)

    private fun readOtp(): String? {
        val rm = context.getSystemService(Context.RESTRICTIONS_SERVICE) as? RestrictionsManager
            ?: return null
        return rm.applicationRestrictions?.getString("enrollment_otp")?.takeIf { it.isNotBlank() }
    }

    private fun enroll(otp: String) {
        val base = enrollmentBase() ?: return
        // 1. fresh challenge (plain JSON {challenge, expires_in})
        val challenge = postJson("$base/challenge", ByteArray(0))?.optString("challenge").orEmpty()
        if (challenge.isBlank()) { Log.w(TAG, "no challenge"); return }
        // 2. brand-new Keystore key for this enrollment
        val newAlias = identity.beginRotation()
        try {
            val newKid = identity.kidForAlias(newAlias)
            val payload = JSONObject()
                .put("v", 1)
                .put("otp", otp)
                .put("challenge", challenge)
                .put("kid", newKid)
                .put("public_key_jwk", DeviceJws.publicKeyJwk(identity.publicKeyOf(newAlias)))
            val header = JSONObject().put("alg", "ES256").put("typ", "enroll").put("kid", newKid)
            // 3. sign the register request WITH THE NEW KEY (proof of possession)
            val jws = Es256Jws.signCompact(header.toString(), payload.toString().toByteArray()) { d ->
                identity.signWith(newAlias, d)
            }
            val ack = postJose("$base/register", jws)
            val ackPayload = ack?.let { payloadOf(it) }
            val status = ackPayload?.optString("status")
            if (status == "active") {
                identity.commitRotation(newAlias)          // switch to the enrolled key
                config.lastConsumedOtp = otp
                val assignedId = ackPayload?.optString("device_id").orEmpty()
                if (assignedId.isNotBlank()) identity.overrideDeviceId(assignedId)
                val assignedSite = ackPayload?.optString("site").orEmpty()
                if (assignedSite.isNotBlank()) config.site = assignedSite
                Log.i(TAG, "ENROLLED: ${identity.deviceId} site=${config.site} active kid=${newKid.take(12)}…")
            } else {
                identity.abortRotation(newAlias)
                Log.w(TAG, "enroll not active (status=$status); kept current key")
            }
        } catch (t: Throwable) {
            identity.abortRotation(newAlias)
            Log.w(TAG, "enroll error (kept current key): ${t.message}")
        }
    }

    private fun enrollmentBase(): String? {
        val u = config.ingestUrl
        if (!u.startsWith("https://", ignoreCase = true)) return null
        return u.replace(Regex("/v1/bursts/?$"), "/v1/enrollment")
    }

    private fun postJson(url: String, body: ByteArray): JSONObject? {
        val req = Request.Builder().url(url).post(body.toRequestBody(JSON))
            .apply { config.ingestToken.takeIf { it.isNotBlank() }?.let { header("Authorization", "Bearer $it") } }
            .build()
        TlsClients.forHost(url).newCall(req).execute().use { r ->
            if (!r.isSuccessful) { Log.w(TAG, "$url -> HTTP ${r.code}"); return null }
            return r.body?.string()?.let { JSONObject(it) }
        }
    }

    private fun postJose(url: String, jws: String): String? {
        val req = Request.Builder().url(url)
            .post(jws.toByteArray(Charsets.US_ASCII).toRequestBody(JOSE))
            .apply { config.ingestToken.takeIf { it.isNotBlank() }?.let { header("Authorization", "Bearer $it") } }
            .build()
        TlsClients.forHost(url).newCall(req).execute().use { r ->
            // register returns 200 (active) or 202 (pending); both carry the signed body.
            if (r.code !in 200..299) { Log.w(TAG, "$url -> HTTP ${r.code}"); return null }
            return r.body?.string()
        }
    }

    private fun payloadOf(compactJws: String): JSONObject =
        JSONObject(Es256Jws.b64UrlDecode(compactJws.split(".")[1]).decodeToString())

    companion object {
        private const val TAG = "EnrollProvisioner"
        private val JSON = "application/json".toMediaType()
        private val JOSE = "application/jose".toMediaType()
    }
}
