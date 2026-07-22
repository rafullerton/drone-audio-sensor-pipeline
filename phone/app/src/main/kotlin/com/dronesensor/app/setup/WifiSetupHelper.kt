package com.dronesensor.app.setup

import android.Manifest
import android.annotation.SuppressLint
import android.app.admin.DevicePolicyManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.net.wifi.ScanResult
import android.net.wifi.SupplicantState
import android.net.wifi.WifiConfiguration
import android.net.wifi.WifiManager
import android.net.wifi.WifiNetworkSuggestion
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * Thin WifiManager wrapper for the installer Wi-Fi fallback flow:
 *   1. scan() populates visible SSIDs
 *   2. suggest(ssid, password) adds a WifiNetworkSuggestion that auto-connects
 *      (skips the approval prompt for Device Owner installs)
 * Scan results require ACCESS_FINE_LOCATION at runtime.
 */
class WifiSetupHelper(
    private val context: Context,
    private val onReplacementConnected: (String) -> Unit = {},
) {

    private val wifi: WifiManager? =
        context.applicationContext.getSystemService(WifiManager::class.java)

    // A Device Owner can add a SYSTEM-owned Wi-Fi network (persistent, robust
    // auto-reconnect, shows "Connected"), unlike the app-suggestion API which
    // shows "Connected via <app>" and is app-scoped/fragile. All field units are
    // Device Owner, so this is the preferred join path.
    private val isDeviceOwner: Boolean
        get() = runCatching {
            context.getSystemService(DevicePolicyManager::class.java)
                ?.isDeviceOwnerApp(context.packageName) == true
        }.getOrDefault(false)

    private val _scanResults = MutableStateFlow<List<WifiCandidate>>(emptyList())
    val scanResults: StateFlow<List<WifiCandidate>> = _scanResults.asStateFlow()

    private val _lastError = MutableStateFlow<String?>(null)
    val lastError: StateFlow<String?> = _lastError.asStateFlow()

    private val _lastAttemptedSsid = MutableStateFlow<String?>(null)
    val lastAttemptedSsid: StateFlow<String?> = _lastAttemptedSsid.asStateFlow()

    private var scanReceiver: BroadcastReceiver? = null
    private var pendingReplacement: PendingReplacement? = null

    fun hasScanPermission(): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) ==
                PackageManager.PERMISSION_GRANTED

    @SuppressLint("MissingPermission")
    fun scan(): Boolean {
        val mgr = wifi ?: return false
        if (!hasScanPermission()) {
            _lastError.value = "Location permission required for Wi-Fi scan"
            return false
        }
        registerReceiver()
        val started = mgr.startScan()
        if (!started) {
            _scanResults.value = mgr.scanResults.mapNotNull(::toCandidate).distinctSorted()
        }
        return true
    }

    fun suggest(ssid: String, password: String?, replaceExisting: Boolean = false): SuggestionResult {
        val mgr = wifi ?: return SuggestionResult.Error("WifiManager unavailable")
        registerReceiver()
        _lastAttemptedSsid.value = ssid
        // Prefer the SYSTEM-owned network path for a Device Owner (any API): it
        // adds a persistent WifiConfiguration that reconnects robustly and shows
        // "Connected", not "Connected via <app>" (the app-suggested network is
        // app-scoped and drops on app restart/update — the field connectivity
        // problem). Fall back to the suggestion API only for a non-DO install or
        // if the legacy add is rejected on this build.
        if (isDeviceOwner) {
            val legacy = joinLegacy(mgr, ssid, password, replaceExisting)
            if (legacy !is SuggestionResult.Error) return legacy
            Log.w(TAG, "DO addNetwork rejected; falling back to suggestion API")
        }
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            joinViaSuggestion(mgr, ssid, password)
        } else {
            joinLegacy(mgr, ssid, password, replaceExisting)
        }
    }

    private fun joinViaSuggestion(mgr: WifiManager, ssid: String, password: String?): SuggestionResult {
        runCatching { mgr.removeNetworkSuggestions(emptyList()) }
            .onFailure { Log.w(TAG, "removeNetworkSuggestions(empty) failed: ${it.message}") }

        val builder = WifiNetworkSuggestion.Builder().setSsid(ssid)
        if (!password.isNullOrEmpty()) builder.setWpa2Passphrase(password)
        else builder.setIsAppInteractionRequired(false)

        val status = mgr.addNetworkSuggestions(listOf(builder.build()))
        return if (status == WifiManager.STATUS_NETWORK_SUGGESTIONS_SUCCESS) {
            _lastError.value = null
            SuggestionResult.Submitted
        } else {
            val message = "Wi-Fi suggestion rejected (status=$status)"
            _lastError.value = message
            SuggestionResult.Error(message)
        }
    }

    /**
     * Legacy join for API < 29 (Android 9 — the S8 fleet). On a Device Owner the
     * app can add/enable a network and toggle the radio, so this is the working
     * field-recovery path when the known AP is gone. Idempotent: replaces any
     * prior config for the same SSID, ensures the radio is on, and switches to
     * the new network (disableOthers=true).
     */
    @Suppress("DEPRECATION")
    private fun joinLegacy(
        mgr: WifiManager,
        ssid: String,
        password: String?,
        replaceExisting: Boolean,
    ): SuggestionResult {
        return runCatching {
            if (!mgr.isWifiEnabled) mgr.isWifiEnabled = true   // API < 29: app may toggle the radio
            val quoted = "\"$ssid\""
            val existing = runCatching { mgr.configuredNetworks }.getOrNull().orEmpty()
            // Drop any existing config the app created for this SSID (avoid dupes).
            existing.filter { it.SSID == quoted }
                .forEach { runCatching { mgr.removeNetwork(it.networkId) } }

            val conf = WifiConfiguration().apply {
                SSID = quoted
                if (password.isNullOrEmpty()) {
                    allowedKeyManagement.set(WifiConfiguration.KeyMgmt.NONE)           // open
                } else {
                    preSharedKey = "\"$password\""                                     // WPA/WPA2-PSK
                    allowedKeyManagement.set(WifiConfiguration.KeyMgmt.WPA_PSK)
                }
            }
            val netId = mgr.addNetwork(conf)
            if (netId < 0) return SuggestionResult.Error("addNetwork failed (netId=$netId)")
            pendingReplacement = if (replaceExisting) {
                PendingReplacement(
                    targetNetworkId = netId,
                    targetSsid = ssid,
                    oldNetworkIds = existing.map { it.networkId }.filter { it != netId }.toSet(),
                )
            } else null
            mgr.disconnect()
            val enabled = mgr.enableNetwork(netId, true)       // true = disable other networks
            mgr.reconnect()
            if (!enabled) {
                pendingReplacement = null
                return SuggestionResult.Error("enableNetwork failed")
            }
            finishReplacementIfConnected(mgr)
            _lastError.value = null
            SuggestionResult.Submitted
        }.getOrElse { e ->
            val message = "legacy WiFi join failed: ${e.message}"
            _lastError.value = message
            SuggestionResult.Error(message)
        }
    }

    fun stop() {
        scanReceiver?.let { rx -> runCatching { context.unregisterReceiver(rx) } }
        scanReceiver = null
    }

    @SuppressLint("MissingPermission")
    private fun registerReceiver() {
        if (scanReceiver != null) return
        val rx = object : BroadcastReceiver() {
            override fun onReceive(c: Context?, intent: Intent?) {
                val mgr = wifi ?: return
                when (intent?.action) {
                    WifiManager.SCAN_RESULTS_AVAILABLE_ACTION -> {
                        _scanResults.value = mgr.scanResults.mapNotNull(::toCandidate).distinctSorted()
                    }
                    WifiManager.NETWORK_STATE_CHANGED_ACTION -> finishReplacementIfConnected(mgr)
                }
            }
        }
        ContextCompat.registerReceiver(
            context, rx,
            IntentFilter().apply {
                addAction(WifiManager.SCAN_RESULTS_AVAILABLE_ACTION)
                addAction(WifiManager.NETWORK_STATE_CHANGED_ACTION)
            },
            ContextCompat.RECEIVER_NOT_EXPORTED,
        )
        scanReceiver = rx
    }

    @Suppress("DEPRECATION")
    private fun finishReplacementIfConnected(mgr: WifiManager) {
        val pending = pendingReplacement ?: return
        val info = runCatching { mgr.connectionInfo }.getOrNull() ?: return
        if (info.networkId != pending.targetNetworkId || info.supplicantState != SupplicantState.COMPLETED) return

        pending.oldNetworkIds.forEach { id -> runCatching { mgr.removeNetwork(id) } }
        runCatching { mgr.saveConfiguration() }
        pendingReplacement = null
        Log.i(TAG, "connected to ${pending.targetSsid}; removed ${pending.oldNetworkIds.size} old WiFi configs")
        onReplacementConnected(pending.targetSsid)
    }

    private fun toCandidate(sr: ScanResult): WifiCandidate? {
        val ssid = sr.SSID?.takeIf { it.isNotBlank() } ?: return null
        return WifiCandidate(
            ssid = ssid,
            bssid = sr.BSSID,
            rssi = sr.level,
            capabilities = sr.capabilities ?: "",
            secured = sr.capabilities?.contains("WPA") == true ||
                    sr.capabilities?.contains("WEP") == true,
        )
    }

    private fun List<WifiCandidate>.distinctSorted(): List<WifiCandidate> =
        groupBy { it.ssid }
            .map { (_, group) -> group.maxByOrNull { it.rssi } ?: group.first() }
            .sortedByDescending { it.rssi }

    companion object {
        private const val TAG = "WifiSetupHelper"
    }
}

private data class PendingReplacement(
    val targetNetworkId: Int,
    val targetSsid: String,
    val oldNetworkIds: Set<Int>,
)

data class WifiCandidate(
    val ssid: String,
    val bssid: String?,
    val rssi: Int,
    val capabilities: String,
    val secured: Boolean,
)

sealed class SuggestionResult {
    data object Submitted : SuggestionResult()
    data class Error(val message: String) : SuggestionResult()
}
