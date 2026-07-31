package com.dronesensor.app.config

import android.content.Context
import android.content.SharedPreferences
import android.util.Log
import androidx.core.content.edit
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import com.dronesensor.app.BuildConfig

/**
 * Persistent device configuration.
 *
 * Split across the two planes of the Azure design:
 *  - **Management** — Azure IoT Hub, reached via DPS (Device Provisioning
 *    Service). The device provisions once, caches the assigned hub connection
 *    string, and thereafter connects directly.
 *  - **Data** — 5-second FLAC audio bursts uploaded over HTTPS to the ingest
 *    endpoint, which writes them to the Redis stream. Never IoT Hub.
 *
 * Most fields are seeded from BuildConfig (gradle -P provisioning) on first
 * launch and may later be overwritten by IoT Hub twin desired properties.
 */
class AppConfig private constructor(context: Context) {

    // Secrets (IoT connection string, DPS key, ingest token) live in
    // Keystore-backed EncryptedSharedPreferences — not the old plaintext XML a
    // debuggable/rooted device could read via run-as. First run migrates the
    // legacy plaintext store in and wipes it.
    private val prefs = securePrefs(context.applicationContext)

    // ---- Audio capture (data plane) ----
    val sampleRateHz: Int = 16_000
    /** 5-second bursts, matching the Redis data-plane + archiver design. */
    val burstDurationMs: Int = 5_000
    val maxLocalQueueBursts: Int = 10

    // ---- Management plane: DPS / IoT Hub ----
    var dpsIdScope: String
        get() = prefs.getString(KEY_DPS_ID_SCOPE, BuildConfig.DEFAULT_DPS_ID_SCOPE)!!
        set(value) = prefs.edit { putString(KEY_DPS_ID_SCOPE, value) }

    var dpsGlobalEndpoint: String
        get() = prefs.getString(KEY_DPS_GLOBAL, BuildConfig.DEFAULT_DPS_GLOBAL_ENDPOINT)!!
        set(value) = prefs.edit { putString(KEY_DPS_GLOBAL, value) }

    /** Per-device symmetric key (base64) for DPS individual enrollment. */
    var dpsSymmetricKey: String
        get() = prefs.getString(KEY_DPS_KEY, BuildConfig.DEFAULT_DPS_SYMMETRIC_KEY)!!
        set(value) = prefs.edit { putString(KEY_DPS_KEY, value) }

    /**
     * Direct IoT Hub device connection string. Populated either by build-time
     * provisioning (the connection-string path, like the simulator's .conn
     * files) or cached after a successful DPS registration so we don't re-run
     * provisioning every boot. Blank means "provision via DPS".
     */
    var iotHubConnectionString: String
        get() = prefs.getString(KEY_HUB_CONN, BuildConfig.DEFAULT_IOT_HUB_CONNECTION_STRING)!!
        set(value) = prefs.edit { putString(KEY_HUB_CONN, value) }

    // ---- Data plane: ingest ----
    var ingestUrl: String
        get() = prefs.getString(KEY_INGEST_URL, BuildConfig.DEFAULT_INGEST_URL)!!
        set(value) = prefs.edit { putString(KEY_INGEST_URL, value) }

    /** Bearer token presented to the ingest endpoint. May be rotated via twin. */
    var ingestToken: String
        get() = prefs.getString(KEY_INGEST_TOKEN, BuildConfig.DEFAULT_INGEST_TOKEN)!!
        set(value) = prefs.edit { putString(KEY_INGEST_TOKEN, value) }

    /** Provenance tag stamped on every burst (sim vs device). */
    var origin: String
        get() = prefs.getString(KEY_ORIGIN, BuildConfig.DEFAULT_ORIGIN)!!
        set(value) = prefs.edit { putString(KEY_ORIGIN, value) }

    // Site identity is intentionally NOT stored on the phone — it is
    // server-authoritative, derived from the device-id codeword. A captured phone
    // must not reveal (or be able to assert) which site/mission it belongs to.

    // ---- Lifecycle / setup ----
    var setupComplete: Boolean
        get() = prefs.getBoolean(KEY_SETUP_COMPLETE, false)
        set(value) = prefs.edit { putBoolean(KEY_SETUP_COMPLETE, value) }

    // Kiosk (lock-task) on/off — cloud-toggleable via signed device-config
    // ("kiosk_enabled"). Default TRUE (fail-safe to kiosk). When false the app
    // stays Device-Owner (OTA/streaming intact) but does not lock the launcher,
    // so an operator can use Settings/Wi-Fi to debug.
    var kioskEnabled: Boolean
        get() = prefs.getBoolean(KEY_KIOSK_ENABLED, true)
        set(value) = prefs.edit { putBoolean(KEY_KIOSK_ENABLED, value) }

    // Unified-app capture mode, cloud-set via the signed config ("capture_mode"):
    //   "raw"  -> stream raw audio bursts (classic Bonded) + SoH   [default]
    //   "edge" -> run the on-device detector, ship events only (Stillhouse behaviour)
    //   "both" -> stream raw AND run the detector
    // Persisted so a restart resumes the last mode before the first config poll.
    var captureMode: String
        get() = prefs.getString(KEY_CAPTURE_MODE, "raw")!!
        set(value) = prefs.edit { putString(KEY_CAPTURE_MODE, value) }

    // Prefer a class-compliant USB-audio input device (TYPE_USB_DEVICE — a
    // standalone USB-C mic) as the capture source when one is attached. Cloud-set
    // via the signed config ("prefer_usb_mic"). Default FALSE: without it only a
    // 3.5mm/USB HEADSET mic is auto-selected, so an arbitrary USB peripheral that
    // happens to expose an audio input is never picked. Persisted so the preference
    // survives a reboot before the first config poll.
    var preferUsbMic: Boolean
        get() = prefs.getBoolean(KEY_PREFER_USB_MIC, false)
        set(value) = prefs.edit { putBoolean(KEY_PREFER_USB_MIC, value) }

    // Last OTA attempt outcome, surfaced in SoH so a stuck update is diagnosable
    // remotely (the old IoT twin sink is decommissioned). phase/error/targetVc.
    var lastOtaPhase: String
        get() = prefs.getString(KEY_OTA_PHASE, "")!!
        set(value) = prefs.edit { putString(KEY_OTA_PHASE, value) }
    var lastOtaError: String
        get() = prefs.getString(KEY_OTA_ERROR, "")!!
        set(value) = prefs.edit { putString(KEY_OTA_ERROR, value) }
    var lastOtaTargetVc: Int
        get() = prefs.getInt(KEY_OTA_TARGET_VC, 0)
        set(value) = prefs.edit { putInt(KEY_OTA_TARGET_VC, value) }

    var lastRebootMs: Long
        get() = prefs.getLong(KEY_LAST_REBOOT_MS, 0L)
        set(value) = prefs.edit { putLong(KEY_LAST_REBOOT_MS, value) }

    var lastRebootReason: String
        get() = prefs.getString(KEY_LAST_REBOOT_REASON, "")!!
        set(value) = prefs.edit { putString(KEY_LAST_REBOOT_REASON, value) }

    var buildProvisioned: Boolean
        get() = prefs.getBoolean(KEY_BUILD_PROVISIONED, false)
        set(value) = prefs.edit { putBoolean(KEY_BUILD_PROVISIONED, value) }

    // ---- OTA ----
    /** versionCode the OTA path last confirmed installed. 0 = none recorded. */
    var lastOtaVersionCode: Int
        get() = prefs.getInt(KEY_OTA_VERSION, 0)
        set(value) = prefs.edit { putInt(KEY_OTA_VERSION, value) }

    /** id of the last remote command (wipe/reboot) executed via signed config —
     * dedups so a command isn't re-run on every poll. "" = none. */
    var lastCommandId: String
        get() = prefs.getString(KEY_LAST_COMMAND, "")!!
        set(value) = prefs.edit { putString(KEY_LAST_COMMAND, value) }

    /** Last enrollment OTP consumed (Knox batch enrollment) — so a managed-config
     * OTP triggers re-enrollment once, not on every restart. "" = none. */
    var lastConsumedOtp: String
        get() = prefs.getString(KEY_LAST_OTP, "")!!
        set(value) = prefs.edit { putString(KEY_LAST_OTP, value) }

    /** IoT-cutover flag: when false (default, post-cutover) the phone does NOT
     * connect to IoT Hub — identity/config/SoH/OTA/commands all run over the
     * signed paths (KeyRotator / ConfigPoller / SohUploader). Set true only to
     * fall back to the legacy IoT management plane. */
    var iotEnabled: Boolean
        get() = prefs.getBoolean(KEY_IOT_ENABLED, false)
        set(value) = prefs.edit { putBoolean(KEY_IOT_ENABLED, value) }

    // ---- Tunables ----
    val minRebootIntervalMs: Long = 10 * 60 * 1000
    val connectivityRebootTimeoutMs: Long = 5 * 60 * 1000
    // No usable network for this long => presume the known WiFi AP is gone and
    // surface the in-kiosk WiFi picker for an on-site operator. Shorter than the
    // reboot timeout so recovery is offered before (and instead of) a reboot loop
    // that can't fix a vanished AP.
    val wifiRecoveryTimeoutMs: Long = 3 * 60 * 1000
    val setupCellularGraceMs: Long = 30 * 1000
    val healthReportIntervalMs: Long = 60_000

    companion object {
        private const val PREFS = "drone_sensor_config"            // legacy plaintext (migrated + wiped)
        private const val SECURE_PREFS = "drone_sensor_config_secure"

        /** Keystore-backed prefs; migrates the legacy plaintext store in once, then wipes it. */
        private fun securePrefs(ctx: Context): SharedPreferences {
            val key = MasterKey.Builder(ctx).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build()
            fun open() = EncryptedSharedPreferences.create(
                ctx, SECURE_PREFS, key,
                EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
            )
            val enc = try {
                open()
            } catch (t: Throwable) {
                // A corrupted keystore-backed store throws; reset rather than
                // crash-loop (the device re-provisions from BuildConfig/twin).
                Log.e("AppConfig", "encrypted prefs open failed; resetting: ${t.message}")
                ctx.deleteSharedPreferences(SECURE_PREFS)
                open()
            }
            val legacy = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            val snapshot = legacy.all
            if (snapshot.isNotEmpty()) {
                enc.edit {
                    for ((k, v) in snapshot) when (v) {
                        is String -> putString(k, v)
                        is Boolean -> putBoolean(k, v)
                        is Int -> putInt(k, v)
                        is Long -> putLong(k, v)
                        is Float -> putFloat(k, v)
                    }
                }
                legacy.edit { clear() }
                Log.i("AppConfig", "migrated ${snapshot.size} config keys to encrypted store")
            }
            return enc
        }

        private const val KEY_DPS_ID_SCOPE = "dps_id_scope"
        private const val KEY_DPS_GLOBAL = "dps_global_endpoint"
        private const val KEY_DPS_KEY = "dps_symmetric_key"
        private const val KEY_HUB_CONN = "iot_hub_connection_string"
        private const val KEY_INGEST_URL = "ingest_url"
        private const val KEY_INGEST_TOKEN = "ingest_token"
        private const val KEY_ORIGIN = "origin"
        private const val KEY_SETUP_COMPLETE = "setup_complete"
        private const val KEY_LAST_REBOOT_MS = "last_reboot_ms"
        private const val KEY_LAST_REBOOT_REASON = "last_reboot_reason"
        private const val KEY_BUILD_PROVISIONED = "build_provisioned"
        private const val KEY_OTA_VERSION = "last_ota_version_code"
        private const val KEY_LAST_COMMAND = "last_command_id"
        private const val KEY_LAST_OTP = "last_consumed_otp"
        private const val KEY_IOT_ENABLED = "iot_enabled"
        private const val KEY_KIOSK_ENABLED = "kiosk_enabled"
        private const val KEY_CAPTURE_MODE = "capture_mode"
        private const val KEY_PREFER_USB_MIC = "prefer_usb_mic"
        private const val KEY_OTA_PHASE = "last_ota_phase"
        private const val KEY_OTA_ERROR = "last_ota_error"
        private const val KEY_OTA_TARGET_VC = "last_ota_target_vc"

        @Volatile private var instance: AppConfig? = null

        fun get(context: Context): AppConfig =
            instance ?: synchronized(this) {
                instance ?: AppConfig(context).also { instance = it }
            }
    }
}
