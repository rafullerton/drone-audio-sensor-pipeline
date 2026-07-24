// GENERATED COPY of phone/.../admin/KioskController.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.admin

import android.app.Activity
import android.app.admin.DevicePolicyManager
import android.content.Context
import android.content.IntentFilter
import android.os.Build
import android.provider.Settings
import android.util.Log
import androidx.core.content.ContextCompat

/**
 * Wraps the Device Owner / lock-task plumbing.
 *
 * One-time provisioning on a factory-fresh phone:
 *     adb shell dpm set-device-owner \
 *         com.stillhouse.sensor/.admin.DeviceOwnerReceiver
 *
 * Once device owner, this controller adds itself to the lock-task allowlist,
 * pins itself as the persistent HOME, and disables keyguard / stay-awake.
 * Methods no-op safely when the app is not a device owner.
 */
class KioskController(private val context: Context) {

    private val dpm: DevicePolicyManager? =
        ContextCompat.getSystemService(context, DevicePolicyManager::class.java)

    private val admin = DeviceOwnerReceiver.componentName(context)

    val isDeviceOwner: Boolean
        get() = dpm?.isDeviceOwnerApp(context.packageName) == true

    fun applyKioskPolicies() {
        val mgr = dpm ?: return
        if (!isDeviceOwner) {
            Log.i(TAG, "Not device owner — skipping kiosk policies")
            return
        }
        runCatching {
            mgr.setLockTaskPackages(admin, arrayOf(context.packageName))
        }.onFailure { Log.w(TAG, "setLockTaskPackages failed: ${it.message}") }

        runCatching {
            mgr.addPersistentPreferredActivity(
                admin,
                IntentFilter(android.content.Intent.ACTION_MAIN).apply {
                    addCategory(android.content.Intent.CATEGORY_HOME)
                    addCategory(android.content.Intent.CATEGORY_DEFAULT)
                },
                android.content.ComponentName(context.packageName, "com.stillhouse.sensor.MainActivity"),
            )
        }.onFailure { Log.w(TAG, "addPersistentPreferredActivity failed: ${it.message}") }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            runCatching {
                mgr.setKeyguardDisabled(admin, true)
            }.onFailure { Log.w(TAG, "setKeyguardDisabled failed: ${it.message}") }
        }

        // Do NOT keep the screen on while charging — let the display sleep on its
        // timeout (capture runs on a PARTIAL_WAKE_LOCK, independent of the screen).
        runCatching {
            mgr.setGlobalSetting(admin, Settings.Global.STAY_ON_WHILE_PLUGGED_IN, "0")
        }.onFailure { Log.w(TAG, "setGlobalSetting STAY_ON_WHILE_PLUGGED_IN failed: ${it.message}") }

        // Cap the display timeout at 60 s. Best-effort: a Device Owner holding
        // WRITE_SETTINGS can write it; if the platform refuses, the screen still
        // sleeps on its default (we no longer force it on).
        runCatching {
            Settings.System.putInt(context.contentResolver, Settings.System.SCREEN_OFF_TIMEOUT, 60_000)
        }.onFailure { Log.w(TAG, "set SCREEN_OFF_TIMEOUT failed: ${it.message}") }

        // Seal the lock-task surface: strip status bar, nav bar, and global-action menu
        // so there is no UI path out of the kiosk. API 28+ only; silently skipped below.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            runCatching {
                mgr.setLockTaskFeatures(admin, DevicePolicyManager.LOCK_TASK_FEATURE_NONE)
            }.onFailure { Log.w(TAG, "setLockTaskFeatures failed: ${it.message}") }
        }
    }

    /** Set the system clock to [trueMs] (SNTP-derived). Android refuses setTime()
     *  while AUTO_TIME is on, so disable it first — on the WiFi-only fleet NITZ
     *  never arrives to keep the clock right anyway. Returns false when not
     *  device owner (e.g. Knox builds: Knox Manage owns date/time policy). */
    fun trySetSystemTime(trueMs: Long): Boolean {
        val mgr = dpm ?: return false
        if (!isDeviceOwner) return false
        runCatching {
            mgr.setGlobalSetting(admin, Settings.Global.AUTO_TIME, "0")
        }.onFailure { Log.w(TAG, "disable AUTO_TIME failed: ${it.message}") }
        return runCatching { mgr.setTime(admin, trueMs) }
            .onFailure { Log.w(TAG, "setTime failed: ${it.message}") }
            .getOrDefault(false)
    }

    fun enterLockTask(activity: Activity) {
        if (!isDeviceOwner) return
        runCatching { activity.startLockTask() }
            .onFailure { Log.w(TAG, "startLockTask failed: ${it.message}") }
    }

    fun exitLockTask(activity: Activity) {
        runCatching { activity.stopLockTask() }
            .onFailure { Log.w(TAG, "stopLockTask failed: ${it.message}") }
    }

    companion object {
        private const val TAG = "KioskController"
    }
}
