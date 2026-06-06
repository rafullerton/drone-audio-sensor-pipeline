package com.dronesensor.app.iot

import android.util.Log
import com.microsoft.azure.sdk.iot.provisioning.device.AdditionalData
import com.microsoft.azure.sdk.iot.provisioning.device.ProvisioningDeviceClient
import com.microsoft.azure.sdk.iot.provisioning.device.ProvisioningDeviceClientRegistrationResult
import com.microsoft.azure.sdk.iot.provisioning.device.ProvisioningDeviceClientStatus
import com.microsoft.azure.sdk.iot.provisioning.device.ProvisioningDeviceClientTransportProtocol
import com.microsoft.azure.sdk.iot.provisioning.security.SecurityProviderSymmetricKey
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * Device Provisioning Service (DPS) registration with a per-device symmetric
 * key (individual enrollment). On success the device's assigned IoT Hub is
 * returned and the caller composes + caches a connection string so subsequent
 * boots connect directly without re-provisioning.
 *
 * NOTE: targets azure-iot provisioning SDK 2.x. Not compiled in this
 * environment — verify callback signatures against the pinned SDK on first
 * build.
 */
object Provisioning {

    data class Result(val iotHubUri: String, val deviceId: String)

    /**
     * Run DPS registration. Returns the assigned hub + device id, or null on
     * failure (caller can retry next boot).
     */
    fun register(
        globalEndpoint: String,
        idScope: String,
        registrationId: String,
        symmetricKeyBase64: String,
        timeoutSeconds: Long = 60,
    ): Result? {
        val security = SecurityProviderSymmetricKey(
            symmetricKeyBase64.toByteArray(Charsets.UTF_8),
            registrationId,
        )
        val client = ProvisioningDeviceClient.create(
            globalEndpoint,
            idScope,
            ProvisioningDeviceClientTransportProtocol.MQTT,
            security,
        )

        val latch = CountDownLatch(1)
        val holder = arrayOfNulls<ProvisioningDeviceClientRegistrationResult>(1)
        client.registerDevice({ result, _, _ ->
            holder[0] = result
            if (result?.provisioningDeviceClientStatus ==
                ProvisioningDeviceClientStatus.PROVISIONING_DEVICE_STATUS_ASSIGNED
            ) {
                latch.countDown()
            }
        }, null, AdditionalData())

        return try {
            if (!latch.await(timeoutSeconds, TimeUnit.SECONDS)) {
                Log.w(TAG, "DPS registration timed out")
                null
            } else {
                val r = holder[0]
                if (r?.provisioningDeviceClientStatus ==
                    ProvisioningDeviceClientStatus.PROVISIONING_DEVICE_STATUS_ASSIGNED
                ) {
                    Log.i(TAG, "DPS assigned hub=${r.iothubUri} device=${r.deviceId}")
                    Result(r.iothubUri, r.deviceId)
                } else {
                    Log.w(TAG, "DPS not assigned: ${r?.provisioningDeviceClientStatus}")
                    null
                }
            }
        } catch (t: Throwable) {
            Log.e(TAG, "DPS registration failed", t)
            null
        } finally {
            runCatching { client.closeNow() }
        }
    }

    /** Compose an IoT Hub device connection string for symmetric-key auth. */
    fun connectionString(iotHubUri: String, deviceId: String, symmetricKeyBase64: String): String =
        "HostName=$iotHubUri;DeviceId=$deviceId;SharedAccessKey=$symmetricKeyBase64"

    private const val TAG = "Provisioning"
}
