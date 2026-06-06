package com.dronesensor.app.stream

/** Audio uploader state, surfaced to the UI + connectivity monitor. */
enum class StreamState { IDLE, CONNECTING, STREAMING, RECONNECTING, ERROR }

/**
 * Uploader metrics (names kept generic for UI reuse):
 *  - framesSent      : bursts successfully uploaded
 *  - droppedFrames   : bursts dropped (queue overflow or give-up)
 *  - reconnects      : upload retry rounds
 *  - lastAckTimestampMs / lastAckedSequence : last successful upload
 */
data class StreamMetrics(
    val framesSent: Long = 0,
    val droppedFrames: Int = 0,
    val reconnects: Int = 0,
    val lastAckTimestampMs: Long = 0,
    val lastAckedSequence: Long = -1,
)
