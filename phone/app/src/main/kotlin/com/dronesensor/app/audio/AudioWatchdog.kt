package com.dronesensor.app.audio

import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Periodically checks the capture pipeline and restarts it if the producer is
 * inactive or no burst has arrived within frameStallThresholdMs.
 *
 * In-process restart (producer.stop()/start()) revives an ordinary stall, but it
 * CANNOT clear a Samsung S8 mic/HAL wedge — the AudioRecord won't re-open in the
 * same process. So when restarts fail to revive capture for [escalateAfterMs], the
 * watchdog escalates via [onUnrecoverable] (a process/OS restart) — the only thing
 * that actually recovers the wedge (confirmed: SoH kept flowing but audio stayed
 * dead 33 min on the Patrick S8s until a reboot). A healthy device never escalates.
 */
class AudioWatchdog(
    private val producer: AudioFrameProducer,
    private val intervalMs: Long = 15_000,
    private val frameStallThresholdMs: Long = 12_000,
    private val escalateAfterMs: Long = 150_000,   // 2.5 min of failed in-process restarts
    // PROACTIVE recorder recycle: on a hot/throttled S8 the AudioRecord read loop
    // can fall behind, so samples are read late and stamped late — a chronic,
    // GROWING delivery latency the reactive restart never catches (frames still
    // flow). Recreating the recorder on this cadence drains the read-backlog and
    // resets HAL drift before it accumulates. 0 = disabled. (The clock is resynced
    // on the same hourly cadence by TimeSync, completing the classic fix.)
    private val recycleIntervalMs: Long = 3_600_000,   // 1 h
    private val onUnrecoverable: () -> Unit = {}
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var job: Job? = null
    private var frameObserverJob: Job? = null
    private var lastFrameAtMs: Long = 0
    private var lastRecycleMs: Long = 0
    // When capture first went continuously dead (0 = healthy). NOT reset by a
    // restart ATTEMPT — only when a real frame arrives — so it measures true death.
    private var deadSinceMs: Long = 0

    private val _restartCount = MutableStateFlow(0)
    val restartCount: StateFlow<Int> = _restartCount.asStateFlow()
    private val _escalationCount = MutableStateFlow(0)
    val escalationCount: StateFlow<Int> = _escalationCount.asStateFlow()
    private val _recycleCount = MutableStateFlow(0)
    val recycleCount: StateFlow<Int> = _recycleCount.asStateFlow()

    fun start() {
        if (job?.isActive == true) return
        lastFrameAtMs = System.currentTimeMillis()
        lastRecycleMs = System.currentTimeMillis()

        frameObserverJob = scope.launch {
            producer.frames.collect { lastFrameAtMs = System.currentTimeMillis() }
        }

        job = scope.launch {
            while (isActive) {
                delay(intervalMs)
                val now = System.currentTimeMillis()
                val active = producer.isActive.value
                val sinceFrame = now - lastFrameAtMs
                if (active && sinceFrame <= frameStallThresholdMs) {
                    deadSinceMs = 0            // frames flowing — healthy
                    // Proactive recycle only when healthy (a stall recreates anyway).
                    if (recycleIntervalMs > 0 && now - lastRecycleMs >= recycleIntervalMs) {
                        Log.i(TAG, "proactive recorder recycle (drain read-backlog; interval=${recycleIntervalMs}ms)")
                        runCatching { producer.stop() }
                        runCatching { producer.start() }
                        _recycleCount.value = _recycleCount.value + 1
                        lastRecycleMs = now
                        lastFrameAtMs = now      // grace for the fresh recorder before the stall check
                    }
                    continue
                }
                if (deadSinceMs == 0L) deadSinceMs = now
                lastRecycleMs = now              // a recovery restart is itself a recycle
                val deadMs = now - deadSinceMs
                Log.w(TAG, "capture not producing (active=$active, sinceFrame=${sinceFrame}ms, dead=${deadMs}ms) — restarting")
                runCatching { producer.stop() }
                runCatching { producer.start() }
                _restartCount.value = _restartCount.value + 1
                // In-process restarts have failed for too long -> mic/HAL wedge.
                if (deadMs >= escalateAfterMs) {
                    Log.e(TAG, "capture UNRECOVERABLE ${deadMs}ms — escalating (process/OS restart)")
                    _escalationCount.value = _escalationCount.value + 1
                    deadSinceMs = now         // restart the escalation timer
                    runCatching { onUnrecoverable() }
                }
            }
        }
    }

    fun stop() {
        job?.cancel()
        job = null
        frameObserverJob?.cancel()
        frameObserverJob = null
    }

    companion object {
        private const val TAG = "AudioWatchdog"
    }
}
