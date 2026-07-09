// GENERATED COPY of phone/.../time/TimeSync.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.time

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress

/**
 * Corrected wall-clock for burst timestamps on a WiFi-only fleet.
 *
 * Android's automatic clock comes from *cellular* NITZ, not WiFi — so a WiFi-only
 * S8 free-runs on its RTC and drifts seconds. This does a small SNTP query over
 * WiFi at startup and then **hourly**, caching (true time, elapsedRealtime base);
 * `nowMs()` then serves ntpTrue + (elapsedRealtime − base) — monotonic-based, so
 * it's immune to the wall clock being changed mid-session and costs one
 * subtraction per burst (no per-burst network).
 *
 * **WiFi only.** The sync runs only while on WiFi, and `nowMs()` applies the
 * correction only while on WiFi; on cellular we trust the system clock (NITZ
 * keeps it right) and fall back to `System.currentTimeMillis()`.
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
                if (onWifi()) {
                    runCatching { syncOnce() }.onFailure {
                        Log.w(TAG, "SNTP sync failed: ${it.message}")
                    }
                }
                delay(SYNC_INTERVAL_MS)  // hourly
            }
        }
    }

    fun stop() = scope.cancel()

    /** Corrected epoch ms while a WiFi sync is active AND we're on WiFi; else raw
     *  System.currentTimeMillis() (on cellular, NITZ already keeps it correct). */
    fun nowMs(): Long {
        if (haveSync && onWifi()) {
            return syncTrueMs + (SystemClock.elapsedRealtime() - syncBaseElapsed)
        }
        return System.currentTimeMillis()
    }

    private fun onWifi(): Boolean {
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
            ?: return false
        val caps = cm.getNetworkCapabilities(cm.activeNetwork) ?: return false
        return caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
    }

    private fun syncOnce() {
        val trueMs = sntpQuery(ntpHost)
        syncTrueMs = trueMs
        syncBaseElapsed = SystemClock.elapsedRealtime()
        haveSync = true
        val skewMs = trueMs - System.currentTimeMillis()
        Log.i(TAG, "SNTP synced via $ntpHost; device-clock skew = $skewMs ms")
        if (kotlin.math.abs(skewMs) > CLOCK_CORRECT_THRESHOLD_MS) {
            val correctedNow = syncTrueMs + (SystemClock.elapsedRealtime() - syncBaseElapsed)
            onLargeSkew?.invoke(correctedNow)
        }
    }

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
        private const val SYNC_INTERVAL_MS = 3_600_000L      // hourly
        private const val CLOCK_CORRECT_THRESHOLD_MS = 2_000L
        private const val SOCKET_TIMEOUT_MS = 5_000
        private const val NTP_PORT = 123
        private const val NTP_UNIX_OFFSET_SEC = 2_208_988_800L  // 1900 -> 1970
    }
}
