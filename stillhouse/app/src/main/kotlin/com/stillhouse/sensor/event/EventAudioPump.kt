package com.stillhouse.sensor.event

import android.content.Context
import android.util.Log
import com.stillhouse.sensor.StillhouseConfig
import com.stillhouse.sensor.audio.RingBuffer
import com.stillhouse.sensor.location.LocationProvider
import com.stillhouse.sensor.net.AudioBurstSender
import com.stillhouse.sensor.net.EventUploadQueue
import com.stillhouse.sensor.stream.FlacEncoder

/**
 * Turns the Distiller's [Distiller.Sink.onAudioRequest] range requests into 5 s
 * FLAC bursts pulled from the [RingBuffer] and handed to the [EventUploadQueue]
 * (audio lane). Keyed per event by a cursor:
 *
 *  - a request for a NEW event id sets the cursor to its start (first−60 s),
 *  - subsequent requests only advance the target-through (the growing tail),
 *  - [pump] extracts contiguous 5 s bursts from the cursor up to
 *    min(targetThrough, newest-in-ring) — so the tail after the last detection
 *    is uploaded as soon as the ring captures it, never before.
 *
 * If the cursor ever falls out of the ring (very long event + very slow uplink),
 * the extract clamps to what's resident and the cursor jumps forward with a
 * logged gap — audio at rest in the ring is bounded, and detection messages
 * (which matter most) are on the priority lane regardless.
 */
class EventAudioPump(
    private val context: Context,
    private val ring: RingBuffer,
    private val queue: EventUploadQueue,
    private val location: LocationProvider?,
) : Distiller.Sink {

    private val flac = FlacEncoder(StillhouseConfig.SAMPLE_RATE_HZ)
    private val burstMs = StillhouseConfig.BURST_MS.toLong()
    private val lock = Any()

    private var eventId: String = ""
    private var cursorMs = 0L
    private var targetThroughMs = 0L
    private var seq = 0L

    // Liveness counters for SoH — the audio path used to fail with zero
    // externally-visible signal; these make "is event audio flowing" remotely
    // observable on the Sensors page.
    @Volatile var pumpedBursts = 0L; private set
    @Volatile var gapsSkipped = 0L; private set
    @Volatile var lastPumpMs = 0L; private set
    @Volatile var armedCount = 0L; private set
    @Volatile var pumpErrors = 0L; private set
    @Volatile var lastPumpError = ""; private set

    /** One-line internal state for SoH — lets the pump be debugged remotely. */
    fun debugState(): String = synchronized(lock) {
        "evt=${if (eventId.isEmpty()) "-" else eventId} cur=$cursorMs tgt=$targetThroughMs " +
        "newest=${ring.newestMs()} pumped=$pumpedBursts gaps=$gapsSkipped armed=$armedCount " +
        "errs=$pumpErrors${if (lastPumpError.isNotEmpty()) " last=" + lastPumpError else ""}"
    }

    // Messages are forwarded straight to the priority lane.
    override fun onMessage(msg: EventMessage) = queue.enqueueMessage(msg)

    override fun onAudioRequest(eventId: String, fromMs: Long, toMs: Long) {
        synchronized(lock) {
            if (eventId != this.eventId) {
                this.eventId = eventId
                cursorMs = fromMs
                armedCount++
                Log.i(TAG, "audio pump armed for $eventId from ${fromMs}")
            }
            if (toMs > targetThroughMs) targetThroughMs = toMs
        }
    }

    /** Extract + enqueue any bursts now available. Call on a short timer (~1 s). */
    fun pump() {
        val loc = location?.state?.value
        while (true) {
            val (from, to) = synchronized(lock) {
                if (eventId.isEmpty()) return
                val end = cursorMs + burstMs
                if (end > targetThroughMs || end > ring.newestMs()) return  // not available yet
                cursorMs to end
            }
            val slice = ring.extract(from, to)
            if (slice == null) {
                // Requested range fully scrolled out — skip it forward.
                synchronized(lock) { cursorMs += burstMs }
                gapsSkipped++
                Log.w(TAG, "audio gap: [$from,$to] not resident, skipping")
                continue
            }
            // If the ring only had part (start scrolled), realign the cursor to it.
            if (slice.startCapturedMs > from + 50) {
                Log.w(TAG, "audio gap: wanted $from, got ${slice.startCapturedMs}")
            }
            // A failure on ONE burst must never wedge the pump at that cursor
            // forever (it did — encode/enqueue threw, the service retried the
            // same burst every second, and event audio silently stopped). Record
            // the error for SoH, advance past the burst, keep going.
            try {
                val pcmBytes = shortsToBytesLe(slice.pcm)
                val (payload, codec) = flac.encode(pcmBytes)
                queue.enqueueAudio(
                    AudioBurstSender.Burst(
                        flac = payload, sequence = seq++,
                        capturedMs = slice.startCapturedMs,
                        sampleRate = slice.sampleRate,
                        durationMs = ((slice.pcm.size * 1000L) / slice.sampleRate).toInt(),
                        codec = if (codec.isBlank()) "pcm16" else codec,
                        lat = loc?.latitude, lon = loc?.longitude, alt = loc?.altitude,
                    )
                )
            } catch (t: Throwable) {
                pumpErrors++
                lastPumpError = t.toString().take(140)
                Log.e(TAG, "burst [$from,$to] failed; skipping past it", t)
                synchronized(lock) { cursorMs += burstMs }
                continue
            }
            synchronized(lock) { cursorMs += burstMs }
            pumpedBursts++
            lastPumpMs = System.currentTimeMillis()
            if (pumpedBursts % 12 == 1L) Log.i(TAG, "event audio flowing: $pumpedBursts bursts enqueued")
        }
    }

    private fun shortsToBytesLe(src: ShortArray): ByteArray {
        val out = ByteArray(src.size * 2)
        var b = 0
        for (s in src) { out[b] = (s.toInt() and 0xFF).toByte(); out[b + 1] = ((s.toInt() shr 8) and 0xFF).toByte(); b += 2 }
        return out
    }

    companion object { private const val TAG = "EventAudioPump" }
}
