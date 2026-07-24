// GENERATED COPY of phone/.../health/DeviceHealthSnapshot.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.health

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.TrafficStats
import android.net.wifi.WifiManager
import android.os.BatteryManager
import android.os.Build
import android.os.Environment
import android.os.PowerManager
import android.os.StatFs
import android.telephony.CellSignalStrength
import android.telephony.TelephonyManager
import androidx.core.content.ContextCompat
import com.stillhouse.sensor.BuildConfig
import com.stillhouse.sensor.config.AppConfig
import com.stillhouse.sensor.location.GeoPoint
import org.json.JSONObject
import java.io.File

/**
 * Builds a state-of-health telemetry payload as JSON, sent to IoT Hub as a
 * device-to-cloud message. Replaces the GCP proto DeviceHealth — the field set
 * matches the simulator's SoH so the admin/dashboard sees one schema across
 * sim and real devices.
 */
object DeviceHealthSnapshot {

    private data class CpuStats(val total: Long, val idle: Long)
    private var prevCpuStats: CpuStats? = null

    fun captureJson(
        context: Context,
        deviceId: String,
        droppedFrames: Int,
        reconnectCount: Int,
        framesSent: Long,
        lastSequence: Long,
        microphoneActive: Boolean,
        location: GeoPoint?,
        pendingCrash: JSONObject? = null,
    ): String {
        val battery = batteryStatus(context)
        val config = AppConfig.get(context)
        val o = JSONObject()
        o.put("deviceId", deviceId)
        o.put("ts", System.currentTimeMillis())
        o.put("appVersion", BuildConfig.VERSION_NAME)
        o.put("appVersionCode", BuildConfig.VERSION_CODE)
        o.put("deviceType", deviceType())
        o.put("framesSent", framesSent)
        o.put("lastSeq", lastSequence)
        o.put("droppedFrames", droppedFrames)
        o.put("reconnectCount", reconnectCount)
        o.put("microphoneActive", microphoneActive)
        o.put("batteryPercent", battery.percent)
        o.put("charging", battery.charging)
        o.put("batteryPlugged", battery.plugged)
        o.put("activelyCharging", battery.activelyCharging)
        o.put("batteryTemperatureDeciC", battery.temperatureDeciC)
        o.put("batteryVoltageMv", battery.voltageMv)
        o.put("batteryHealth", battery.health)
        o.put("thermalState", thermalState(context))
        o.put("networkType", networkType(context))
        o.put("cellularRssiDbm", cellularRssiDbm(context))
        o.put("wifiRssiDbm", wifiRssiDbm(context))
        o.put("freeDiskBytes", freeDiskBytes())
        o.put("txBytesCumulative", txBytesCumulative(context))
        o.put("lastRebootTimestampMs", config.lastRebootMs)
        o.put("lastRebootReason", config.lastRebootReason)
        cpuUsagePercent()?.let { o.put("cpuUsagePercent", it) }
        cpuTempC()?.let { o.put("cpuTempC", it) }
        gpuTempC()?.let { o.put("gpuTempC", it) }
        pendingCrash?.let { o.put("lastCrash", it) }
        if (location != null) {
            o.put("lat", location.latitude)
            o.put("lon", location.longitude)
            location.altitude?.let { o.put("altitude", it) }
            o.put("locationStatus", location.status.name.lowercase())
        }
        return o.toString()
    }

    /**
     * SoH subset for IoT Hub twin REPORTED properties (flat keys, like the
     * existing startup twin) — persistent + queryable by the admin without any
     * telemetry routing. Distinct from captureJson (the full D2C telemetry).
     */
    fun reportedSoh(
        context: Context,
        location: GeoPoint?,
        pendingCrash: JSONObject? = null,
        // Capture health — surfaced on the SIGNED SoH path so the admin can SEE
        // whether the mic is producing (a silent-audio failure was invisible here
        // before). captureActive=false or a climbing captureEscalations = trouble.
        captureActive: Boolean? = null,
        captureRestarts: Int? = null,
        captureEscalations: Int? = null,
        captureRecycles: Int? = null,
        // Physical mic in use: "wired-headset" = external 3.5mm mic, "builtin" =
        // on-board mic. Lets the admin show which units are on an external mic.
        audioInput: String? = null,
    ): Map<String, Any?> {
        val b = batteryStatus(context)
        return linkedMapOf<String, Any?>(
            "sohReportedAtMs" to System.currentTimeMillis(),
            "deviceType" to deviceType(),
            "captureActive" to captureActive,
            "captureRestarts" to captureRestarts,
            "captureEscalations" to captureEscalations,
            "captureRecycles" to captureRecycles,
            "audioInput" to audioInput,
            // App version for the admin Sensors/Registered page (was lost when SoH
            // moved off the IoT twin to the signed /v1/soh path).
            "appVersion" to BuildConfig.VERSION_NAME,
            "appVersionCode" to BuildConfig.VERSION_CODE,
            "batteryPercent" to b.percent,
            "charging" to b.charging,
            "batteryPlugged" to b.plugged,
            "activelyCharging" to b.activelyCharging,
            "batteryTemperatureDeciC" to b.temperatureDeciC,
            "batteryVoltageMv" to b.voltageMv,
            "batteryHealth" to b.health,
            "thermalState" to thermalState(context),
            "networkType" to networkType(context),
            "cellularRssiDbm" to cellularRssiDbm(context),
            "wifiRssiDbm" to wifiRssiDbm(context),
            "freeDiskBytes" to freeDiskBytes(),
            "cpuUsagePercent" to cpuUsagePercent(),
            "cpuTempC" to cpuTempC(),
            "gpuTempC" to gpuTempC(),
            "thermalZones" to thermalZonesDiag(),
            "lastCrash" to pendingCrash,
        ).apply {
            val config = AppConfig.get(context)
            // Reboot history + kiosk state + last OTA outcome on the LIVE signed
            // path (these were only on the dead IoT twin path before, so the admin
            // never saw them — that's why a stuck OTA / reboot was invisible).
            put("lastRebootTimestampMs", config.lastRebootMs)
            put("lastRebootReason", config.lastRebootReason)
            put("kioskEnabled", config.kioskEnabled)
            if (config.lastOtaPhase.isNotEmpty()) put("otaPhase", config.lastOtaPhase)
            if (config.lastOtaError.isNotEmpty()) put("otaError", config.lastOtaError)
            if (config.lastOtaTargetVc > 0) put("otaTargetVc", config.lastOtaTargetVc)
            // Full Gauger-parity hardware/OS diagnostics (best-effort; each read is
            // wrapped so a single failure never sinks the report).
            putRichDiagnostics(context, this)
            if (location != null) {
                put("location", linkedMapOf<String, Any?>(
                    "lat" to location.latitude,
                    "lon" to location.longitude,
                    "altitude" to location.altitude,
                    // Fix time + accuracy so the dashboard can show "last GPS fix"
                    // age (distinct from SoH time — a held fix can be older) and
                    // flag coarse network fixes vs. real GPS.
                    "ts" to location.timestampMs,
                    "accM" to location.accuracyM,
                ))
            }
        }
    }

    /** Rich SoH parity with the Gauger monitor: fuel-gauge battery detail, thermal
     *  headroom, RAM pressure, uptime, OS/patch/Knox, cell signal QUALITY, Doze
     *  exemption, screen state, and durable identity. Every field is a one-shot
     *  read wrapped so a single failure never sinks the report. */
    private fun putRichDiagnostics(context: Context, out: MutableMap<String, Any?>) {
        // ---- battery fuel gauge ----
        runCatching {
            val bm = ContextCompat.getSystemService(context, android.os.BatteryManager::class.java) ?: return@runCatching
            fun prop(id: Int): Int? = runCatching { bm.getIntProperty(id) }.getOrNull()
                ?.takeIf { it != Int.MIN_VALUE && it != Int.MAX_VALUE }
            prop(android.os.BatteryManager.BATTERY_PROPERTY_CURRENT_NOW)?.let { out["batteryCurrentNowUa"] = it }
            prop(android.os.BatteryManager.BATTERY_PROPERTY_CURRENT_AVERAGE)?.let { out["batteryCurrentAvgUa"] = it }
            prop(android.os.BatteryManager.BATTERY_PROPERTY_CHARGE_COUNTER)?.let { out["batteryChargeCounterUah"] = it }
            prop(android.os.BatteryManager.BATTERY_PROPERTY_CAPACITY)?.let { out["batteryGaugePct"] = it }
            if (Build.VERSION.SDK_INT >= 34) {
                val i = context.registerReceiver(null, android.content.IntentFilter(android.content.Intent.ACTION_BATTERY_CHANGED))
                i?.getIntExtra("android.os.extra.CYCLE_COUNT", -1)?.takeIf { it >= 0 }
                    ?.let { out["batteryCycleCount"] = it }
            }
        }
        // ---- thermal headroom ----
        runCatching {
            val pm = ContextCompat.getSystemService(context, PowerManager::class.java) ?: return@runCatching
            if (Build.VERSION.SDK_INT >= 30) {
                runCatching { pm.getThermalHeadroom(0) }.getOrNull()
                    ?.takeIf { !it.isNaN() && it.isFinite() }?.let { out["thermalHeadroom"] = it.toDouble() }
            }
        }
        // ---- RAM pressure ----
        runCatching {
            val am = ContextCompat.getSystemService(context, android.app.ActivityManager::class.java) ?: return@runCatching
            val mi = android.app.ActivityManager.MemoryInfo(); am.getMemoryInfo(mi)
            out["ramAvailBytes"] = mi.availMem; out["ramTotalBytes"] = mi.totalMem
            out["ramLowMemory"] = mi.lowMemory; out["ramThresholdBytes"] = mi.threshold
        }
        // ---- uptime ----
        runCatching { out["bootUptimeMs"] = android.os.SystemClock.elapsedRealtime() }
        // ---- OS / fleet ----
        runCatching {
            out["osRelease"] = Build.VERSION.RELEASE
            out["sdkInt"] = Build.VERSION.SDK_INT
            out["securityPatch"] = Build.VERSION.SECURITY_PATCH
            runCatching {
                val v = System.getProperty("ro.config.knox") ?: getSystemProp("ro.build.version.knox")
                if (!v.isNullOrBlank()) out["knoxVersion"] = v
            }
        }
        // ---- cell signal QUALITY (RSRP/RSRQ/SINR), roaming, data gen ----
        runCatching {
            if (ContextCompat.checkSelfPermission(context, android.Manifest.permission.READ_PHONE_STATE)
                != android.content.pm.PackageManager.PERMISSION_GRANTED) return@runCatching
            val tm = ContextCompat.getSystemService(context, android.telephony.TelephonyManager::class.java) ?: return@runCatching
            runCatching { out["cellRoaming"] = tm.isNetworkRoaming }
            runCatching { out["cellDataGen"] = dataGen(tm.dataNetworkType) }
            if (Build.VERSION.SDK_INT >= 29) {
                val lte = tm.signalStrength?.cellSignalStrengths
                    ?.firstOrNull { it is android.telephony.CellSignalStrengthLte } as? android.telephony.CellSignalStrengthLte
                if (lte != null) {
                    out["cellRsrpDbm"] = lte.rsrp; out["cellRsrqDb"] = lte.rsrq
                    out["cellRssnrDb"] = lte.rssnr; out["cellLevel"] = lte.level
                }
            }
        }
        // ---- can it stay alive? ----
        runCatching {
            val pm = ContextCompat.getSystemService(context, PowerManager::class.java)
            out["dozeExempt"] = pm?.isIgnoringBatteryOptimizations(context.packageName) == true
            out["screenOn"] = pm?.isInteractive
        }
        // ---- durable identity ----
        runCatching {
            @Suppress("HardwareIds")
            runCatching {
                android.provider.Settings.Secure.getString(context.contentResolver, android.provider.Settings.Secure.ANDROID_ID)
            }.getOrNull()?.let { out["androidId"] = it }
            if (Build.VERSION.SDK_INT >= 31) {
                runCatching {
                    val dpm = ContextCompat.getSystemService(context, android.app.admin.DevicePolicyManager::class.java)
                    dpm?.enrollmentSpecificId?.takeIf { it.isNotBlank() }?.let { out["enrollmentId"] = it }
                }
            }
            @Suppress("HardwareIds", "MissingPermission")
            runCatching {
                val tm = ContextCompat.getSystemService(context, android.telephony.TelephonyManager::class.java)
                tm?.imei?.takeIf { it.isNotBlank() }?.let { out["imei"] = it }
            }
        }
    }

    private fun dataGen(networkType: Int): String = when (networkType) {
        android.telephony.TelephonyManager.NETWORK_TYPE_NR -> "5G"
        android.telephony.TelephonyManager.NETWORK_TYPE_LTE -> "LTE"
        android.telephony.TelephonyManager.NETWORK_TYPE_HSPAP, android.telephony.TelephonyManager.NETWORK_TYPE_HSPA,
        android.telephony.TelephonyManager.NETWORK_TYPE_UMTS, android.telephony.TelephonyManager.NETWORK_TYPE_EVDO_0 -> "3G"
        android.telephony.TelephonyManager.NETWORK_TYPE_EDGE, android.telephony.TelephonyManager.NETWORK_TYPE_GPRS -> "2G"
        android.telephony.TelephonyManager.NETWORK_TYPE_UNKNOWN -> "none"
        else -> "other"
    }

    private fun getSystemProp(key: String): String? = runCatching {
        @Suppress("PrivateApi")
        val c = Class.forName("android.os.SystemProperties")
        c.getMethod("get", String::class.java).invoke(null, key) as? String
    }.getOrNull()?.takeIf { it.isNotBlank() }

    /** Battery percent + temperature in whole °C, for the on-device UI. */
    fun batteryForUi(context: Context): Pair<Int, Double> {
        val b = batteryStatus(context)
        return b.percent to (b.temperatureDeciC / 10.0)
    }

    private data class Battery(
        val percent: Int,
        val charging: Boolean,
        val plugged: Int,
        val activelyCharging: Boolean,
        val temperatureDeciC: Int,
        val voltageMv: Int,
        val health: Int,
    )

    private fun batteryStatus(context: Context): Battery {
        val intent: Intent? = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        if (intent == null) return Battery(-1, false, 0, false, 0, 0, 0)
        val level = intent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
        val scale = intent.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
        val percent = if (level >= 0 && scale > 0) (level * 100) / scale else -1
        val status = intent.getIntExtra(BatteryManager.EXTRA_STATUS, -1)
        // "On external power" = a charger is physically connected (AC/USB/wireless),
        // NOT just BATTERY_STATUS_CHARGING. Devices with a battery-protection cap
        // (e.g. Samsung "Protect battery" ~80%) sit plugged-in reporting
        // NOT_CHARGING; keying only on CHARGING/FULL mislabels them as "on battery"
        // when the charger is right there. EXTRA_PLUGGED is the authoritative signal.
        val plugged = intent.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0)
        val charging = plugged != 0 ||
                status == BatteryManager.BATTERY_STATUS_CHARGING ||
                status == BatteryManager.BATTERY_STATUS_FULL
        // `charging` above conflates "on external power" with "gaining charge". A
        // phone that is plugged but held below 100% (Samsung "Protect battery" cap)
        // OR that has had charging suspended for heat both report NOT_CHARGING while
        // plugged. Report the raw plugged flag + whether the controller is ACTUALLY
        // pushing current (STATUS_CHARGING) so the dashboard can tell those apart
        // from a genuine top-up. Older builds omit these two keys; the admin
        // degrades to the merged `charging` bool when they're absent.
        val activelyCharging = status == BatteryManager.BATTERY_STATUS_CHARGING
        val tempDeciC = intent.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, 0)
        val voltageMv = intent.getIntExtra(BatteryManager.EXTRA_VOLTAGE, 0)
        val health = intent.getIntExtra(BatteryManager.EXTRA_HEALTH, 0)
        return Battery(percent, charging, plugged, activelyCharging, tempDeciC, voltageMv, health)
    }

    // Returns CPU usage % since the last call (null on the first call — no delta yet).
    private fun cpuUsagePercent(): Double? = runCatching {
        val line = File("/proc/stat").useLines { it.firstOrNull { l -> l.startsWith("cpu ") } }
            ?: return null
        val fields = line.trim().split("\\s+".toRegex())
        // cpu user nice system idle iowait irq softirq steal guest guest_nice
        val idle = fields[4].toLong()
        val total = fields.drop(1).sumOf { it.toLong() }
        val prev = prevCpuStats
        prevCpuStats = CpuStats(total, idle)
        if (prev == null) return null
        val dTotal = total - prev.total
        val dIdle = idle - prev.idle
        if (dTotal <= 0) return null
        ((dTotal - dIdle) * 100.0) / dTotal
    }.getOrElse { null }

    // CPU/GPU thermal-zone type aliases. Generic "cpu"/"gpu" cover Pixel/AOSP;
    // Exynos (Galaxy S8 = Exynos 8895) names zones by silicon block, NOT "cpu":
    // big cluster = MNGS (Mongoose), little = APOLLO, Mali GPU = G3D. Qualcomm
    // uses cpuss/kgsl. Matched case-insensitively as substrings.
    private val cpuZoneAliases = listOf("cpu", "mngs", "apollo", "big", "little",
        "cluster", "kryo", "cpuss", "soc-thermal")
    private val gpuZoneAliases = listOf("gpu", "g3d", "mali", "kgsl", "adreno")

    // Max temperature (°C) across thermal zones whose type matches any alias.
    private fun thermalZoneTemp(aliases: List<String>): Double? = runCatching {
        val base = File("/sys/class/thermal")
        if (!base.exists()) return null
        base.listFiles { f -> f.isDirectory && f.name.startsWith("thermal_zone") }
            ?.mapNotNull { zone ->
                val type = File(zone, "type").takeIf { it.exists() }?.readText()?.trim()
                    ?: return@mapNotNull null
                if (aliases.none { type.contains(it, ignoreCase = true) }) return@mapNotNull null
                File(zone, "temp").takeIf { it.exists() }?.readText()?.trim()?.toLongOrNull()
                    ?.let(::normalizeTempC)
            }
            ?.maxOrNull()
    }.getOrElse { null }

    // Linux thermal is milli-°C (45000 = 45°C); some Samsung zones report whole
    // °C or deci-°C. Normalize to plausible °C (guards the ÷1000 from turning a
    // bare "45" into 0.045).
    private fun normalizeTempC(raw: Long): Double = when {
        raw > 1000 -> raw / 1000.0     // milli-°C
        raw > 200  -> raw / 10.0       // deci-°C
        else       -> raw.toDouble()   // already °C
    }

    private fun cpuTempC(): Double? = thermalZoneTemp(cpuZoneAliases)
    private fun gpuTempC(): Double? = thermalZoneTemp(gpuZoneAliases)

    // Diagnostic: comma-joined "<type>=<°C>" for every readable thermal zone (or
    // "unreadable" when /sys/class/thermal exists but SELinux blocks the reads,
    // "absent" when the dir is missing). One S8 SoH heartbeat then tells us the
    // real Exynos zone names — no more guessing. Remove once naming is confirmed.
    private fun thermalZonesDiag(): String = runCatching {
        val base = File("/sys/class/thermal")
        if (!base.exists()) return "absent"
        val zones = base.listFiles { f -> f.isDirectory && f.name.startsWith("thermal_zone") }
            ?: return "unreadable"
        val seen = zones.mapNotNull { zone ->
            val type = File(zone, "type").takeIf { it.exists() }?.readText()?.trim()
                ?: return@mapNotNull null
            val t = File(zone, "temp").takeIf { it.exists() }?.readText()?.trim()?.toLongOrNull()
            if (t == null) "$type=?" else "$type=${"%.0f".format(normalizeTempC(t))}"
        }
        if (seen.isEmpty()) "unreadable" else seen.joinToString(",").take(400)
    }.getOrElse { "err:${it.javaClass.simpleName}" }

    private fun cellularRssiDbm(context: Context): Int {
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.READ_PHONE_STATE)
            != PackageManager.PERMISSION_GRANTED
        ) return 0
        val tm = ContextCompat.getSystemService(context, TelephonyManager::class.java) ?: return 0
        return runCatching {
            val ss = tm.signalStrength ?: return 0
            val first = ss.cellSignalStrengths.firstOrNull { it.dbm < 0 } as CellSignalStrength?
            first?.dbm ?: 0
        }.getOrElse { 0 }
    }

    private fun wifiRssiDbm(context: Context): Int = runCatching {
        val wm = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
            ?: return 0
        val rssi = wm.connectionInfo?.rssi ?: return 0
        if (rssi < 0) rssi else 0
    }.getOrElse { 0 }

    private fun freeDiskBytes(): Long = runCatching {
        StatFs(Environment.getDataDirectory().path).availableBytes
    }.getOrElse { 0L }

    private fun txBytesCumulative(context: Context): Long = runCatching {
        val bytes = TrafficStats.getUidTxBytes(context.applicationInfo.uid)
        if (bytes == TrafficStats.UNSUPPORTED.toLong()) 0L else bytes
    }.getOrElse { 0L }

    private fun networkType(context: Context): String {
        val cm = ContextCompat.getSystemService(context, ConnectivityManager::class.java)
            ?: return "unspecified"
        val active = cm.activeNetwork ?: return "none"
        val caps = cm.getNetworkCapabilities(active) ?: return "none"
        return when {
            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "ethernet"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "cellular"
            else -> "unspecified"
        }
    }

    private fun thermalState(context: Context): String {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return "unspecified"
        val pm = ContextCompat.getSystemService(context, PowerManager::class.java) ?: return "unspecified"
        return when (pm.currentThermalStatus) {
            PowerManager.THERMAL_STATUS_NONE -> "nominal"
            PowerManager.THERMAL_STATUS_LIGHT -> "light"
            PowerManager.THERMAL_STATUS_MODERATE -> "moderate"
            PowerManager.THERMAL_STATUS_SEVERE -> "severe"
            PowerManager.THERMAL_STATUS_CRITICAL -> "critical"
            PowerManager.THERMAL_STATUS_EMERGENCY -> "emergency"
            else -> "unspecified"
        }
    }

    private fun deviceType(): String = listOf(Build.MANUFACTURER, Build.MODEL)
        .map { it.trim() }
        .filter { it.isNotEmpty() }
        .distinctBy { it.lowercase() }
        .joinToString(" ")
}
