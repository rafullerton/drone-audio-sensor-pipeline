// GENERATED COPY of phone/.../time/TimeSync.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.time

import android.content.Context
import android.os.SystemClock
import android.util.Log
import com.connectivity.monitor.config.AppConfig
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Locale
import java.util.TimeZone

/**
 * Corrected wall-clock for burst / edge-detection timestamps on a WiFi-only fleet.
 *
 * Android's automatic clock comes from *cellular* NITZ, not WiFi — so a WiFi-only
 * device free-runs on its RTC and drifts. A field S8 ran ~62 s slow, which showed
 * up as a constant 62 s "detection latency" (captured_ms stamped 62 s behind true
 * time). This resyncs a true epoch at startup + hourly, caching (trueMs,
 * elapsedRealtime base); `nowMs()` then serves trueMs + (elapsedRealtime − base) —
 * monotonic-based, so it's immune to the wall clock being changed mid-session and
 * costs one subtraction per call (no per-burst network).
 *
 * **Time source: the ingest server's HTTP `Date` response header.** The device
 * already reaches the ingest host over HTTPS to deliver data, so this needs NO
 * external time host — outbound UDP/123 to time.google.com is blocked on the gov
 * network, which is exactly why the old SNTP-only path never synced and the skew
 * stood. SNTP is kept as a fallback for networks that allow it. The correction is
 * applied on ANY transport (the cloud clock is authoritative everywhere), not just
 * WiFi.
 */
class TimeSync(
    private val context: Context,
    private val ntpHost: String = "time.google.com",
    /** Called after a sync when the SYSTEM clock is off by more than
     *  [CLOCK_CORRECT_THRESHOLD_MS], with the corrected epoch ms. Hook for a
     *  device-owner build to hard-set the system clock (DPM.setTime); the
     *  internal corrected clock works either way. */
    private val onLargeSkew: ((correctedNowMs: Long) -> Unit)? = null,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    @Volatile private var syncTrueMs = 0L
    @Volatile private var syncBaseElapsed = 0L
    @Volatile private var haveSync = false

    fun start() {
        scope.launch {
            while (isActive) {
                runCatching { syncOnce() }.onFailure {
                    Log.w(TAG, "time sync failed: ${it.message}")
                }
                // Retry quickly until the first sync lands (else the RTC skew
                // stands for a whole hour); resync hourly once we have one.
                delay(if (haveSync) SYNC_INTERVAL_MS else RETRY_INTERVAL_MS)
            }
        }
    }

    fun stop() = scope.cancel()

    /** Corrected epoch ms once a sync has landed; else raw System.currentTimeMillis(). */
    fun nowMs(): Long {
        if (haveSync) {
            return syncTrueMs + (SystemClock.elapsedRealtime() - syncBaseElapsed)
        }
        return System.currentTimeMillis()
    }

    private fun syncOnce() {
        // Prefer the ingest server's HTTP Date (no external host); SNTP fallback.
        val trueMs = httpDateMs() ?: sntpQueryOrNull()
            ?: throw IOException("no reachable time source (HTTP Date + SNTP both failed)")
        syncTrueMs = trueMs
        syncBaseElapsed = SystemClock.elapsedRealtime()
        haveSync = true
        val skewMs = trueMs - System.currentTimeMillis()
        Log.i(TAG, "time synced; device-clock skew = $skewMs ms")
        if (kotlin.math.abs(skewMs) > CLOCK_CORRECT_THRESHOLD_MS) {
            onLargeSkew?.invoke(syncTrueMs + (SystemClock.elapsedRealtime() - syncBaseElapsed))
        }
    }

    /** True epoch ms from the ingest host's HTTP `Date` header (RFC 1123). A HEAD
     *  is enough — even a 401/404/405 response carries Date. Half the round trip is
     *  added (as SNTP does) to approximate receive-time. null on any failure. */
    private fun httpDateMs(): Long? {
        val url = AppConfig.get(context).ingestUrl
            .takeIf { it.startsWith("https://", ignoreCase = true) } ?: return null
        return runCatching {
            val conn = (URL(url).openConnection() as HttpURLConnection).apply {
                requestMethod = "HEAD"
                connectTimeout = SOCKET_TIMEOUT_MS
                readTimeout = SOCKET_TIMEOUT_MS
                instanceFollowRedirects = false
            }
            try {
                val t0 = SystemClock.elapsedRealtime()
                conn.responseCode                     // force the round trip
                val t3 = SystemClock.elapsedRealtime()
                val date = conn.getHeaderField("Date") ?: return@runCatching null
                val serverMs = parseHttpDate(date) ?: return@runCatching null
                serverMs + (t3 - t0) / 2
            } finally {
                conn.disconnect()
            }
        }.getOrNull()
    }

    private fun parseHttpDate(s: String): Long? = runCatching {
        SimpleDateFormat("EEE, dd MMM yyyy HH:mm:ss zzz", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("GMT")
        }.parse(s.trim())?.time
    }.getOrNull()

    private fun sntpQueryOrNull(): Long? = runCatching { sntpQuery(ntpHost) }.getOrNull()

    /** Minimal SNTP (RFC 4330): one UDP round-trip, returns true epoch ms (with a
     *  half-round-trip correction). */
    private fun sntpQuery(host: String): Long {
        DatagramSocket().use { sock ->
            sock.soTimeout = SOCKET_TIMEOUT_MS
            val addr = InetAddress.getByName(host)
            val buf = ByteArray(48)
            buf[0] = 0b00_100_011  // LI=0, VN=4, Mode=3 (client)
            val t0 = SystemClock.elapsedRealtime()
            sock.send(DatagramPacket(buf, buf.size, addr, NTP_PORT))
            sock.receive(DatagramPacket(buf, buf.size))
            val t3 = SystemClock.elapsedRealtime()
            // Transmit timestamp at bytes 40..47 (seconds, fraction); NTP epoch 1900.
            val secs = readUInt32(buf, 40)
            val frac = readUInt32(buf, 44)
            val ntpMs = (secs - NTP_UNIX_OFFSET_SEC) * 1000L + ((frac * 1000L) ushr 32)
            return ntpMs + (t3 - t0) / 2
        }
    }

    private fun readUInt32(b: ByteArray, i: Int): Long =
        ((b[i].toLong() and 0xff) shl 24) or ((b[i + 1].toLong() and 0xff) shl 16) or
            ((b[i + 2].toLong() and 0xff) shl 8) or (b[i + 3].toLong() and 0xff)

    companion object {
        private const val TAG = "TimeSync"
        private const val SYNC_INTERVAL_MS = 3_600_000L      // hourly resync
        private const val RETRY_INTERVAL_MS = 60_000L        // until first sync lands
        private const val CLOCK_CORRECT_THRESHOLD_MS = 2_000L
        private const val SOCKET_TIMEOUT_MS = 5_000
        private const val NTP_PORT = 123
        private const val NTP_UNIX_OFFSET_SEC = 2_208_988_800L  // 1900 -> 1970
    }
}
