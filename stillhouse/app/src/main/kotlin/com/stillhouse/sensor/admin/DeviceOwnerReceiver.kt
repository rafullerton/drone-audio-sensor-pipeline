// GENERATED COPY of phone/.../admin/DeviceOwnerReceiver.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.admin

import android.app.admin.DeviceAdminReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.util.Log

class DeviceOwnerReceiver : DeviceAdminReceiver() {

    override fun onEnabled(context: Context, intent: Intent) {
        Log.i(TAG, "Device admin enabled")
    }

    override fun onDisabled(context: Context, intent: Intent) {
        Log.w(TAG, "Device admin disabled")
    }

    override fun onProfileProvisioningComplete(context: Context, intent: Intent) {
        Log.i(TAG, "Profile provisioning complete")
    }

    companion object {
        private const val TAG = "DeviceOwnerReceiver"

        fun componentName(context: Context): ComponentName =
            ComponentName(context.applicationContext, DeviceOwnerReceiver::class.java)
    }
}
