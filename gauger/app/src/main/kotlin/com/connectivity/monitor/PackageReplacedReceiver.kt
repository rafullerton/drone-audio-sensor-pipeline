package com.connectivity.monitor

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/** After the app self-updates (OTA), MY_PACKAGE_REPLACED fires — restart the
 *  service so the new build is reporting immediately, no manual relaunch. */
class PackageReplacedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        Log.i("GaugerPkg", "package replaced — restarting monitor")
        MonitorService.start(context)
    }
}
