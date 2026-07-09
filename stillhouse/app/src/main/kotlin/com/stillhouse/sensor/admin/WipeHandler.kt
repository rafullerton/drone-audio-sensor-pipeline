// GENERATED COPY of phone/.../admin/WipeHandler.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.admin

import android.app.admin.DevicePolicyManager
import android.content.Context
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat

/**
 * Executes a remote factory-reset on receipt of a wipe command.
 *
 * Only a Device Owner install can actually wipe. On non-owner installs this
 * no-ops with a warning so a developer phone isn't reset by accident.
 */
class WipeHandler(private val context: Context) {

    private val dpm: DevicePolicyManager? =
        ContextCompat.getSystemService(context, DevicePolicyManager::class.java)

    val isCapable: Boolean
        get() = dpm?.isDeviceOwnerApp(context.packageName) == true

    fun execute(reason: String = "remote-wipe-command") {
        val mgr = dpm
        if (mgr == null) {
            Log.w(TAG, "DevicePolicyManager unavailable; ignoring wipe request")
            return
        }
        if (!isCapable) {
            Log.w(TAG, "Wipe requested but app is not Device Owner; refusing to wipe")
            return
        }
        val flags = WIPE_EXTERNAL_STORAGE or WIPE_RESET_PROTECTION_DATA
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
                mgr.wipeData(flags, reason)
            } else {
                @Suppress("DEPRECATION")
                mgr.wipeData(flags)
            }
            Log.w(TAG, "wipeData() requested: reason=$reason")
        } catch (t: Throwable) {
            Log.e(TAG, "wipeData() failed: ${t.message}", t)
        }
    }

    companion object {
        private const val TAG = "WipeHandler"
        private const val WIPE_EXTERNAL_STORAGE: Int = 0x00000001
        private const val WIPE_RESET_PROTECTION_DATA: Int = 0x00000002
    }
}
