package com.stillhouse.sensor.detect

import android.util.Log
import com.stillhouse.sensor.StillhouseConfig
import com.stillhouse.sensor.audio.RingBuffer
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * The sliding-window scoring loop: every HOP_MS (= WINDOW_MS / 2 = 4.1 s) it
 * pulls the newest WINDOW_MS (8.2 s) from the ring, scores it with the Specter
 * detector, and hands the result to [onResult] (the Distiller).
 *
 * If a `score()` runs long (thermal throttle on old hardware), the loop does NOT
 * pile up — it always scores the *latest* window on the next tick and logs when
 * it falls behind the hop budget, so a slow detector degrades to a longer
 * effective hop rather than an unbounded backlog. This is the duty-cycle-aware
 * behaviour the G8 needs.
 */
class DetectorHarness(
    private val ring: RingBuffer,
    private val detector: SpecterDetector,
    private val onResult: (DetectionResult) -> Unit,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var job: Job? = null

    fun start() {
        if (job?.isActive == true) return
        job = scope.launch {
            while (isActive) {
                val t0 = System.currentTimeMillis()
                val slice = ring.latestSlice(StillhouseConfig.WINDOW_MS)
                if (slice != null) {
                    try {
                        val r = detector.score(slice.pcm, slice.sampleRate, slice.startCapturedMs)
                        onResult(r)
                    } catch (t: Throwable) {
                        Log.e(TAG, "score error", t)
                    }
                }
                val elapsed = System.currentTimeMillis() - t0
                val sleep = StillhouseConfig.HOP_MS - elapsed
                if (sleep > 0) delay(sleep)
                else Log.w(TAG, "detector over hop budget by ${-sleep}ms (throttling? longer effective hop)")
            }
        }
    }

    fun stop() { job?.cancel(); job = null }

    companion object { private const val TAG = "DetectorHarness" }
}
