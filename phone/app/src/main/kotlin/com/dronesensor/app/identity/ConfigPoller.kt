package com.dronesensor.app.identity

import android.content.Context
import android.util.Log
import com.dronesensor.app.config.AppConfig
import com.dronesensor.app.net.TlsClients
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

/**
 * Polls the device's operational config from Rickhouse (`/v1/device-config`) —
 * the IoT-twin-`desired` replacement. The request is signed by the device's
 * current key; the response is **Azure-signed**, so a tampered config is rejected
 * (TODO: pin + verify the Azure key — currently trusts 200 + TLS like the rest of
 * the transition). Applies `capture_enabled` via [onConfig]; the cloud is the sole
 * authority for start/stop on a Device-Owner kiosk.
 *
 * Endpoint derives from the ingest URL (`…/v1/bursts` -> `…/v1/device-config`);
 * the relay forwards it opaquely.
 */
class ConfigPoller(
    private val context: Context,
    private val onConfig: (captureEnabled: Boolean) -> Unit,
    private val onOta: (JSONObject) -> Unit = {},
    private val onCommand: (action: String) -> Unit = {},
    /** The full signed config object, for apps that read extra tunables (e.g.
     *  Gauger's adaptive SoH cadence). Default no-op — Bonded/Stillhouse ignore it. */
    private val onTuning: (config: JSONObject) -> Unit = {},
    /** Unified-app capture mode ("raw"|"edge"|"both") from the signed config. Fired
     *  only on change; default no-op so classic apps ignore it. */
    private val onMode: (mode: String) -> Unit = {},
    /** Phase 3: pushed GANON config/template descriptor (`ganon` block). Fired only
     *  when its config_version increases; default no-op so classic apps ignore it. */
    private val onGanon: (ganon: JSONObject) -> Unit = {},
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val config = AppConfig.get(context)
    private val identity = DeviceIdentity.get(context)
    private var job: Job? = null
    @Volatile private var lastCapture: Boolean? = null
    @Volatile private var lastMode: String? = null
    @Volatile private var lastGanonVersion = 0

    fun start() {
        if (job?.isActive == true) return
        job = scope.launch {
            while (isActive) {
                runCatching { tick() }.onFailure { Log.w(TAG, "config tick failed: ${it.message}") }
                delay(POLL_INTERVAL_MS)
            }
        }
    }

    fun stop() { job?.cancel(); job = null }

    private fun tick() {
        val url = configUrl() ?: return
        val payload = JSONObject()
            .put("device_id", identity.deviceId)
            .put("public_key_jwk", DeviceJws.publicKeyJwk(identity.activePublicKey()))
        val header = JSONObject().put("alg", "ES256").put("typ", "config").put("kid", identity.kid())
        val jws = Es256Jws.signCompact(header.toString(), payload.toString().toByteArray(),
            identity::signSha256Der)
        val req = Request.Builder().url(url)
            .post(jws.toByteArray(Charsets.US_ASCII).toRequestBody(JOSE))
            .apply { config.ingestToken.takeIf { it.isNotBlank() }?.let { header("Authorization", "Bearer $it") } }
            .build()
        TlsClients.forHost(url).newCall(req).execute().use { r ->
            if (!r.isSuccessful) { Log.w(TAG, "config -> HTTP ${r.code}"); return }
            val body = r.body?.string() ?: return
            val cfg = JSONObject(Es256Jws.b64UrlDecode(body.split(".")[1]).decodeToString())
            // Identity is server-authoritative (resolved from our kid). If the
            // signed config carries a different device_id than we hold — e.g. the
            // admin re-badged us to a new site WITHOUT re-enrollment — adopt it so
            // the phone's own display matches what the cloud calls us.
            cfg.optString("device_id").takeIf { it.isNotBlank() && it != identity.deviceId }?.let {
                Log.i(TAG, "adopting server device_id $it (was ${identity.deviceId})")
                identity.overrideDeviceId(it)
            }
            onTuning(cfg)   // extra per-app tunables (no-op unless a callback is set)
            val enabled = cfg.optBoolean("capture_enabled", true)
            if (enabled != lastCapture) {
                lastCapture = enabled
                Log.i(TAG, "config: capture_enabled=$enabled (v${cfg.optInt("config_version", 0)})")
                onConfig(enabled)
            }
            // Capture mode (unified-app switch): raw | edge | both. Default "raw" so a
            // config that omits it keeps classic Bonded behaviour. Persist + fire on change.
            val mode = cfg.optString("capture_mode", "raw").lowercase().ifBlank { "raw" }
                .let { if (it in setOf("raw", "edge", "both")) it else "raw" }
            if (mode != lastMode) {
                lastMode = mode
                config.captureMode = mode
                Log.i(TAG, "config: capture_mode=$mode (v${cfg.optInt("config_version", 0)})")
                onMode(mode)
            }
            // Pushed GANON config/template (Phase 3). Version-gated: only act when
            // config_version increases, so the heavy reload (+ maybe a template
            // download) runs once per push, not every poll. The edge chain applies
            // it with a baked-in fallback if the reload fails.
            cfg.optJSONObject("ganon")?.let { g ->
                val v = g.optInt("config_version", 0)
                if (v > 0 && v != lastGanonVersion) {
                    lastGanonVersion = v
                    Log.i(TAG, "config: ganon config_version=$v")
                    onGanon(g)
                }
            }
            // OTA descriptor (IoT-twin-OTA replacement). The server uses snake_case
            // version_code; translate to the desired shape OtaDescriptor expects.
            cfg.optJSONObject("ota")?.let { ota ->
                val vc = ota.optInt("version_code", 0)
                if (vc > 0) {
                    val desired = JSONObject().put("ota", JSONObject()
                        .put("versionCode", vc)
                        .put("url", ota.optString("url"))
                        .put("sha256", ota.optString("sha256")))
                    Log.i(TAG, "config OTA descriptor v$vc")
                    onOta(desired)
                }
            }
            // Remote command (wipe/reboot) — the C2D replacement. Dedup by id so it
            // runs once, not on every poll.
            cfg.optJSONObject("command")?.let { cmd ->
                val id = cmd.optString("id")
                val action = cmd.optString("action")
                if (id.isNotBlank() && id != config.lastCommandId && action.isNotBlank()) {
                    config.lastCommandId = id
                    Log.w(TAG, "config command id=$id action=$action")
                    onCommand(action)
                }
            }
        }
    }

    private fun configUrl(): String? {
        val u = config.ingestUrl
        if (!u.startsWith("https://", ignoreCase = true)) return null
        return u.replace(Regex("/v1/bursts/?$"), "/v1/device-config")
    }

    companion object {
        private const val TAG = "ConfigPoller"
        private const val POLL_INTERVAL_MS = 120_000L  // poll config every 2 min
        private val JOSE = "application/jose".toMediaType()
    }
}
