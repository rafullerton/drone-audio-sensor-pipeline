package com.stillhouse.sensor

import android.app.Activity
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.graphics.Typeface
import android.widget.TextView
import com.stillhouse.sensor.config.AppConfig
import com.stillhouse.sensor.health.DeviceHealthSnapshot
import com.stillhouse.sensor.identity.DeviceIdentity
import com.stillhouse.sensor.identity.EnrollmentProvisioner
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Edge-sensor status screen — the same field set as Bonded (streaming state,
 * device name, data sent, last upload, up-since, uptime, version, battery/temp,
 * enrollment), adapted to the edge data flow. Re-read live on [onResume] +
 * every second while visible, so an adopted codeword shows immediately.
 *
 * Destination stays concealed: never shows the ingest URL / backend.
 */
class MainActivity : Activity() {

    private lateinit var tv: TextView
    private val handler = Handler(Looper.getMainLooper())
    private val upSinceFmt = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)
    private val ticker = object : Runnable {
        override fun run() { render(); handler.postDelayed(this, 1_000) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        tv = TextView(this).apply {
            textSize = 15f
            setPadding(48, 96, 48, 48)
            typeface = Typeface.MONOSPACE
        }
        setContentView(tv)
        StillhouseService.start(this)
    }

    override fun onResume() { super.onResume(); handler.post(ticker) }
    override fun onPause() { super.onPause(); handler.removeCallbacks(ticker) }

    private fun render() {
        val id = DeviceIdentity.get(this).deviceId
        val st = StillhouseService.status
        val now = System.currentTimeMillis()
        val lastUp = st?.lastUploadMs ?: 0L
        val lastUpAge = if (lastUp > 0) (now - lastUp) / 1000 else -1L
        val elapsed = SystemClock.elapsedRealtime()
        val (pct, tempC) = DeviceHealthSnapshot.batteryForUi(this)

        tv.text = buildString {
            appendLine(headerState(st, lastUpAge))
            appendLine()
            appendLine("Device       : $id")
            appendLine("Detector     : ${st?.edgePhase ?: "starting…"}" +
                if (st?.captureEnabled == false) "  (paused)" else "")
            appendLine("Data sent    : ${st?.sentCount ?: 0} events" +
                (st?.spoolKb?.let { if (it > 0) " · spool ${it} KB" else "" } ?: "") +
                (st?.pendingMsgs?.let { if (it > 0) " · $it queued" else "" } ?: ""))
            appendLine("Last upload  : " + if (lastUpAge >= 0) "${lastUpAge}s ago" else "never")
            appendLine("Up since     : ${upSinceFmt.format(Date(now - elapsed))}")
            appendLine("Total uptime : ${formatUptime(elapsed)}")
            appendLine("Version      : ${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})")
            appendLine("Battery/Temp : " +
                if (pct >= 0) String.format(Locale.US, "%d%%  ·  %.1f°C", pct, tempC) else "—")
            appendLine("Enrollment   : ${enrollment(id)}")
        }
    }

    /** Streaming/Connecting analog for an edge sensor. */
    private fun headerState(st: StillhouseService.Status?, lastUpAge: Long): String = when {
        st == null || lastUpAge < 0 -> "◒ Connecting…"
        st.edgePhase == "EVENT" -> "● Detecting — uploading"
        lastUpAge <= 150 -> "● Online — armed"
        else -> "○ Offline — no uplink ${lastUpAge}s"
    }

    /** Enrollment state + the kid-derived readback the admin matches on the
     *  Pending Phones page before approving (same scheme as Bonded). */
    private fun enrollment(id: String): String {
        val readback = runCatching {
            val kid = DeviceIdentity.get(this).kid()
            val hex = MessageDigest.getInstance("SHA-256")
                .digest(kid.toByteArray(Charsets.UTF_8))
                .joinToString("") { String.format(Locale.US, "%02x", it) }
                .take(8).uppercase(Locale.US)
            "${hex.take(4)}-${hex.drop(4)}"
        }.getOrElse { "—" }
        return when (AppConfig.get(this).lastConsumedOtp) {
            "" -> "Not enrolled · readback $readback"
            EnrollmentProvisioner.PENDING_SENTINEL -> "Pending approval · readback $readback"
            else -> "Active ($id) · readback $readback"
        }
    }

    private fun formatUptime(ms: Long): String {
        val s = ms / 1000
        val d = s / 86_400; val h = (s % 86_400) / 3600; val m = (s % 3600) / 60; val sec = s % 60
        return when {
            d > 0 -> String.format(Locale.US, "%dd %dh %dm %ds", d, h, m, sec)
            h > 0 -> String.format(Locale.US, "%dh %dm %ds", h, m, sec)
            else -> String.format(Locale.US, "%dm %ds", m, sec)
        }
    }
}
