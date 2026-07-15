package com.connectivity.monitor

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.util.TypedValue
import android.view.Gravity
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import com.connectivity.monitor.databinding.ActivityMainBinding
import com.connectivity.monitor.identity.DeviceIdentity
import com.google.android.material.card.MaterialCardView
import java.util.Locale

/**
 * DevCheck-style health dashboard. Reads the monitor's live SoH map and renders
 * grouped cards, refreshing every 2 s while on screen (and only while on screen —
 * it stops in onPause, so an idle screen costs nothing). Shows exactly what the
 * monitor reports; there is nothing else here (no mic, no capture, no map).
 */
class MainActivity : AppCompatActivity() {

    private lateinit var b: ActivityMainBinding
    private val handler = Handler(Looper.getMainLooper())
    private val ticker = object : Runnable {
        override fun run() { render(); handler.postDelayed(this, 2_000) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        b = ActivityMainBinding.inflate(layoutInflater)
        setContentView(b.root)
        MonitorService.start(this)
        requestDozeExemption()
        requestLocationPermission()
    }

    /** Ask for location so a fixed monitor can report its position (and auto-pair
     *  to its co-located gov station). Best-effort: on a headless/kiosk phone the
     *  dialog may never be seen, in which case Knox policy can grant it instead —
     *  the service runs fine without it (data-only, no crash) until then. */
    private fun requestLocationPermission() = runCatching {
        val fine = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION)
        val coarse = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_COARSE_LOCATION)
        if (fine != PackageManager.PERMISSION_GRANTED && coarse != PackageManager.PERMISSION_GRANTED) {
            // Result is ignored here: the service re-checks the permission every
            // heartbeat and upgrades its foreground type + starts fixes when granted.
            ActivityCompat.requestPermissions(
                this,
                arrayOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION),
                REQ_LOCATION,
            )
        }
    }

    override fun onResume() { super.onResume(); handler.post(ticker) }
    override fun onPause() { super.onPause(); handler.removeCallbacks(ticker) }

    /** Ask to be exempt from Doze so the monitor can stay alive long enough to
     *  witness the overheating shutdown cascade. One-shot, best-effort. */
    private fun requestDozeExemption() = runCatching {
        val pm = getSystemService(POWER_SERVICE) as? PowerManager ?: return@runCatching
        if (!pm.isIgnoringBatteryOptimizations(packageName)) {
            startActivity(
                Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName"))
            )
        }
    }

    private fun render() {
        val soh = MonitorService.latestSoh
        val id = runCatching { DeviceIdentity.get(this).deviceId }.getOrDefault("—")
        b.valueDevice.text = id

        val now = System.currentTimeMillis()
        val age = if (MonitorService.lastUploadMs > 0) (now - MonitorService.lastUploadMs) / 1000 else -1L
        val (label, colorRes) = when {
            soh == null || age < 0 -> "Connecting…" to R.color.status_gray
            (soh["thermalState"] as? String)?.uppercase(Locale.US)?.let { it != "NOMINAL" && it != "NONE" } == true ->
                "Reporting — thermal ${soh["thermalState"]}" to R.color.status_yellow
            // Idle cadence is up to 5 min, so allow a couple of missed beats before
            // calling it offline (it bursts to 45 s when hot anyway).
            age <= 660 -> "Online — reporting" to R.color.status_green
            else -> "Offline — buffering" to R.color.status_red
        }
        val color = ContextCompat.getColor(this, colorRes)
        b.headerStatus.text = label
        b.headerStatus.setTextColor(color)
        b.statusDot.backgroundTintList = ColorStateList.valueOf(color)
        b.valueSub.text = "${BuildConfig.VERSION_NAME} · " +
            (if (age >= 0) "last report ${age}s ago" else "no report yet") +
            (if (MonitorService.spoolCount > 0) " · ${MonitorService.spoolCount} spooled" else "")

        b.cards.removeAllViews()
        if (soh == null) return
        val shown = HashSet<String>()
        for ((title, keys) in SECTIONS) {
            val rows = keys.filter { soh.containsKey(it) }
            if (rows.isEmpty()) continue
            val card = newCard(title)
            for (k in rows) { addRow(card, LABELS[k] ?: k, format(k, soh[k])); shown += k }
        }
        // Catch-all so nothing rich is ever hidden.
        val extras = soh.keys.filter { it !in shown && it !in HIDDEN }.sorted()
        if (extras.isNotEmpty()) {
            val card = newCard("Other")
            for (k in extras) addRow(card, k, format(k, soh[k]))
        }
    }

    // ---- dynamic card / row builders ----
    private fun newCard(title: String): LinearLayout {
        val card = MaterialCardView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = dp(12) }
            radius = dp(16).toFloat()
            cardElevation = 0f
            setCardBackgroundColor(ContextCompat.getColor(this@MainActivity, R.color.surface))
            strokeColor = ContextCompat.getColor(this@MainActivity, R.color.surface_line)
            strokeWidth = dp(1)
        }
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(18), dp(16), dp(18), dp(16))
        }
        col.addView(TextView(this).apply {
            text = title
            setTextColor(ContextCompat.getColor(this@MainActivity, R.color.accent))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            typeface = android.graphics.Typeface.DEFAULT_BOLD
            setPadding(0, 0, 0, dp(4))
        })
        card.addView(col)
        b.cards.addView(card)
        return col
    }

    private fun addRow(col: LinearLayout, key: String, value: String) {
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(6), 0, dp(6))
        }
        row.addView(TextView(this).apply {
            text = key
            setTextColor(ContextCompat.getColor(this@MainActivity, R.color.text_secondary))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
        })
        row.addView(TextView(this).apply {
            text = value
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            gravity = Gravity.END
            setTextColor(ContextCompat.getColor(this@MainActivity, R.color.text_primary))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
        })
        col.addView(row)
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    // ---- value formatting (DevCheck-ish) ----
    private fun format(key: String, v: Any?): String {
        if (v == null) return "—"
        return when (key) {
            "batteryTemperatureDeciC" -> "%.1f°C".format((v as Number).toDouble() / 10.0)
            "batteryVoltageMv" -> "%.3f V".format((v as Number).toDouble() / 1000.0)
            "batteryCurrentNowUa", "batteryCurrentAvgUa" -> "%.0f mA".format((v as Number).toDouble() / 1000.0)
            "batteryChargeCounterUah" -> "%.0f mAh".format((v as Number).toDouble() / 1000.0)
            "batteryPercent", "batteryGaugePct" -> "$v%"
            "batteryHealth" -> batteryHealth((v as? Number)?.toInt())
            "ramAvailBytes", "ramTotalBytes", "ramThresholdBytes", "freeDiskBytes" -> gb(v)
            "thermalHeadroom" -> "%.2f".format((v as Number).toDouble())
            "cpuTempC", "gpuTempC" -> "%.0f°C".format((v as Number).toDouble())
            "cpuUsagePercent" -> "%.0f%%".format((v as Number).toDouble())
            "bootUptimeMs", "serviceUptimeMs" -> uptime((v as Number).toLong())
            "latitude", "longitude" -> "%.6f".format((v as Number).toDouble())
            "altitude" -> "%.0f m".format((v as Number).toDouble())
            "locationAccuracyM" -> "±%.0f m".format((v as Number).toDouble())
            "locationFixAgeS" -> uptime((v as Number).toLong() * 1000)
            "thermalThrottleLog" -> (v as? Collection<*>)?.joinToString("\n") ?: v.toString()
            else -> v.toString()
        }
    }

    private fun gb(v: Any?): String {
        val n = (v as? Number)?.toDouble() ?: return v.toString()
        return if (n >= 1L shl 30) "%.2f GB".format(n / (1L shl 30)) else "%.0f MB".format(n / (1L shl 20))
    }

    private fun uptime(ms: Long): String {
        val s = ms / 1000; val d = s / 86_400; val h = (s % 86_400) / 3600; val m = (s % 3600) / 60
        return when { d > 0 -> "${d}d ${h}h ${m}m"; h > 0 -> "${h}h ${m}m"; else -> "${m}m ${s % 60}s" }
    }

    private fun batteryHealth(i: Int?): String = when (i) {
        2 -> "good"; 3 -> "overheat"; 4 -> "dead"; 5 -> "over-voltage"; 6 -> "failure"; 7 -> "cold"
        else -> i?.toString() ?: "—"
    }

    companion object {
        private const val REQ_LOCATION = 0x10C
        private val SECTIONS: List<Pair<String, List<String>>> = listOf(
            "Identity" to listOf("monitorType", "enrollmentId", "imei", "androidId", "appVersion", "deviceType"),
            "Battery" to listOf("batteryPercent", "batteryGaugePct", "charging", "batteryPlugged",
                "activelyCharging", "batteryCurrentNowUa", "batteryCurrentAvgUa", "batteryVoltageMv",
                "batteryTemperatureDeciC", "batteryHealth", "batteryChargeCounterUah", "batteryCycleCount"),
            "Thermal" to listOf("thermalState", "thermalHeadroom", "cpuTempC",
                "gpuTempC", "thermalLastThrottle", "thermalThrottleLog"),
            "Memory / CPU" to listOf("cpuUsagePercent", "ramAvailBytes", "ramTotalBytes", "ramLowMemory", "freeDiskBytes"),
            "Network" to listOf("networkType", "wifiRssiDbm", "cellDataGen", "cellRsrpDbm", "cellRsrqDb",
                "cellRssnrDb", "cellLevel", "cellRoaming"),
            "Location" to listOf("latitude", "longitude", "altitude", "locationAccuracyM", "locationFixAgeS"),
            "System" to listOf("osRelease", "sdkInt", "securityPatch", "knoxVersion", "bootUptimeMs",
                "serviceUptimeMs", "dozeExempt"),
        )
        private val LABELS: Map<String, String> = mapOf(
            "monitorType" to "type", "enrollmentId" to "enrollment id", "imei" to "IMEI",
            "androidId" to "Android ID", "appVersion" to "app", "deviceType" to "model",
            "batteryPercent" to "level", "batteryGaugePct" to "fuel gauge", "charging" to "on power",
            "batteryPlugged" to "plugged (raw)", "activelyCharging" to "actively charging",
            "batteryCurrentNowUa" to "current now", "batteryCurrentAvgUa" to "current avg",
            "batteryVoltageMv" to "voltage", "batteryTemperatureDeciC" to "temp", "batteryHealth" to "health",
            "batteryChargeCounterUah" to "charge counter", "batteryCycleCount" to "cycles",
            "thermalState" to "status", "thermalHeadroom" to "headroom",
            "cpuTempC" to "cpu temp", "gpuTempC" to "gpu temp", "thermalLastThrottle" to "last throttle",
            "thermalThrottleLog" to "throttle log", "cpuUsagePercent" to "cpu", "ramAvailBytes" to "ram free",
            "ramTotalBytes" to "ram total", "ramLowMemory" to "low memory", "freeDiskBytes" to "disk free",
            "networkType" to "network", "wifiRssiDbm" to "wifi rssi", "cellDataGen" to "cell gen",
            "cellRsrpDbm" to "rsrp", "cellRsrqDb" to "rsrq", "cellRssnrDb" to "sinr", "cellLevel" to "bars",
            "cellRoaming" to "roaming", "osRelease" to "android", "sdkInt" to "sdk",
            "securityPatch" to "patch", "knoxVersion" to "knox", "bootUptimeMs" to "boot uptime",
            "serviceUptimeMs" to "service uptime", "dozeExempt" to "doze exempt",
            "latitude" to "lat", "longitude" to "lon", "altitude" to "altitude",
            "locationAccuracyM" to "accuracy", "locationFixAgeS" to "fix age",
        )
        // Fields surfaced elsewhere (header) or noise — kept out of the catch-all.
        private val HIDDEN = setOf("deviceId", "ts", "at", "sohReportedAtMs", "appVersionCode", "lastCrash")
    }
}
