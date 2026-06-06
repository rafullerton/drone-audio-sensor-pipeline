package com.dronesensor.app.iot

import android.util.Base64
import android.util.Log
import com.microsoft.azure.sdk.iot.provisioning.device.ProvisioningDeviceClient
import com.microsoft.azure.sdk.iot.provisioning.device.ProvisioningDeviceClientStatus
import com.microsoft.azure.sdk.iot.provisioning.device.ProvisioningDeviceClientTransportProtocol
import com.microsoft.azure.sdk.iot.provisioning.security.SecurityProviderSymmetricKey

/**
 * Device Provisioning Service (DPS) registration with a per-device symmetric
 * key (individual enrollment). On success the device's assigned IoT Hub is
 * returned and the caller composes + caches a connection string so subsequent
 * boots connect directly without re-provisioning.
 */
object Provisioning {

    data class Result(val iotHubUri: String, val deviceId: String)

    /**
     * Run DPS registration (blocking). Returns the assigned hub + device id, or
     * null on failure (caller can retry next boot).
     */
    fun register(
        globalEndpoint: String,
        idScope: String,
        registrationId: String,
        symmetricKeyBase64: String,
    ): Result? {
        // The provider needs the base64-DECODED key bytes (the raw HMAC secret),
        // not the bytes of the base64 string — else DPS returns 401.
        val security = SecurityProviderSymmetricKey(
            Base64.decode(symmetricKeyBase64, Base64.DEFAULT),
            registrationId,
        )
        val client = ProvisioningDeviceClient.create(
            globalEndpoint,
            idScope,
            ProvisioningDeviceClientTransportProtocol.MQTT,
            security,
        )
        return try {
            val r = client.registerDeviceSync()
            if (r.provisioningDeviceClientStatus ==
                ProvisioningDeviceClientStatus.PROVISIONING_DEVICE_STATUS_ASSIGNED
            ) {
                Log.i(TAG, "DPS assigned hub=${r.iothubUri} device=${r.deviceId}")
                Result(r.iothubUri, r.deviceId)
            } else {
                Log.w(TAG, "DPS not assigned: ${r.provisioningDeviceClientStatus}")
                null
            }
        } catch (t: Throwable) {
            Log.e(TAG, "DPS registration failed", t)
            null
        } finally {
            runCatching { client.close() }
        }
    }

    /** Compose an IoT Hub device connection string for symmetric-key auth. */
    fun connectionString(iotHubUri: String, deviceId: String, symmetricKeyBase64: String): String =
        "HostName=$iotHubUri;DeviceId=$deviceId;SharedAccessKey=$symmetricKeyBase64"

    private const val TAG = "Provisioning"
}
