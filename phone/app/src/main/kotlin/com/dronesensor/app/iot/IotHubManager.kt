package com.dronesensor.app.iot

import android.content.Context
import android.util.Log
import com.dronesensor.app.config.AppConfig
import com.dronesensor.app.identity.DeviceIdentity
import com.microsoft.azure.sdk.iot.device.DeviceClient
import com.microsoft.azure.sdk.iot.device.IotHubClientProtocol
import com.microsoft.azure.sdk.iot.device.IotHubMessageResult
import com.microsoft.azure.sdk.iot.device.Message
import com.microsoft.azure.sdk.iot.device.transport.IotHubConnectionStatus
import com.microsoft.azure.sdk.iot.device.twin.DirectMethodResponse
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import org.json.JSONObject

/**
 * Management-plane client — Azure IoT Hub.
 *
 * Owns the device's single MQTT connection to IoT Hub and carries *management
 * only*: SoH telemetry up; commands and config/OTA down. Audio never crosses
 * this plane (that's the HTTPS ingest -> Redis data plane).
 *
 * Responsibilities:
 *  - provision via DPS on first run (symmetric key), caching the hub
 *    connection string so later boots connect directly
 *  - send SoH telemetry (device-to-cloud messages)
 *  - receive commands via direct methods AND C2D messages -> [onCommand]
 *  - receive desired-property updates (config + OTA descriptor) -> [onDesired]
 *  - report reported properties (state, version, location)
 *  - expose connection status + a "first cloud check-in seen" signal
 *
 * NOTE: targets azure-iot-device-client 2.x. Not compiled in this environment;
 * verify twin/method/message callback signatures against the pinned SDK on the
 * first real build — the SDK's twin surface in particular shifts across minors.
 */
class IotHubManager(
    private val context: Context,
    private val onCommand: (DeviceCommand) -> Unit,
    private val onDesired: (JSONObject) -> Unit,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val config = AppConfig.get(context)
    @Volatile private var shouldRun = false
    @Volatile private var connectJob: Job? = null
    private val connectLock = Any()
    private var client: DeviceClient? = null

    private val _status = MutableStateFlow(ConnectionStatus.DISCONNECTED)
    val status: StateFlow<ConnectionStatus> = _status.asStateFlow()

    private val _firstAuthSeen = MutableStateFlow(false)
    val firstAuthSeen: StateFlow<Boolean> = _firstAuthSeen.asStateFlow()

    fun start() {
        synchronized(connectLock) {
            if (shouldRun) return
            shouldRun = true
        }
        scheduleConnect(initialDelayMs = 0)
    }

    /**
     * The Azure SDK retries transient transport failures itself, but eventually
     * transitions to terminal DISCONNECTED and closes the client. Recreate the
     * client here so a temporary DNS/network outage cannot strand management
     * while the independent audio uploader later recovers.
     */
    private fun scheduleConnect(initialDelayMs: Long = RECONNECT_BASE_MS) {
        synchronized(connectLock) {
            if (!shouldRun || connectJob?.isActive == true) return
            connectJob = scope.launch { connectLoop(initialDelayMs) }
        }
    }

    private suspend fun connectLoop(initialDelayMs: Long) {
        var backoffMs = initialDelayMs
        while (shouldRun) {
            if (backoffMs > 0) delay(backoffMs)
            try {
                runCatching { client?.close() }
                client = null
                val connStr = ensureConnectionString()
                    ?: error("No IoT Hub connection string and DPS provisioning failed")
                connectAndSubscribe(connStr)
                synchronized(connectLock) { connectJob = null }
                return
            } catch (t: Throwable) {
                Log.e(TAG, "IoT Hub connect failed", t)
                _status.value = ConnectionStatus.DISCONNECTED
                backoffMs = if (backoffMs <= 0) RECONNECT_BASE_MS
                    else (backoffMs * 2).coerceAtMost(RECONNECT_MAX_MS)
            }
        }
        synchronized(connectLock) { connectJob = null }
    }

    /**
     * Resolve a usable connection string: cached one wins; otherwise run DPS
     * with the per-device symmetric key and cache the result.
     */
    private fun ensureConnectionString(): String? {
        config.iotHubConnectionString.takeIf { it.isNotBlank() }?.let { return it }
        if (config.dpsIdScope.isBlank() || config.dpsSymmetricKey.isBlank()) return null
        _status.value = ConnectionStatus.CONNECTING
        val registrationId = DeviceIdentity.get(context).deviceId
        val result = Provisioning.register(
            globalEndpoint = config.dpsGlobalEndpoint,
            idScope = config.dpsIdScope,
            registrationId = registrationId,
            symmetricKeyBase64 = config.dpsSymmetricKey,
        ) ?: return null
        val connStr = Provisioning.connectionString(
            result.iotHubUri, result.deviceId, config.dpsSymmetricKey
        )
        config.iotHubConnectionString = connStr // cache so we don't re-provision
        return connStr
    }

    private fun connectAndSubscribe(connStr: String) {
        _status.value = ConnectionStatus.CONNECTING
        val c = DeviceClient(connStr, IotHubClientProtocol.MQTT)

        c.setConnectionStatusChangeCallback({ ctx ->
            _status.value = when (ctx.newStatus) {
                IotHubConnectionStatus.CONNECTED -> {
                    _firstAuthSeen.value = true
                    if (!config.setupComplete) config.setupComplete = true
                    ConnectionStatus.CONNECTED
                }
                IotHubConnectionStatus.DISCONNECTED_RETRYING -> ConnectionStatus.CONNECTING
                else -> {
                    scheduleConnect()
                    ConnectionStatus.DISCONNECTED
                }
            }
            Log.i(TAG, "IoT Hub status: ${ctx.newStatus}")
        }, null)

        // C2D message handler can be set before open.
        c.setMessageCallback({ message, _ ->
            val body = runCatching { String(message.bytes, Charsets.UTF_8) }.getOrNull()
            val name = message.properties.firstOrNull { it.name == "command" }?.value
            dispatchCommand(name, body)
            IotHubMessageResult.COMPLETE
        }, null)

        // Open the connection FIRST — direct-method + twin subscriptions all
        // require an open client in SDK 2.x.
        c.open(true)
        client = c

        // Commands via direct methods.
        c.subscribeToMethods({ methodName, payload, _ ->
            val body = runCatching { payload?.getPayloadAsJsonString() }.getOrNull()
            dispatchCommand(methodName, body)
            DirectMethodResponse(200, JSONObject(mapOf("accepted" to true)).toString())
        }, null)

        // Desired properties (config + OTA). Pull once, then subscribe.
        subscribeDesired(c)
        reportStartupTwin(c)
    }

    private fun subscribeDesired(c: DeviceClient) {
        runCatching {
            // 2.x: subscribe to desired-property updates. The callback hands us
            // the full Twin; serialize its desired collection to JSON and dispatch.
            c.subscribeToDesiredProperties({ twin, _ ->
                val json = runCatching { JSONObject(twin.desiredProperties.toString()) }.getOrNull()
                if (json != null) onDesired(json)
            }, null)
            // Initial fetch so we apply current desired state on connect.
            val twin = c.twin
            twin?.desiredProperties?.let { d ->
                runCatching { JSONObject(d.toString()) }.getOrNull()?.let(onDesired)
            }
        }.onFailure { Log.w(TAG, "twin subscribe failed: ${it.message}") }
    }

    private fun reportStartupTwin(c: DeviceClient) {
        // origin/site intentionally NOT reported: they are server-side info
        // (assigned by ingest from the device id), not something the device
        // should carry or advertise.
        reportTwin(
            mapOf(
                "appVersion" to com.dronesensor.app.BuildConfig.VERSION_NAME,
                "appVersionCode" to com.dronesensor.app.BuildConfig.VERSION_CODE,
                "state" to "active",
            )
        )
    }

    private fun dispatchCommand(name: String?, payload: String?) {
        val cmd = DeviceCommand.parse(name, payload)
        Log.i(TAG, "command: $cmd")
        onCommand(cmd)
    }

    /** Send a SoH telemetry message (device-to-cloud). */
    fun sendTelemetry(json: String) {
        val c = client ?: return
        scope.launch {
            runCatching {
                val msg = Message(json)
                msg.contentType = "application/json"
                msg.contentEncoding = "utf-8"
                msg.setProperty("kind", "soh")
                c.sendEvent(msg)
            }.onFailure { Log.w(TAG, "telemetry send failed: ${it.message}") }
        }
    }

    /** Patch reported twin properties. */
    fun reportTwin(props: Map<String, Any?>) {
        val c = client ?: return
        scope.launch {
            runCatching {
                val twin = c.twin
                props.forEach { (k, v) -> twin.reportedProperties[k] = v }
                c.updateReportedProperties(twin.reportedProperties)
            }.onFailure { Log.w(TAG, "reported twin update failed: ${it.message}") }
        }
    }

    fun stop() {
        shouldRun = false
        synchronized(connectLock) {
            connectJob?.cancel()
            connectJob = null
        }
        val old = client
        client = null
        runCatching { old?.close() }
        _status.value = ConnectionStatus.DISCONNECTED
    }

    companion object {
        private const val TAG = "IotHubManager"
        private const val RECONNECT_BASE_MS = 5_000L
        private const val RECONNECT_MAX_MS = 60_000L
    }
}
