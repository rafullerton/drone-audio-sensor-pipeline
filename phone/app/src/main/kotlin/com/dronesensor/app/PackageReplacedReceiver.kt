package com.dronesensor.app

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import com.dronesensor.app.admin.KioskController
import com.dronesensor.app.audio.AudioCaptureService

/**
 * Re-establishes kiosk after a self-update — the OTA self-heal.
 *
 * A PackageInstaller self-update (the [com.dronesensor.app.update.OtaUpdater]
 * path) kills the app process and tears down the lock-task (kiosk) state,
 * leaving the phone on the system launcher until a human re-enters kiosk —
 * exactly the manual intervention an unattended-for-months fleet cannot afford.
 *
 * The OS delivers `ACTION_MY_PACKAGE_REPLACED` to the freshly-installed app
 * (it's targeted at our own package, so it fires even though the old process was
 * stopped). We use it to:
 *   1. re-assert Device Owner kiosk policies (idempotent; guards a reset),
 *   2. restart the capture service,
 *   3. relaunch [MainActivity] so its onResume re-enters lock task (kiosk).
 *
 * A Device Owner / persistent-HOME app is exempt from background-activity-launch
 * limits, so step 3 foregrounds the kiosk UI with no human present.
 *
 * NOTE: this only protects updates made FROM a build that already contains this
 * receiver — the update that first introduces it cannot catch its own
 * replacement, so that one rollout still needs a manual kiosk recovery. Every
 * OTA after that self-heals.
 */
class PackageReplacedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_MY_PACKAGE_REPLACED) return
        val app = context.applicationContext
        Log.i(TAG, "self-update replaced package; re-establishing kiosk + service")

        runCatching { KioskController(app).applyKioskPolicies() }
            .onFailure { Log.w(TAG, "applyKioskPolicies failed: ${it.message}") }

        runCatching { AudioCaptureService.start(app) }
            .onFailure { Log.w(TAG, "service start failed: ${it.message}") }

        runCatching {
            val launch = Intent(app, MainActivity::class.java).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            }
            app.startActivity(launch)
        }.onFailure { Log.w(TAG, "relaunch MainActivity failed: ${it.message}") }
    }

    companion object {
        private const val TAG = "PackageReplacedReceiver"
    }
}
