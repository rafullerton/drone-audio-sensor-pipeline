package com.connectivity.monitor

import android.app.Application
import android.util.Log
import com.connectivity.monitor.config.AppConfig
import com.connectivity.monitor.health.CrashReporter

/**
 * First-launch provisioning + service start. Mirrors Bonded/Stillhouse: the
 * build-time -P values (ingest URL / token / origin) are applied to [AppConfig]
 * once, the crash reporter is installed, then the always-on [MonitorService] is
 * started. Everything else (enrollment, identity, SoH) happens in the service.
 */
class GaugerApplication : Application() {

    override fun onCreate() {
        super.onCreate()
        CrashReporter.install(this)
        applyBuildProvisioningOnce()
        MonitorService.start(this)
        Log.i(TAG, "Gauger ${BuildConfig.VERSION_NAME} up")
    }

    private fun applyBuildProvisioningOnce() {
        val config = AppConfig.get(this)
        if (config.buildProvisioned) return
        BuildConfig.DEFAULT_INGEST_URL.takeIf { it.isNotBlank() }?.let { config.ingestUrl = it }
        BuildConfig.DEFAULT_INGEST_TOKEN.takeIf { it.isNotBlank() }?.let { config.ingestToken = it }
        BuildConfig.DEFAULT_ORIGIN.takeIf { it.isNotBlank() }?.let { config.origin = it }
        config.iotEnabled = false          // signed HTTPS management plane only
        config.buildProvisioned = true
        Log.i(TAG, "applied build-time provisioning: ingest=${config.ingestUrl}")
    }

    companion object { private const val TAG = "GaugerApp" }
}
