// GENERATED COPY of phone/.../update/OtaInstallReceiver.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.update

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.util.Log

/**
 * Receives PackageInstaller commit callbacks for the OTA session.
 *
 * On a Device Owner install the commit succeeds silently and we just log the
 * result. On a non-owner install the installer returns STATUS_PENDING_USER_
 * ACTION with a confirmation Intent, which we launch so the operator can
 * approve the update.
 */
class OtaInstallReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, -999)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                @Suppress("DEPRECATION")
                val confirm = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT)
                confirm?.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                runCatching { confirm?.let(context::startActivity) }
                    .onFailure { Log.w(TAG, "launch install confirm failed: ${it.message}") }
            }
            PackageInstaller.STATUS_SUCCESS ->
                Log.i(TAG, "OTA install succeeded")
            else -> {
                val msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)
                Log.w(TAG, "OTA install failed: status=$status msg=$msg")
            }
        }
    }

    companion object {
        private const val TAG = "OtaInstallReceiver"
        const val ACTION = "com.connectivity.monitor.update.OTA_INSTALL_STATUS"
    }
}
