package com.dronesensor.app

import android.Manifest
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.view.View
import android.widget.ArrayAdapter
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.dronesensor.app.admin.KioskController
import com.dronesensor.app.audio.AudioCaptureService
import com.dronesensor.app.audio.ServiceStatus
import com.dronesensor.app.config.AppConfig
import com.dronesensor.app.databinding.ActivityMainBinding
import com.dronesensor.app.health.DeviceHealthSnapshot
import com.dronesensor.app.identity.DeviceIdentity
import com.dronesensor.app.setup.ConnectionPhase
import com.dronesensor.app.setup.SuggestionResult
import com.dronesensor.app.setup.WifiCandidate
import com.dronesensor.app.setup.WifiSetupHelper
import com.dronesensor.app.stream.StreamMetrics
import com.dronesensor.app.stream.StreamState
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private lateinit var kiosk: KioskController
    private lateinit var wifiSetup: WifiSetupHelper

    private val requestPermissions = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { _ -> startServiceIfPermitted() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        // Phone "name" = the (codeword) device id. The ingest endpoint URI is
        // deliberately NOT displayed — its hostname is telling.
        binding.valueDevice.text = DeviceIdentity.get(this).deviceId

        // Version: "Gen 3.${VERSION_CODE}", bumped on each release; also reported
        // to IoT Hub so OTA can compare against the desired version.
        binding.valueVersion.text = "Gen 3.${BuildConfig.VERSION_CODE}"

        binding.buttonStart.setOnClickListener { ensurePermissionsThenStart() }
        binding.buttonStop.setOnClickListener { AudioCaptureService.stop(this) }

        kiosk = KioskController(this)
        kiosk.applyKioskPolicies()

        // Production kiosk (Device Owner) is cloud-controlled only: no manual
        // Start/Stop on-device — capture is driven by IoT Hub C2D set-state from
        // the admin. The buttons stay for dev/installer (non-Device-Owner) builds.
        if (kiosk.isDeviceOwner) {
            binding.buttonStart.visibility = View.GONE
            binding.buttonStop.visibility = View.GONE
        }

        wifiSetup = WifiSetupHelper(this) { ssid ->
            ServiceStatus.setRecovery(false)
            binding.setupResultLabel.text = getString(R.string.setup_attempting, ssid)
            renderViewMode()
        }
        binding.setupScanButton.setOnClickListener { wifiSetup.scan() }
        binding.setupJoinButton.setOnClickListener { onJoinClicked() }

        observeServiceStatus()
        observeSetupSignals()
        observeUptime()
        observeRecovery()
    }

    /** Field WiFi recovery: when the watchdog flags no-network (AP presumed
     *  gone), surface the WiFi picker — inside lock-task — so an on-site operator
     *  can join a new network without a reboot loop or leaving kiosk. */
    private fun observeRecovery() {
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                ServiceStatus.recoveryActive.collect { renderViewMode() }
            }
        }
    }

    private fun observeUptime() {
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                val upSinceFmt = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)
                while (true) {
                    val elapsedMs = SystemClock.elapsedRealtime()
                    val bootMs = System.currentTimeMillis() - elapsedMs
                    binding.valueUpSince.text = upSinceFmt.format(Date(bootMs))
                    binding.valueUptime.text = formatUptime(elapsedMs)
                    val (pct, tempC) = DeviceHealthSnapshot.batteryForUi(this@MainActivity)
                    binding.valueBattery.text =
                        if (pct >= 0) String.format(Locale.US, "%d%%  ·  %.1f°C", pct, tempC) else "—"
                    delay(1_000)
                }
            }
        }
    }

    private fun formatUptime(elapsedMs: Long): String {
        val totalSec = elapsedMs / 1000
        val days = totalSec / 86_400
        val hours = (totalSec % 86_400) / 3600
        val minutes = (totalSec % 3600) / 60
        val seconds = totalSec % 60
        return when {
            days > 0 -> String.format(Locale.US, "%dd %dh %dm %ds", days, hours, minutes, seconds)
            hours > 0 -> String.format(Locale.US, "%dh %dm %ds", hours, minutes, seconds)
            else -> String.format(Locale.US, "%dm %ds", minutes, seconds)
        }
    }

    override fun onResume() {
        super.onResume()
        if (!ServiceStatus.running.value) ensurePermissionsThenStart()
        renderViewMode()
    }

    private fun renderViewMode() {
        val setupComplete = AppConfig.get(this).setupComplete
        val recovery = ServiceStatus.recoveryActive.value
        when {
            recovery -> {
                // WiFi recovery: show the picker but STAY in lock-task (no escape
                // to other apps) so an on-site operator can safely join a new
                // network. Auto-scan so SSIDs appear immediately.
                binding.statusContainer.visibility = View.GONE
                binding.setupContainer.visibility = View.VISIBLE
                binding.setupResultLabel.text = getString(R.string.recovery_pick_wifi)
                if (setupComplete) kiosk.enterLockTask(this)
                wifiSetup.scan()
            }
            setupComplete -> {
                binding.setupContainer.visibility = View.GONE
                binding.statusContainer.visibility = View.VISIBLE
                binding.valueDevice.text = DeviceIdentity.get(this).deviceId  // reflect adopted id
                kiosk.enterLockTask(this)
            }
            else -> {
                binding.setupContainer.visibility = View.VISIBLE
                binding.statusContainer.visibility = View.GONE
                kiosk.exitLockTask(this)
            }
        }
    }

    private fun observeServiceStatus() {
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                combine(ServiceStatus.state, ServiceStatus.metrics) { state, metrics ->
                    state to metrics
                }.collect { (state, metrics) -> renderStatus(state, metrics) }
            }
        }
    }

    private fun observeSetupSignals() {
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                ServiceStatus.connectionPhase.collect { phase ->
                    renderSetupPhase(phase)
                    if (phase.isTerminalSuccess) {
                        if (!AppConfig.get(this@MainActivity).setupComplete)
                            AppConfig.get(this@MainActivity).setupComplete = true
                        renderViewMode()
                    }
                }
            }
        }
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                wifiSetup.scanResults.collect { renderWifiList(it) }
            }
        }
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                wifiSetup.lastError.collect { msg ->
                    if (!msg.isNullOrBlank()) {
                        binding.setupResultLabel.text = getString(R.string.setup_failed, msg)
                    }
                }
            }
        }
    }

    private fun renderStatus(state: StreamState, metrics: StreamMetrics) {
        // Keep the displayed device id current: it changes when the phone adopts
        // its server-assigned name after enrollment/approval, so re-read the live
        // value each render instead of trusting the one set once in onCreate.
        binding.valueDevice.text = DeviceIdentity.get(this).deviceId

        val (label, color) = when (state) {
            StreamState.IDLE -> getString(R.string.state_idle) to Color.GRAY
            StreamState.CONNECTING -> getString(R.string.state_connecting) to Color.YELLOW
            StreamState.STREAMING -> getString(R.string.state_streaming) to Color.GREEN
            StreamState.RECONNECTING -> getString(R.string.state_reconnecting) to Color.YELLOW
            StreamState.ERROR -> getString(R.string.state_error) to Color.RED
        }
        binding.headerStatus.text = label
        binding.headerStatus.setTextColor(color)
        binding.statusDot.setBackgroundColor(color)

        binding.valueFramesSent.text = metrics.framesSent.toString()
        binding.valueDropped.text = metrics.droppedFrames.toString()
        binding.valueReconnects.text = metrics.reconnects.toString()
        binding.valueLastAck.text = if (metrics.lastAckTimestampMs == 0L) {
            getString(R.string.last_ack_never)
        } else {
            val ageSec = (System.currentTimeMillis() - metrics.lastAckTimestampMs) / 1000
            "${ageSec}s ago (seq ${metrics.lastAckedSequence})"
        }
    }

    private fun renderSetupPhase(phase: ConnectionPhase) {
        binding.setupPhaseLabel.text = phase.installerLabel
        val color = when (phase) {
            ConnectionPhase.CLOUD_AUTHENTICATED -> Color.parseColor("#2E7D32")
            ConnectionPhase.CLOUD_REACHABLE,
            ConnectionPhase.WIFI_CONNECTED,
            ConnectionPhase.CELLULAR_AVAILABLE,
            ConnectionPhase.WIFI_AVAILABLE,
            ConnectionPhase.SEARCHING_CELLULAR -> Color.parseColor("#F9A825")
            ConnectionPhase.NO_NETWORK,
            ConnectionPhase.NO_SIM_NO_WIFI -> Color.parseColor("#C62828")
        }
        binding.setupPhaseDot.setBackgroundColor(color)

        val cellularLabel = when (phase) {
            ConnectionPhase.NO_SIM_NO_WIFI -> getString(R.string.setup_no_sim)
            ConnectionPhase.SEARCHING_CELLULAR -> "Cellular: SIM present, searching for signal"
            ConnectionPhase.CELLULAR_AVAILABLE -> "Cellular: signal acquired"
            else -> "Cellular: standing by"
        }
        binding.setupCellularLabel.text = cellularLabel

        if (phase.isTerminalSuccess) {
            binding.setupResultLabel.text = getString(R.string.setup_signed_in)
        }
    }

    private fun renderWifiList(candidates: List<WifiCandidate>) {
        if (candidates.isEmpty()) {
            binding.setupSsidSpinner.adapter = ArrayAdapter(
                this, android.R.layout.simple_spinner_dropdown_item,
                arrayOf(getString(R.string.setup_searching)),
            )
            return
        }
        val labels = candidates.map { c ->
            val secure = if (c.secured) "" else " (open)"
            "${c.ssid}  [${c.rssi} dBm]$secure"
        }
        binding.setupSsidSpinner.adapter = ArrayAdapter(
            this, android.R.layout.simple_spinner_dropdown_item, labels,
        )
        binding.setupSsidSpinner.tag = candidates
    }

    @Suppress("UNCHECKED_CAST")
    private fun onJoinClicked() {
        val tag = binding.setupSsidSpinner.tag as? List<WifiCandidate>
        val pos = binding.setupSsidSpinner.selectedItemPosition
        val candidate = tag?.getOrNull(pos) ?: return
        val pwd = binding.setupPasswordInput.text?.toString()
        if (candidate.secured && pwd.isNullOrEmpty()) {
            binding.setupResultLabel.text = getString(R.string.setup_failed, "password required")
            return
        }
        binding.setupResultLabel.text = getString(R.string.setup_attempting, candidate.ssid)
        val replacing = ServiceStatus.recoveryActive.value
        when (val result = wifiSetup.suggest(
            candidate.ssid,
            pwd?.takeIf { candidate.secured },
            replaceExisting = replacing,
        )) {
            SuggestionResult.Submitted -> Unit
            is SuggestionResult.Error -> {
                binding.setupResultLabel.text = getString(R.string.setup_failed, result.message)
            }
        }
    }

    private fun ensurePermissionsThenStart() {
        val needed = buildList {
            if (!hasPermission(Manifest.permission.RECORD_AUDIO)) add(Manifest.permission.RECORD_AUDIO)
            if (!hasPermission(Manifest.permission.ACCESS_FINE_LOCATION)) {
                add(Manifest.permission.ACCESS_FINE_LOCATION)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
                !hasPermission(Manifest.permission.POST_NOTIFICATIONS)
            ) add(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (needed.isEmpty()) startServiceIfPermitted()
        else requestPermissions.launch(needed.toTypedArray())
    }

    private fun startServiceIfPermitted() {
        if (!hasPermission(Manifest.permission.RECORD_AUDIO)) return
        AudioCaptureService.start(this)
    }

    private fun hasPermission(name: String): Boolean =
        ContextCompat.checkSelfPermission(this, name) == PackageManager.PERMISSION_GRANTED
}
