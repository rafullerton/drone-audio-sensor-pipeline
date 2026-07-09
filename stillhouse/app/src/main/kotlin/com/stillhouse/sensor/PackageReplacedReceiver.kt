package com.stillhouse.sensor

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import com.stillhouse.sensor.admin.KioskController

/**
 * Self-heal after an OTA self-update: a PackageInstaller replace kills the process
 * and ends lock-task, so on MY_PACKAGE_REPLACED re-assert kiosk, restart the
 * service, and relaunch the UI into lock task — no human touch. (Same fix as
 * Bonded Gen 3.19.)
 */
class PackageReplacedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        Log.i(TAG, "package replaced; re-asserting kiosk + restarting service")
        runCatching { KioskController(context).applyKioskPolicies() }
        StillhouseService.start(context)
        val launch = Intent(context, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        runCatching { context.startActivity(launch) }
    }
    companion object { private const val TAG = "PackageReplacedReceiver" }
}
