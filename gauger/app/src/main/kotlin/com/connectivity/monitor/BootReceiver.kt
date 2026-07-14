package com.connectivity.monitor

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/** Restart the monitor after a reboot so it's back to reporting without a manual
 *  launch (Device-Owner fleet, unattended). */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        Log.i("GaugerBoot", "boot: ${intent?.action} — starting monitor")
        MonitorService.start(context)
    }
}
