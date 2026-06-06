package com.dronesensor.app.iot

/** Coarse IoT Hub connection state, surfaced to the UI + connectivity monitor. */
enum class ConnectionStatus {
    DISCONNECTED,
    CONNECTING,
    CONNECTED,
}
