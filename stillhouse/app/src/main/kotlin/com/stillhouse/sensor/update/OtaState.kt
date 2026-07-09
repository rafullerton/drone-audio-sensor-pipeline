// GENERATED COPY of phone/.../update/OtaState.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.update

import org.json.JSONObject

/** Lifecycle of an OTA attempt; reported back to IoT Hub via twin. */
enum class OtaPhase { IDLE, DOWNLOADING, VERIFYING, INSTALLING, INSTALLED, FAILED }

/**
 * OTA descriptor pushed via IoT Hub twin desired properties under the `ota`
 * key:
 *
 *   "desired": {
 *     "ota": {
 *       "versionCode": 2,
 *       "versionName": "Gen 3.2",
 *       "url": "https://<acct>.blob.core.usgovcloudapi.net/apks/app-3.2.apk?<SAS>",
 *       "sha256": "<hex>"
 *     }
 *   }
 */
data class OtaDescriptor(
    val versionCode: Int,
    val versionName: String,
    val url: String,
    val sha256: String,
) {
    companion object {
        fun fromDesired(desired: JSONObject): OtaDescriptor? {
            val ota = desired.optJSONObject("ota") ?: return null
            val url = ota.optString("url", "")
            val versionCode = ota.optInt("versionCode", 0)
            if (url.isBlank() || versionCode <= 0) return null
            return OtaDescriptor(
                versionCode = versionCode,
                versionName = ota.optString("versionName", ""),
                url = url,
                sha256 = ota.optString("sha256", "").lowercase(),
            )
        }
    }
}

data class OtaStatus(
    val phase: OtaPhase,
    val targetVersionCode: Int = 0,
    val error: String? = null,
) {
    fun toTwin(): Map<String, Any?> = mapOf(
        "ota" to mapOf(
            "phase" to phase.name,
            "targetVersionCode" to targetVersionCode,
            "error" to error,
        )
    )
}
