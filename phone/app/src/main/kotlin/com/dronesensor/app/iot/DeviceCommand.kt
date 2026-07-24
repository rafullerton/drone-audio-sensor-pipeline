package com.dronesensor.app.iot

import org.json.JSONObject

/**
 * Cloud-to-device commands. Delivered either as IoT Hub direct methods (the
 * `az iot hub invoke-device-method` path) or as C2D messages; both normalize
 * to this small set. Mirrors the GCP ServerCommand control types.
 */
sealed class DeviceCommand {
    data object Wipe : DeviceCommand()
    data class SetState(val state: String) : DeviceCommand()
    data object Reboot : DeviceCommand()
    data object Locate : DeviceCommand()   // force a fresh high-accuracy GPS fix
    data class Unknown(val name: String) : DeviceCommand()

    companion object {
        /** Parse a (methodName/commandName, payload) pair into a command. */
        fun parse(name: String?, payload: String?): DeviceCommand {
            val body = runCatching { if (payload.isNullOrBlank()) JSONObject() else JSONObject(payload) }
                .getOrDefault(JSONObject())
            return when ((name ?: body.optString("command")).lowercase()) {
                "wipe", "wipe_device", "revoke" -> Wipe
                "reboot" -> Reboot
                "locate", "gps", "gps_fix", "fix" -> Locate
                "set_state", "setstate" -> SetState(body.optString("state", "active"))
                else -> Unknown(name ?: "")
            }
        }
    }
}
