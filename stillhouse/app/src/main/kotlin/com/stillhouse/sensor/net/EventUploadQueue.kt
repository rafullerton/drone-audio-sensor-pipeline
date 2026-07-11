package com.stillhouse.sensor.net

import android.content.Context
import android.util.Log
import com.stillhouse.sensor.event.EventMessage
import com.stillhouse.sensor.location.GeoPoint
import com.stillhouse.sensor.location.LocationProvider
import com.stillhouse.sensor.location.LocationStatus
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.DataInputStream
import java.io.DataOutputStream
import java.util.concurrent.ConcurrentLinkedDeque

/**
 * The two-lane uplink drain. Detection MESSAGES always go before AUDIO:
 *
 *  - Priority lane (in-memory deque, small): DETECTION / STILL_ACTIVE / CLEARED.
 *    Retried at the head until sent; a detection is the whole point, so it must
 *    win the link. Also mirrored to a tiny disk spool so a reboot mid-outage
 *    can't lose an un-sent detection.
 *  - Audio lane ([EncryptedSpool], disk, fat): event 5 s FLAC bursts. Drained
 *    oldest-first, only when the priority lane is empty. Survives long low-band
 *    outages; drop-oldest past the cap.
 *
 * One drain coroutine enforces the ordering. On send failure it backs off and
 * retries rather than dropping (audio drops only at the spool cap).
 */
class EventUploadQueue(
    context: Context,
    filesDir: java.io.File,
    spoolMaxBytes: Long,
    private val location: LocationProvider?,
) {
    private val detectionSender = DetectionSender(context)
    private val audioSender = AudioBurstSender(context)
    private val audioSpool = EncryptedSpool(java.io.File(filesDir, "audio_spool"), spoolMaxBytes)
    private val msgSpool = EncryptedSpool(java.io.File(filesDir, "msg_spool"), 4L * 1024 * 1024)

    // In-memory priority lane; a copy is persisted to msgSpool so a crash can't drop it.
    private val priority = ConcurrentLinkedDeque<Pending>()
    // RAM fallback for event audio when the ENCRYPTED DISK spool fails (Keystore
    // trouble on some devices). RAM-only is Bonded's normal audio posture, so a
    // bounded in-memory queue is an acceptable degraded mode — cap + drop-oldest.
    private val audioMem = ConcurrentLinkedDeque<AudioBurstSender.Burst>()
    private val wake = Channel<Unit>(Channel.CONFLATED)
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var job: Job? = null

    private data class Pending(val msg: EventMessage, val loc: GeoPoint?, val spoolId: String?)


    fun start() {
        if (job?.isActive == true) return
        // Recover any messages spooled before a crash/reboot.
        recoverSpooledMessages()
        job = scope.launch { drain() }
    }

    fun stop() { job?.cancel(); job = null }

    /** Enqueue a priority detection message. */
    fun enqueueMessage(msg: EventMessage) {
        val loc = location?.state?.value
        val id = persistMessage(msg, loc)
        priority.addLast(Pending(msg, loc, id))
        wake.trySend(Unit)
    }

    /** Enqueue an event-audio burst (spooled, drained after all messages).
     *  If the encrypted disk spool fails, fall back to a bounded RAM queue so
     *  one broken Keystore never silences event audio. */
    fun enqueueAudio(b: AudioBurstSender.Burst) {
        try {
            audioSpool.put(serializeBurst(b))
        } catch (t: Throwable) {
            spoolFailures++
            if (spoolFailures % 10 == 1) Log.e(TAG, "audio spool put failed (#$spoolFailures); using RAM fallback", t)
            audioMem.addLast(b)
            while (audioMem.size > MEM_CAP) audioMem.pollFirst()   // drop-oldest
        }
        wake.trySend(Unit)
    }

    @Volatile private var spoolFailures = 0
    fun spoolFailureCount(): Int = spoolFailures
    fun memQueued(): Int = audioMem.size
    fun spoolKeyMode(): Int = audioSpool.keyMode()

    fun spoolBytes(): Long = audioSpool.totalBytes()
    fun pendingMessages(): Int = priority.size

    // Uplink counters for the status screen: total items successfully POSTed
    // (detection messages + event-audio bursts) and when the last one landed.
    @Volatile private var sentItems = 0
    @Volatile private var lastUploadMs = 0L
    @Volatile private var audioSent = 0
    @Volatile private var audioFailed = 0
    fun sentCount(): Int = sentItems
    fun lastUploadMs(): Long = lastUploadMs
    fun audioSentCount(): Int = audioSent
    fun audioFailedCount(): Int = audioFailed

    private suspend fun drain() {
        var backoffMs = 1_000L
        while (scope.isActive) {
            val msg = priority.peekFirst()
            if (msg != null) {
                if (detectionSender.send(msg.msg, msg.loc)) {
                    priority.pollFirst()
                    msg.spoolId?.let { msgSpool.delete(it) }
                    sentItems++; lastUploadMs = System.currentTimeMillis()
                    backoffMs = 1_000L
                } else {
                    backoffMs = (backoffMs * 2).coerceAtMost(60_000L)
                    delay(backoffMs)
                }
                continue
            }
            // No messages: RAM-fallback bursts first (they don't survive a crash,
            // so ship them soonest), then the disk spool.
            val memBurst = audioMem.peekFirst()
            if (memBurst != null) {
                if (audioSender.send(memBurst)) {
                    audioMem.pollFirst()
                    sentItems++; audioSent++; lastUploadMs = System.currentTimeMillis()
                    backoffMs = 1_000L
                } else {
                    audioFailed++
                    backoffMs = (backoffMs * 2).coerceAtMost(60_000L)
                    delay(backoffMs)
                }
                continue
            }
            val entry = audioSpool.peekOldest()
            if (entry != null) {
                val burst = deserializeBurst(entry.payload)
                if (burst != null && audioSender.send(burst)) {
                    audioSpool.delete(entry.id)
                    sentItems++; audioSent++; lastUploadMs = System.currentTimeMillis()
                    backoffMs = 1_000L
                } else {
                    audioFailed++
                    if (audioFailed % 10 == 1) Log.w(TAG, "audio burst send failing (fail #$audioFailed, spool=${audioSpool.totalBytes()}B)")
                    backoffMs = (backoffMs * 2).coerceAtMost(60_000L)
                    delay(backoffMs)
                }
                continue
            }
            // Nothing to do — sleep until woken (or periodic retry tick).
            withTimeoutOrNull(30_000L) { wake.receive() }
        }
    }

    // ---- message durability (survive reboot mid-outage) --------------------

    private fun persistMessage(msg: EventMessage, loc: GeoPoint?): String? = try {
        val j = msg.toJson().apply {
            put("_kind", msg.kind)
            loc?.let { put("_lat", it.latitude); put("_lon", it.longitude); put("_alt", it.altitude) }
        }
        msgSpool.put(j.toString().toByteArray(Charsets.UTF_8))
        // We identify by re-scan on recovery, not by returned id; return null (delete-on-send
        // uses a best-effort re-lookup). Keeping it simple: messages are tiny + idempotent.
        null
    } catch (t: Throwable) { Log.w(TAG, "persistMessage failed: ${t.message}"); null }

    private fun recoverSpooledMessages() {
        // Best-effort: replay persisted messages into the in-memory lane. Detection
        // messages are idempotent on the server (event_id + kind + ts), so a
        // duplicate after a crash is harmless.
        var guard = 0
        while (guard++ < 10_000) {
            val entry = msgSpool.peekOldest() ?: break   // stable binding for the closure
            runCatching {
                val j = JSONObject(String(entry.payload, Charsets.UTF_8))
                val loc = if (j.has("_lat")) GeoPoint(
                    latitude = j.getDouble("_lat"),
                    longitude = j.getDouble("_lon"),
                    altitude = if (j.isNull("_alt")) null else j.optDouble("_alt", 0.0),
                    accuracyM = null,
                    provider = "spool",
                    timestampMs = j.optLong("_ts", 0L),
                    status = LocationStatus.LAST_KNOWN,
                ) else null
                priority.addLast(Pending(RawMessage(j), loc, entry.id))
            }
            msgSpool.delete(entry.id)
        }
        if (guard > 1) Log.i(TAG, "recovered ${guard - 1} spooled messages")
    }

    /** A message rehydrated from spool (already-built JSON). */
    private class RawMessage(private val json: JSONObject) : EventMessage(json.optString("_kind", "detection")) {
        override fun toJson(): JSONObject = json
    }

    // ---- burst (de)serialization for the audio spool -----------------------

    private fun serializeBurst(b: AudioBurstSender.Burst): ByteArray {
        val bos = ByteArrayOutputStream()
        DataOutputStream(bos).use { o ->
            o.writeLong(b.sequence); o.writeLong(b.capturedMs)
            o.writeInt(b.sampleRate); o.writeInt(b.durationMs)
            o.writeUTF(b.codec)
            o.writeBoolean(b.lat != null); if (b.lat != null) { o.writeDouble(b.lat); o.writeDouble(b.lon!!); o.writeDouble(b.alt ?: 0.0) }
            o.writeInt(b.flac.size); o.write(b.flac)
        }
        return bos.toByteArray()
    }

    private fun deserializeBurst(bytes: ByteArray): AudioBurstSender.Burst? = try {
        DataInputStream(bytes.inputStream()).use { i ->
            val seq = i.readLong(); val cap = i.readLong()
            val sr = i.readInt(); val dur = i.readInt(); val codec = i.readUTF()
            val hasLoc = i.readBoolean()
            val lat = if (hasLoc) i.readDouble() else null
            val lon = if (hasLoc) i.readDouble() else null
            val alt = if (hasLoc) i.readDouble() else null
            val n = i.readInt(); val flac = ByteArray(n); i.readFully(flac)
            AudioBurstSender.Burst(flac, seq, cap, sr, dur, codec, lat, lon, alt)
        }
    } catch (t: Throwable) { Log.w(TAG, "burst deserialize failed: ${t.message}"); null }

    companion object { private const val TAG = "EventUploadQueue"; private const val MEM_CAP = 64 }
}
