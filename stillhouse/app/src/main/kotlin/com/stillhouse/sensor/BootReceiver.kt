package com.stillhouse.sensor

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/** Restart the edge sensor on boot (unattended field devices). */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        Log.i(TAG, "boot: ${intent?.action}; starting service")
        StillhouseService.start(context)
    }
    companion object { private const val TAG = "BootReceiver" }
}
