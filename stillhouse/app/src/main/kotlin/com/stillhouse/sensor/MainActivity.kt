package com.stillhouse.sensor

import android.content.Intent
import android.content.IntentFilter
import android.content.res.ColorStateList
import android.os.BatteryManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.view.WindowManager
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.stillhouse.sensor.config.AppConfig
import com.stillhouse.sensor.databinding.ActivityMainBinding
import com.stillhouse.sensor.health.DeviceHealthSnapshot
import com.stillhouse.sensor.identity.DeviceIdentity
import com.stillhouse.sensor.identity.EnrollmentProvisioner
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Edge-sensor status screen — a styled dark Material layout (cards, colored
 * status header, telemetry rows), same field set as Bonded adapted to the edge
 * flow. Live: re-read on [onResume] + every second while visible, so an adopted
 * codeword shows immediately. Destination stays concealed (no ingest URL).
 */
class MainActivity : AppCompatActivity() {

    private lateinit var b: ActivityMainBinding
    private val handler = Handler(Looper.getMainLooper())
    private val upSinceFmt = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)
    private val ticker = object : Runnable {
        override fun run() { render(); handler.postDelayed(this, 1_000) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)  // attended kiosk
        b = ActivityMainBinding.inflate(layoutInflater)
        setContentView(b.root)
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

        b.valueDevice.text = id
        val (label, colorRes) = headerState(st, lastUpAge)
        val color = ContextCompat.getColor(this, colorRes)
        b.headerStatus.text = label
        b.headerStatus.setTextColor(color)
        b.statusDot.backgroundTintList = ColorStateList.valueOf(color)

        b.valueDetector.text = (st?.edgePhase ?: "starting…") +
            if (st?.captureEnabled == false) "  (paused)" else ""
        b.valueDataSent.text = "${st?.sentCount ?: 0} events" +
            (st?.spoolKb?.let { if (it > 0) " · spool ${it} KB" else "" } ?: "") +
            (st?.pendingMsgs?.let { if (it > 0) " · $it queued" else "" } ?: "")
        b.valueLastUpload.text = if (lastUpAge >= 0) "${lastUpAge}s ago" else "never"
        b.valueUpSince.text = upSinceFmt.format(Date(now - elapsed))
        b.valueUptime.text = formatUptime(elapsed)
        // On-power = a charger is plugged in (⚡), even if a battery-protection cap
        // (~80%) has the OS reporting NOT_CHARGING — matches the SoH `charging` field.
        val plugged = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            ?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0
        b.valueBattery.text =
            (if (pct >= 0) String.format(Locale.US, "%d%%  ·  %.1f°C", pct, tempC) else "—") +
            (if (plugged != 0) "  ⚡ charging" else "  · on battery")
        b.valueVersion.text = "${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})"
        b.valueEnrollment.text = enrollment(id)
    }

    /** Streaming/Connecting analog for an edge sensor -> (label, colorRes). */
    private fun headerState(st: StillhouseService.Status?, lastUpAge: Long): Pair<String, Int> = when {
        st == null || lastUpAge < 0 -> "Connecting…" to R.color.status_gray
        st.edgePhase == "EVENT" -> "Detecting — uploading" to R.color.status_green
        lastUpAge <= 150 -> "Online — armed" to R.color.status_green
        else -> "Offline — no uplink" to R.color.status_red
    }

    /** Enrollment state + the kid-derived readback the admin matches on Pending
     *  Phones before approving (same scheme as Bonded). */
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
