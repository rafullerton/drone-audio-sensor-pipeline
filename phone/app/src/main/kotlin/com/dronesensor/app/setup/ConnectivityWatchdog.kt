package com.dronesensor.app.setup

import android.app.admin.DevicePolicyManager
import android.content.Context
import android.content.Intent
import android.util.Log
import androidx.core.content.ContextCompat
import com.dronesensor.app.admin.DeviceOwnerReceiver
import com.dronesensor.app.audio.AudioCaptureService
import com.dronesensor.app.audio.ServiceStatus
import com.dronesensor.app.config.AppConfig
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Reboots the phone if cloud connectivity (CLOUD_AUTHENTICATED) is missing for
 * more than `AppConfig.connectivityRebootTimeoutMs`. On a Device Owner install
 * uses `DevicePolicyManager.reboot()`; otherwise restarts the capture service.
 * Anti-loop guard via persisted `last_reboot_ms` + `minRebootIntervalMs`.
 */
class ConnectivityWatchdog(
    private val context: Context,
    private val phaseFlow: StateFlow<ConnectionPhase>,
    private val checkIntervalMs: Long = 30_000,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private val config = AppConfig.get(context)
    private val dpm: DevicePolicyManager? =
        ContextCompat.getSystemService(context, DevicePolicyManager::class.java)

    private var job: Job? = null
    @Volatile private var lastAuthenticatedAtMs: Long = System.currentTimeMillis()

    fun start() {
        if (job?.isActive == true) return
        lastAuthenticatedAtMs = System.currentTimeMillis()

        job = scope.launch {
            while (isActive) {
                delay(checkIntervalMs)
                val nowMs = System.currentTimeMillis()
                val phase = phaseFlow.value
                if (phase == ConnectionPhase.CLOUD_AUTHENTICATED) {
                    lastAuthenticatedAtMs = nowMs
                    if (ServiceStatus.recoveryActive.value) ServiceStatus.setRecovery(false)
                    continue
                }
                val sinceAuthMs = nowMs - lastAuthenticatedAtMs

                // No usable network (WiFi-only fleet: AP gone) for long enough =>
                // a reboot can't fix a vanished AP, so DON'T reboot-loop. Surface
                // the in-kiosk WiFi picker so an on-site operator can join a new
                // network. Recovery clears as soon as a network returns (phase
                // leaves no-network) or cloud auth succeeds.
                val noUsableNetwork = phase == ConnectionPhase.NO_NETWORK ||
                    phase == ConnectionPhase.NO_SIM_NO_WIFI ||
                    phase == ConnectionPhase.WIFI_AVAILABLE ||
                    phase == ConnectionPhase.SEARCHING_CELLULAR
                if (noUsableNetwork) {
                    if (sinceAuthMs >= config.wifiRecoveryTimeoutMs && !ServiceStatus.recoveryActive.value) {
                        Log.w(TAG, "no network for ${sinceAuthMs / 1000}s — entering WiFi recovery (picker), not rebooting")
                        ServiceStatus.setRecovery(true)
                    }
                    continue
                }
                // Network present but no cloud => a hang reboot may help; also
                // leave recovery mode (a network is back).
                if (ServiceStatus.recoveryActive.value) ServiceStatus.setRecovery(false)
                if (sinceAuthMs < config.connectivityRebootTimeoutMs) continue

                val sinceLastRebootMs = nowMs - config.lastRebootMs
                if (config.lastRebootMs != 0L && sinceLastRebootMs < config.minRebootIntervalMs) {
                    Log.w(TAG, "Connectivity timeout but last reboot was ${sinceLastRebootMs}ms ago; below min")
                    continue
                }
                triggerReboot(sinceAuthMs)
            }
        }
    }

    fun stop() {
        job?.cancel()
        job = null
    }

    private fun triggerReboot(sinceAuthMs: Long) {
        val reason = "no_cloud_${sinceAuthMs / 1000}s"
        config.lastRebootMs = System.currentTimeMillis()
        config.lastRebootReason = reason

        val mgr = dpm
        val isOwner = mgr?.isDeviceOwnerApp(context.packageName) == true
        if (mgr != null && isOwner) {
            Log.w(TAG, "Connectivity watchdog: DPM reboot ($reason)")
            try {
                mgr.reboot(DeviceOwnerReceiver.componentName(context))
                return
            } catch (t: Throwable) {
                Log.e(TAG, "DPM reboot failed; falling back to service restart", t)
            }
        }

        Log.w(TAG, "Connectivity watchdog: service-restart fallback ($reason; deviceOwner=$isOwner)")
        runCatching { context.stopService(Intent(context, AudioCaptureService::class.java)) }
        AudioCaptureService.start(context.applicationContext)
    }

    companion object {
        private const val TAG = "ConnectivityWatchdog"
    }
}
