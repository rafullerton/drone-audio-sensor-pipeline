package com.dronesensor.app.setup

import com.dronesensor.app.iot.ConnectionStatus
import com.dronesensor.app.stream.StreamState
import org.junit.Assert.assertEquals
import org.junit.Test

class ConnectivityMonitorTest {
    @Test
    fun reconnectingCannotMaskTotalNetworkLoss() {
        assertEquals(
            ConnectionPhase.NO_SIM_NO_WIFI,
            connectionPhaseFor(
                cellular = false,
                wifi = false,
                validated = false,
                stream = StreamState.RECONNECTING,
                iotStatus = ConnectionStatus.DISCONNECTED,
                sim = false,
            ),
        )
    }

    @Test
    fun unvalidatedWifiIsOfferedForRecoveryBeforeUploaderState() {
        assertEquals(
            ConnectionPhase.WIFI_AVAILABLE,
            connectionPhaseFor(
                cellular = false,
                wifi = true,
                validated = false,
                stream = StreamState.RECONNECTING,
                iotStatus = ConnectionStatus.DISCONNECTED,
                sim = false,
            ),
        )
    }

    @Test
    fun onlyCurrentIoTConnectionAuthenticatesCloud() {
        assertEquals(
            ConnectionPhase.CLOUD_AUTHENTICATED,
            connectionPhaseFor(
                cellular = false,
                wifi = true,
                validated = true,
                stream = StreamState.IDLE,
                iotStatus = ConnectionStatus.CONNECTED,
                sim = false,
            ),
        )
        assertEquals(
            ConnectionPhase.WIFI_CONNECTED,
            connectionPhaseFor(
                cellular = false,
                wifi = true,
                validated = true,
                stream = StreamState.IDLE,
                iotStatus = ConnectionStatus.DISCONNECTED,
                sim = false,
            ),
        )
    }
}
