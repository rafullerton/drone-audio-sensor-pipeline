package com.dronesensor.app.config

import com.dronesensor.app.BuildConfig
import com.dronesensor.app.identity.DeviceIdentity
import org.json.JSONObject

/**
 * Canonical "provision this phone" instruction for the Azure build.
 *
 * Same dual-transport idea as the GCP app — built at install time from
 * gradle -P properties today, deliverable by QR scan tomorrow — but the
 * fields now describe the Azure planes:
 *   - DPS id scope + per-device symmetric key (management), OR a direct IoT
 *     Hub connection string for the connection-string path.
 *   - The audio ingest URL + token (data plane).
 *   - Site identity and device id.
 *
 * QR/JSON shape (v2):
 *   {
 *     "v": 2,
 *     "dps_id_scope": "0ne00ABCDEF",
 *     "dps_global_endpoint": "global.azure-devices-provisioning.us",
 *     "dps_symmetric_key": "<base64>",
 *     "iot_hub_connection_string": "",
 *     "ingest_url": "https://ingest.example.us/v1/bursts",
 *     "ingest_token": "<token>",
 *     "site": "Patrick",
 *     "site_label": "Patrick (emulator)",
 *     "device_id": "PHONE-PATRICK-001",
 *     "origin": "device"
 *   }
 */
data class ProvisioningPayload(
    val dpsIdScope: String,
    val dpsGlobalEndpoint: String,
    val dpsSymmetricKey: String,
    val iotHubConnectionString: String,
    val ingestUrl: String,
    val ingestToken: String,
    val site: String,
    val siteLabel: String,
    val deviceId: String,
    val origin: String,
) {

    /** Write everything into persistent state. Idempotent. */
    fun apply(appConfig: AppConfig, deviceIdentity: DeviceIdentity) {
        appConfig.dpsIdScope = dpsIdScope
        appConfig.dpsGlobalEndpoint = dpsGlobalEndpoint
        appConfig.dpsSymmetricKey = dpsSymmetricKey
        appConfig.iotHubConnectionString = iotHubConnectionString
        appConfig.ingestUrl = ingestUrl
        appConfig.ingestToken = ingestToken
        appConfig.site = site
        appConfig.siteLabel = siteLabel
        if (origin.isNotBlank()) appConfig.origin = origin
        if (deviceId.isNotBlank()) deviceIdentity.overrideDeviceId(deviceId)
    }

    fun toJson(): JSONObject = JSONObject().apply {
        put("v", SCHEMA_VERSION)
        put("dps_id_scope", dpsIdScope)
        put("dps_global_endpoint", dpsGlobalEndpoint)
        put("dps_symmetric_key", dpsSymmetricKey)
        put("iot_hub_connection_string", iotHubConnectionString)
        put("ingest_url", ingestUrl)
        put("ingest_token", ingestToken)
        put("site", site)
        put("site_label", siteLabel)
        put("device_id", deviceId)
        put("origin", origin)
    }

    companion object {
        const val SCHEMA_VERSION = 2

        /**
         * Build a payload from BuildConfig values. Returns null when nothing
         * was provisioned at build time (all defaults blank) — i.e. a plain
         * developer build with no enrollment baked in.
         */
        fun fromBuildConfig(): ProvisioningPayload? {
            val hasDps = BuildConfig.DEFAULT_DPS_ID_SCOPE.isNotBlank()
            val hasHubConn = BuildConfig.DEFAULT_IOT_HUB_CONNECTION_STRING.isNotBlank()
            val hasIngest = BuildConfig.DEFAULT_INGEST_URL.isNotBlank()
            val hasSite = BuildConfig.DEFAULT_SITE.isNotBlank()
            val hasDeviceId = BuildConfig.DEFAULT_DEVICE_ID.isNotBlank()
            if (!hasDps && !hasHubConn && !hasIngest && !hasSite && !hasDeviceId) return null
            return ProvisioningPayload(
                dpsIdScope = BuildConfig.DEFAULT_DPS_ID_SCOPE,
                dpsGlobalEndpoint = BuildConfig.DEFAULT_DPS_GLOBAL_ENDPOINT,
                dpsSymmetricKey = BuildConfig.DEFAULT_DPS_SYMMETRIC_KEY,
                iotHubConnectionString = BuildConfig.DEFAULT_IOT_HUB_CONNECTION_STRING,
                ingestUrl = BuildConfig.DEFAULT_INGEST_URL,
                ingestToken = BuildConfig.DEFAULT_INGEST_TOKEN,
                site = BuildConfig.DEFAULT_SITE,
                siteLabel = BuildConfig.DEFAULT_SITE_LABEL,
                deviceId = BuildConfig.DEFAULT_DEVICE_ID,
                origin = BuildConfig.DEFAULT_ORIGIN,
            )
        }

        /** Parse a QR-delivered JSON string. Throws on malformed/old input. */
        fun fromJson(text: String): ProvisioningPayload {
            val o = JSONObject(text)
            val v = o.optInt("v", 0)
            require(v == SCHEMA_VERSION) {
                "Unsupported provisioning payload version: $v (expected $SCHEMA_VERSION)"
            }
            return ProvisioningPayload(
                dpsIdScope = o.optString("dps_id_scope", ""),
                dpsGlobalEndpoint = o.optString(
                    "dps_global_endpoint", "global.azure-devices-provisioning.us"
                ),
                dpsSymmetricKey = o.optString("dps_symmetric_key", ""),
                iotHubConnectionString = o.optString("iot_hub_connection_string", ""),
                ingestUrl = o.optString("ingest_url", ""),
                ingestToken = o.optString("ingest_token", ""),
                site = o.optString("site", ""),
                siteLabel = o.optString("site_label", ""),
                deviceId = o.optString("device_id", ""),
                origin = o.optString("origin", "device"),
            )
        }
    }
}
