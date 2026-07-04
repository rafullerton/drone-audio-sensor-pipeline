package com.dronesensor.app

import android.app.Application
import android.util.Log
import com.dronesensor.app.config.AppConfig
import com.dronesensor.app.config.ProvisioningPayload
import com.dronesensor.app.health.CrashReporter
import com.dronesensor.app.identity.DeviceIdentity

class DroneSensorApplication : Application() {
    override fun onCreate() {
        super.onCreate()
        CrashReporter.install(this)
        val config = AppConfig.get(this)
        val identity = DeviceIdentity.get(this)
        applyBuildTimeProvisioning(config, identity)
    }

    /**
     * One-shot provisioning at first launch. If the build carried a
     * ProvisioningPayload (gradle -P overrides: DPS scope/key + ingest URL +
     * site/device), apply it once. The BUILD_PROVISIONED guard keeps re-installs
     * from clobbering values updated post-install (QR scan, twin config) — but
     * we still (re)apply when the management plane isn't configured yet (e.g.
     * replacing a prior install that set the guard without DPS/IoT Hub config),
     * so a migrated device can still provision.
     */
    private fun applyBuildTimeProvisioning(config: AppConfig, identity: DeviceIdentity) {
        val managementConfigured = config.dpsIdScope.isNotBlank() ||
            config.iotHubConnectionString.isNotBlank()
        if (config.buildProvisioned && managementConfigured) return
        val payload = ProvisioningPayload.fromBuildConfig() ?: return
        Log.i(
            "DroneSensorApp",
            "applying build-time provisioning: dpsScope=${payload.dpsIdScope.isNotBlank()} " +
                "ingest=${payload.ingestUrl}",
        )
        payload.apply(config, identity)
        config.buildProvisioned = true
    }
}
