package com.stillhouse.sensor

import android.app.Activity
import android.os.Bundle
import android.widget.TextView
import com.stillhouse.sensor.config.AppConfig
import com.stillhouse.sensor.identity.DeviceIdentity

/**
 * Minimal kiosk status screen. Deliberately shows only the device name + a
 * coarse state — NOT the ingest URL (destination concealment: a captured phone's
 * screen must not reveal the Gov backend, same rule as Bonded). Detailed status
 * lives in the foreground-service notification and the admin dashboard.
 */
class MainActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val tv = TextView(this).apply {
            textSize = 20f
            setPadding(48, 96, 48, 48)
        }
        setContentView(tv)
        val id = DeviceIdentity.get(this).deviceId
        val provisioned = AppConfig.get(this).buildProvisioned
        tv.text = buildString {
            appendLine("Stillhouse ${BuildConfig.VERSION_NAME}")
            appendLine()
            appendLine("Device: $id")
            appendLine(if (provisioned) "Armed — edge detection active" else "Provisioning…")
        }
        // Ensure the service is running (belt-and-suspenders with the Application start).
        StillhouseService.start(this)
    }
}
