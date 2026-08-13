package com.connectivity.monitor.health

import android.Manifest
import android.app.ActivityManager
import android.app.admin.DevicePolicyManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.location.LocationManager
import android.os.BatteryManager
import android.os.Build
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.telephony.CellSignalStrengthLte
import android.telephony.TelephonyManager
import androidx.core.content.ContextCompat

/**
 * Rich, health-focused SoH for the Gauger monitor. Builds on the shared
 * [DeviceHealthSnapshot.reportedSoh] (battery %, temp, power state, thermalState,
 * cpu/gpu temp, disk, network type, wifi/cell RSSI, version, crash) and adds the
 * fields that matter for catching an overheating / dying phone that the streaming
 * apps don't report:
 *
 *   • battery current (µA, signed — net draining vs charging), charge counter,
 *     cycle count, fuel-gauge capacity
 *   • thermal headroom + the throttle-transition log ("phone turning things off")
 *   • RAM pressure, boot + service uptime
 *   • OS / security-patch / Knox version, fingerprint
 *   • cell signal QUALITY (RSRP/RSRQ/SINR), not just RSSI; roaming
 *   • Doze / battery-optimization exemption (is it allowed to stay alive?)
 *   • durable identity: enrollment-specific id + ANDROID_ID + opportunistic IMEI
 *   • IMU status ([ImuProbe], GG 1.21): resting orientation/tilt, whether it is being
 *     handled right now, and a hardware significant-motion count for disturbances
 *     BETWEEN heartbeats — "is the fixed sensor still sitting how it was placed?"
 *
 * Every field is a one-shot read wrapped so a single failure never sinks the
 * report — the monitor must stay light and must never crash.
 */
object GaugerHealth {

    // A fix older than this (seconds) is reported as locationStatus="stale" — still
    // usable for a fixed sensor, but flags that fresh acquisition has stalled.
    private const val STALE_FIX_S = 3600L

    fun rich(
        context: Context,
        serviceUptimeMs: Long,
        throttleLog: List<String>,
        pendingCrash: org.json.JSONObject?,
        location: android.location.Location?,
        imu: Map<String, Any?>? = null,
    ): Map<String, Any?> {
        // Base shared snapshot; Gauger owns location itself (last-known + a rare
        // fresh fix) rather than running continuous GPS, so pass null here.
        val out = DeviceHealthSnapshot.reportedSoh(context, null, pendingCrash).toMutableMap()

        out["monitorType"] = "gauger"

        putBattery(context, out)
        putThermal(context, out, throttleLog)
        putMemory(context, out)
        out["bootUptimeMs"] = SystemClock.elapsedRealtime()
        out["serviceUptimeMs"] = serviceUptimeMs
        putOs(out)
        putCellQuality(context, out)
        out["dozeExempt"] = dozeExempt(context)
        // Is the display interactive (screen on)? The backlight is 1-3 W — orders of
        // magnitude more than anything this SoH-only app does — so a phone running
        // hot with screenOn=true points at the display, not the app. Diagnostic only.
        runCatching {
            ContextCompat.getSystemService(context, PowerManager::class.java)?.let {
                out["screenOn"] = it.isInteractive
            }
        }
        putIdentity(context, out)
        putLocation(context, out, location)
        // IMU is sampled by the service (it owns the between-heartbeat significant-
        // motion latch), so it arrives pre-built — merge it verbatim. Absent on a
        // build with no probe wired; never fatal.
        imu?.forEach { (k, v) -> if (v != null) out[k] = v }
        return out
    }

    /** Top-level latitude/longitude/altitude (what the admin's read_soh consumes),
     *  plus accuracy and — crucially — how STALE the fix is. Kept in the SoH map so
     *  a spooled (offline) report retains its position too.
     *
     *  GG 1.18: ALWAYS emit `locationStatus` (and, on failure, a `locationError`
     *  string) even when there is no fix — previously a null fix silently omitted
     *  every location field, so a phone that "never sends location" gave zero clue
     *  why. The status distinguishes the actionable causes: permission not granted,
     *  the OS Location master toggle off, no position provider enabled, or providers
     *  up but no fix yet (indoors / no last-known). Also reports the raw inputs
     *  (permission / servicesOn / providers) so the cause is visible at a glance. */
    private fun putLocation(context: Context, out: MutableMap<String, Any?>, l: android.location.Location?) = runCatching {
        val lm = ContextCompat.getSystemService(context, LocationManager::class.java)
        val hasPerm =
            ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) ==
                PackageManager.PERMISSION_GRANTED ||
            ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_COARSE_LOCATION) ==
                PackageManager.PERMISSION_GRANTED
        val servicesOn = runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) lm?.isLocationEnabled == true else true
        }.getOrDefault(true)
        val gpsOn = runCatching { lm?.isProviderEnabled(LocationManager.GPS_PROVIDER) == true }.getOrDefault(false)
        val netOn = runCatching { lm?.isProviderEnabled(LocationManager.NETWORK_PROVIDER) == true }.getOrDefault(false)
        out["locationPermission"] = hasPerm
        out["locationServicesOn"] = servicesOn
        out["locationProvidersOn"] =
            listOfNotNull(if (gpsOn) "gps" else null, if (netOn) "network" else null).joinToString(",").ifEmpty { "none" }

        if (l != null) {
            out["latitude"] = l.latitude
            out["longitude"] = l.longitude
            if (l.hasAltitude()) out["altitude"] = l.altitude
            if (l.hasAccuracy()) out["locationAccuracyM"] = l.accuracy
            val ageS = ((System.currentTimeMillis() - l.time) / 1000L).coerceAtLeast(0)
            out["locationFixAgeS"] = ageS
            out["locationFixProvider"] = l.provider ?: "unknown"
            out["locationStatus"] = if (ageS > STALE_FIX_S) "stale" else "ok"
        } else {
            val code = when {
                !hasPerm -> "err-no-permission"
                !servicesOn -> "err-location-off"
                !gpsOn && !netOn -> "err-no-provider"
                else -> "err-no-fix"
            }
            out["locationStatus"] = code
            out["locationError"] = when (code) {
                "err-no-permission" -> "ACCESS_FINE/COARSE_LOCATION not granted"
                "err-location-off" -> "device Location master toggle is OFF"
                "err-no-provider" -> "no GPS or network location provider enabled"
                else -> "providers enabled but no fix yet (no sky view / no last-known)"
            }
        }
    }

    // ---- battery (fuel gauge) ----
    private fun putBattery(context: Context, out: MutableMap<String, Any?>) = runCatching {
        val bm = ContextCompat.getSystemService(context, BatteryManager::class.java) ?: return@runCatching
        fun prop(id: Int): Int? = runCatching { bm.getIntProperty(id) }.getOrNull()
            ?.takeIf { it != Int.MIN_VALUE && it != Int.MAX_VALUE }
        // µA; sign convention is vendor-dependent but magnitude + sign flip is the signal.
        prop(BatteryManager.BATTERY_PROPERTY_CURRENT_NOW)?.let { out["batteryCurrentNowUa"] = it }
        prop(BatteryManager.BATTERY_PROPERTY_CURRENT_AVERAGE)?.let { out["batteryCurrentAvgUa"] = it }
        prop(BatteryManager.BATTERY_PROPERTY_CHARGE_COUNTER)?.let { out["batteryChargeCounterUah"] = it }
        prop(BatteryManager.BATTERY_PROPERTY_CAPACITY)?.let { out["batteryGaugePct"] = it }
        // Cycle count is Android 14+ only, from the sticky battery intent.
        if (Build.VERSION.SDK_INT >= 34) {
            val i = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            i?.getIntExtra("android.os.extra.CYCLE_COUNT", -1)?.takeIf { it >= 0 }
                ?.let { out["batteryCycleCount"] = it }
        }
    }

    // ---- thermal (headroom + throttle cascade) ----
    private fun putThermal(context: Context, out: MutableMap<String, Any?>, throttleLog: List<String>) = runCatching {
        val pm = ContextCompat.getSystemService(context, PowerManager::class.java) ?: return@runCatching
        if (Build.VERSION.SDK_INT >= 30) {
            // ONE call only: getThermalHeadroom is rate-limited to once/second, so a
            // second call in the same cycle just returns NaN — don't waste it.
            runCatching { pm.getThermalHeadroom(0) }.getOrNull()
                ?.takeIf { !it.isNaN() && it.isFinite() }?.let { out["thermalHeadroom"] = it.toDouble() }
        }
        if (throttleLog.isNotEmpty()) {
            out["thermalThrottleLog"] = throttleLog.toList()
            out["thermalLastThrottle"] = throttleLog.last()
        }
    }

    // ---- RAM pressure ----
    private fun putMemory(context: Context, out: MutableMap<String, Any?>) = runCatching {
        val am = ContextCompat.getSystemService(context, ActivityManager::class.java) ?: return@runCatching
        val mi = ActivityManager.MemoryInfo()
        am.getMemoryInfo(mi)
        out["ramAvailBytes"] = mi.availMem
        out["ramTotalBytes"] = mi.totalMem
        out["ramLowMemory"] = mi.lowMemory
        out["ramThresholdBytes"] = mi.threshold
    }

    // ---- OS / fleet ----
    private fun putOs(out: MutableMap<String, Any?>) = runCatching {
        out["osRelease"] = Build.VERSION.RELEASE
        out["sdkInt"] = Build.VERSION.SDK_INT
        out["securityPatch"] = Build.VERSION.SECURITY_PATCH
        // (build fingerprint intentionally omitted — a long static string on every
        //  heartbeat; patch + OS + model already identify the build.)
        // Samsung Knox version, if present (reflection — no Knox SDK dependency).
        runCatching {
            val v = System.getProperty("ro.config.knox") ?: getSystemProp("ro.build.version.knox")
            if (!v.isNullOrBlank()) out["knoxVersion"] = v
        }
    }

    private fun getSystemProp(key: String): String? = runCatching {
        @Suppress("PrivateApi")
        val c = Class.forName("android.os.SystemProperties")
        c.getMethod("get", String::class.java).invoke(null, key) as? String
    }.getOrNull()?.takeIf { it.isNotBlank() }

    // ---- cell signal QUALITY (RSRP/RSRQ/SINR), roaming, data gen ----
    private fun putCellQuality(context: Context, out: MutableMap<String, Any?>) = runCatching {
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.READ_PHONE_STATE)
            != PackageManager.PERMISSION_GRANTED
        ) return@runCatching
        val tm = ContextCompat.getSystemService(context, TelephonyManager::class.java) ?: return@runCatching
        runCatching { out["cellRoaming"] = tm.isNetworkRoaming }
        runCatching { out["cellDataGen"] = dataGen(tm.dataNetworkType) }
        if (Build.VERSION.SDK_INT >= 29) {
            val lte = tm.signalStrength?.cellSignalStrengths?.firstOrNull { it is CellSignalStrengthLte }
                as? CellSignalStrengthLte
            if (lte != null) {
                out["cellRsrpDbm"] = lte.rsrp
                out["cellRsrqDb"] = lte.rsrq
                out["cellRssnrDb"] = lte.rssnr
                out["cellLevel"] = lte.level      // 0..4 bars
            }
        }
    }

    private fun dataGen(networkType: Int): String = when (networkType) {
        TelephonyManager.NETWORK_TYPE_NR -> "5G"
        TelephonyManager.NETWORK_TYPE_LTE -> "LTE"
        TelephonyManager.NETWORK_TYPE_HSPAP, TelephonyManager.NETWORK_TYPE_HSPA,
        TelephonyManager.NETWORK_TYPE_UMTS, TelephonyManager.NETWORK_TYPE_EVDO_0 -> "3G"
        TelephonyManager.NETWORK_TYPE_EDGE, TelephonyManager.NETWORK_TYPE_GPRS -> "2G"
        TelephonyManager.NETWORK_TYPE_UNKNOWN -> "none"
        else -> "other"
    }

    // ---- can it stay alive? ----
    private fun dozeExempt(context: Context): Boolean = runCatching {
        val pm = ContextCompat.getSystemService(context, PowerManager::class.java) ?: return false
        pm.isIgnoringBatteryOptimizations(context.packageName)
    }.getOrDefault(false)

    // ---- durable identity (enrollment id + ANDROID_ID + opportunistic IMEI) ----
    private fun putIdentity(context: Context, out: MutableMap<String, Any?>) = runCatching {
        @Suppress("HardwareIds")
        runCatching {
            Settings.Secure.getString(context.contentResolver, Settings.Secure.ANDROID_ID)
        }.getOrNull()?.let { out["androidId"] = it }

        // Device-Owner, Android 11+: a stable, enrollment-derived opaque id — the
        // sanctioned replacement for the hardware IMEI (survives factory reset in
        // the same enrollment). "" when no organization id is set.
        if (Build.VERSION.SDK_INT >= 31) {
            runCatching {
                val dpm = ContextCompat.getSystemService(context, DevicePolicyManager::class.java)
                dpm?.enrollmentSpecificId?.takeIf { it.isNotBlank() }?.let { out["enrollmentId"] = it }
            }
        }
        // Opportunistic true IMEI: works only if this build happens to have
        // privileged/Knox access; a SecurityException on stock Android 10+ is
        // expected and simply omits the field (cloud maps to IMEI via sensor_meta).
        @Suppress("HardwareIds", "MissingPermission")
        runCatching {
            val tm = ContextCompat.getSystemService(context, TelephonyManager::class.java)
            tm?.imei?.takeIf { it.isNotBlank() }?.let { out["imei"] = it }
        }
    }
}
