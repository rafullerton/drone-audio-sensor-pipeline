package com.stillhouse.sensor

import android.app.Application
import android.util.Log
import com.stillhouse.sensor.config.AppConfig

/**
 * First-launch provisioning + service start. Mirrors Bonded's
 * DroneSensorApplication: the build-time -P values (ingest URL / token / origin)
 * are applied to [AppConfig] once, then the always-on [StillhouseService] is
 * started. Everything else (enrollment, identity, capture, detection) happens in
 * the service.
 */
class StillhouseApplication : Application() {

    override fun onCreate() {
        super.onCreate()
        applyBuildProvisioningOnce()
        StillhouseService.start(this)
        Log.i(TAG, "Stillhouse ${BuildConfig.VERSION_NAME} up")
    }

    private fun applyBuildProvisioningOnce() {
        val config = AppConfig.get(this)
        if (config.buildProvisioned) return
        BuildConfig.DEFAULT_INGEST_URL.takeIf { it.isNotBlank() }?.let { config.ingestUrl = it }
        BuildConfig.DEFAULT_INGEST_TOKEN.takeIf { it.isNotBlank() }?.let { config.ingestToken = it }
        BuildConfig.DEFAULT_ORIGIN.takeIf { it.isNotBlank() }?.let { config.origin = it }
        config.iotEnabled = false          // Stillhouse is IoT-free (signed HTTPS plane only)
        config.buildProvisioned = true
        Log.i(TAG, "applied build-time provisioning: ingest=${config.ingestUrl}")
    }

    companion object { private const val TAG = "StillhouseApp" }
}
