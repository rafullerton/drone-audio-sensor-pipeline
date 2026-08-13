// GENERATED COPY of phone/.../identity/EnrollmentProvisioner.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.identity

import android.content.Context
import android.content.RestrictionsManager
import android.os.Build
import android.util.Log
import com.connectivity.monitor.BuildConfig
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

    /** Enroll if there is a new OTP, or if this phone has never enrolled (field device).
     *
     * Knox batch (Case 1): OTP is in managed config → auto-accept.
     * Field device (Case 2): no OTP → sends otp="" → server returns pending →
     *   admin approves via the Pending Phones page and assigns a site.
     *
     * Guard: lastConsumedOtp == OTP means Knox OTP already consumed (skip).
     * For field devices, PENDING_SENTINEL prevents re-filing the same pending
     * record on every boot; it's cleared if a real OTP appears later.
     */
    fun maybeEnroll() {
        val otp = readOtp() ?: ""
        if (otp.isNotBlank() && otp == config.lastConsumedOtp) {
            Log.d(TAG, "OTP already consumed; skip"); return
        }
        if (otp.isBlank() && config.lastConsumedOtp.isNotBlank()) {
            // Either pending (PENDING_SENTINEL) or already active (assigned id stored)
            // — don't re-file a fresh pending record on every boot/tick.
            Log.d(TAG, "no new OTP and enrollment already filed; skip re-register"); return
        }
        if (!enrolling.compareAndSet(false, true)) { Log.d(TAG, "enroll in progress; skip"); return }
        try {
            runCatching { enroll(otp) }.onFailure { Log.w(TAG, "enroll failed: ${it.message}") }
        } finally {
            enrolling.set(false)
        }
    }

    private val enrolling = AtomicBoolean(false)
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var retryJob: Job? = null

    /** Start a background loop that retries enrollment every 90 s until the
     *  phone is active or pending. Call once from the capture service start. */
    fun startRetryLoop() {
        if (retryJob?.isActive == true) return
        retryJob = scope.launch {
            while (isActive) {
                val consumed = config.lastConsumedOtp
                if (consumed.isNotBlank() && consumed != PENDING_SENTINEL) break // active/done
                if (consumed == PENDING_SENTINEL) {
                    // Filed and awaiting admin approval — poll status, adopt the
                    // assigned device id/site once approved.
                    runCatching { checkPendingApproval() }
                        .onFailure { Log.w(TAG, "status poll failed: ${it.message}") }
                } else {
                    maybeEnroll()
                }
                delay(RETRY_INTERVAL_MS)
            }
        }
    }

    /** Poll /v1/enrollment/status with the active key. Once the admin approves the
     *  pending record, the server returns status=active + the assigned device id and
     *  site; adopt them and clear the pending sentinel so the phone goes active. */
    private fun checkPendingApproval() {
        val base = enrollmentBase() ?: return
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
        val body = TlsClients.forHost("$base/status").newCall(req).execute().use { r ->
            when {
                r.isSuccessful -> r.body?.string()
                // The server no longer knows this kid — the pending record was
                // rejected/removed. Clear the sentinel so the next tick re-files.
                r.code == 400 || r.code == 404 -> {
                    Log.i(TAG, "pending kid no longer known (HTTP ${r.code}); clearing sentinel to re-enroll")
                    config.lastConsumedOtp = ""
                    null
                }
                else -> { Log.w(TAG, "status -> HTTP ${r.code}"); null }
            }
        } ?: return
        val p = payloadOf(body)
        if (p.optString("status") != "active") {
            Log.d(TAG, "still pending admin approval"); return
        }
        val assignedId = p.optString("device_id").orEmpty()
        if (assignedId.isNotBlank()) identity.overrideDeviceId(assignedId)
        // Site is server-authoritative (derived from the device-id codeword); the
        // phone neither needs nor stores it.
        // Clear the sentinel: a non-blank, non-sentinel value marks "active/done".
        config.lastConsumedOtp = assignedId.ifBlank { "approved" }
        Log.i(TAG, "APPROVED: adopted ${identity.deviceId}")
    }

    fun stopRetryLoop() {
        retryJob?.cancel()
        retryJob = null
    }

    /** The server no longer knows this device (admin deprovisioned/deleted it).
     *  Forget the assigned identity and re-enroll from scratch → lands in pending
     *  for re-vetting, then adopts whatever the admin assigns on approval. */
    fun resetAndReenroll() {
        Log.w(TAG, "deprovisioned by server — resetting identity and re-enrolling")
        config.lastConsumedOtp = ""           // drop active/pending marker
        identity.clearAssignedDeviceId()      // back to a fresh DRONE-SENSOR id
        startRetryLoop()                      // loop re-files via maybeEnroll()
    }

    private fun readOtp(): String? {
        val rm = context.getSystemService(Context.RESTRICTIONS_SERVICE) as? RestrictionsManager
            ?: return null
        return rm.applicationRestrictions?.getString("enrollment_otp")?.takeIf { it.isNotBlank() }
    }

    /** Optional operator-facing device label injected by the MDM via managed config
     *  (RestrictionsManager key "device_label") — e.g. the Knox nickname/serial. Rides
     *  the enrollment request so the admin Pending queue can identify the exact handset
     *  BEFORE approval. Null when unmanaged / not set. */
    private fun readLabel(): String? {
        val rm = context.getSystemService(Context.RESTRICTIONS_SERVICE) as? RestrictionsManager
            ?: return null
        return rm.applicationRestrictions?.getString("device_label")?.takeIf { it.isNotBlank() }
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
                // Self-reported identity so the admin Pending queue shows WHAT this is
                // ("samsung SM-G766U1 · Gauger GG 1.21") instead of an anonymous key. Ingest
                // already persists model/app_version and the admin renders them; the SITE
                // is still assigned by the admin on approval (never sent by the device).
                .put("model", "${Build.MANUFACTURER} ${Build.MODEL}")
                .put("app_version", BuildConfig.VERSION_NAME)
                // WHICH SOFTWARE is handshaking. app_version alone ("GG 1.21") only
                // implies the app by convention; this states it. Same `monitorType`
                // vocabulary the SoH already uses (admin maps monitorType ->
                // monitor_type and already special-cases "gauger"), so Pending and
                // Sensors name a device the same way. Per-app via BuildConfig because
                // this file is shared VERBATIM with Gauger via port_shared.sh.
                .put("monitor_type", BuildConfig.MONITOR_TYPE)
            // Optional MDM-injected label (e.g. the Knox nickname/serial) via managed
            // config — lets an operator identify the exact handset in Pending before
            // approving. Empty/omitted when unmanaged or unset.
            readLabel()?.let { payload.put("label", it) }
            val header = JSONObject().put("alg", "ES256").put("typ", "enroll").put("kid", newKid)
            // 3. sign the register request WITH THE NEW KEY (proof of possession)
            val jws = Es256Jws.signCompact(header.toString(), payload.toString().toByteArray()) { d ->
                identity.signWith(newAlias, d)
            }
            val ack = postJose("$base/register", jws)
            val ackPayload = ack?.let { payloadOf(it) }
            val status = ackPayload?.optString("status")
            if (status == "active") {
                identity.commitRotation(newAlias)
                config.lastConsumedOtp = otp
                val assignedId = ackPayload.optString("device_id").orEmpty()
                if (assignedId.isNotBlank()) identity.overrideDeviceId(assignedId)
                Log.i(TAG, "ENROLLED: ${identity.deviceId} active kid=${newKid.take(12)}…")
            } else if (status == "pending") {
                identity.commitRotation(newAlias)          // keep the key so the server can find it
                config.lastConsumedOtp = PENDING_SENTINEL  // suppress re-filing on next boot
                Log.i(TAG, "PENDING: enrollment filed, waiting for admin approval kid=${newKid.take(12)}…")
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
        const val PENDING_SENTINEL = "<pending>"
        private const val RETRY_INTERVAL_MS = 90_000L
    }
}
