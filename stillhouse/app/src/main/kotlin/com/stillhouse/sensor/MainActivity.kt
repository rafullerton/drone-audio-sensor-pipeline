package com.stillhouse.sensor

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.Typeface
import android.os.BatteryManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.widget.TextView
import com.stillhouse.sensor.identity.DeviceIdentity

/**
 * Edge-sensor status screen. Shows the ADOPTED device name + live edge status,
 * re-read on every [onResume] and refreshed every few seconds while visible — so
 * a device that adopted its codeword AFTER the screen first opened shows the new
 * name (the previous version read it once in onCreate and went stale).
 *
 * Destination stays concealed: it deliberately never shows the ingest URL /
 * backend (same rule as Bonded). This is operational status only.
 */
class MainActivity : Activity() {

    private lateinit var tv: TextView
    private val handler = Handler(Looper.getMainLooper())
    private val ticker = object : Runnable {
        override fun run() { render(); handler.postDelayed(this, 3_000) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        tv = TextView(this).apply {
            textSize = 16f
            setPadding(48, 96, 48, 48)
            typeface = Typeface.MONOSPACE
        }
        setContentView(tv)
        // Belt-and-suspenders with the Application start.
        StillhouseService.start(this)
    }

    override fun onResume() {
        super.onResume()
        handler.post(ticker)            // render now, then every 3 s while visible
    }

    override fun onPause() {
        super.onPause()
        handler.removeCallbacks(ticker)
    }

    private fun render() {
        val id = DeviceIdentity.get(this).deviceId
        val enrolled = !id.startsWith("DRONE-SENSOR")   // codeword adopted => active
        val st = StillhouseService.status
        tv.text = buildString {
            appendLine("Acoustic Monitor · ${BuildConfig.VERSION_NAME}")
            appendLine()
            appendLine("Device : $id")
            appendLine("Status : " + if (enrolled) "Enrolled — active" else "Provisioning — pending approval")
            appendLine()
            if (st != null) {
                appendLine("Detector : ${st.edgePhase}${if (st.captureEnabled) "" else "  (paused)"}")
                appendLine("Last score : corr ${"%.2f".format(st.correlation)}")
                appendLine("Uplink : ${st.pendingMsgs} queued · spool ${st.spoolKb} KB")
                appendLine("Updated : ${(System.currentTimeMillis() - st.atMs).coerceAtLeast(0) / 1000}s ago")
            } else {
                appendLine("Detector : starting…")
            }
            appendLine()
            appendLine(batteryLine())
        }
    }

    private fun batteryLine(): String {
        val bm = getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
        val pct = bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) ?: -1
        val batt = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val s = batt?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
        val charging = s == BatteryManager.BATTERY_STATUS_CHARGING || s == BatteryManager.BATTERY_STATUS_FULL
        val tempDeci = batt?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, -1) ?: -1
        val temp = if (tempDeci > 0) " · ${"%.1f".format(tempDeci / 10.0)}°C" else ""
        return "Battery : ${if (pct in 0..100) "$pct%" else "?"}${if (charging) " ⚡" else ""}$temp"
    }
}
