package com.dronesensor.app

import android.Manifest
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.view.View
import android.view.WindowManager
import android.widget.ArrayAdapter
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.dronesensor.app.admin.KioskController
import com.dronesensor.app.audio.AudioCaptureService
import com.dronesensor.app.audio.ServiceStatus
import com.dronesensor.app.config.AppConfig
import com.dronesensor.app.databinding.ActivityMainBinding
import com.dronesensor.app.health.DeviceHealthSnapshot
import com.dronesensor.app.identity.DeviceIdentity
import com.dronesensor.app.identity.EnrollmentProvisioner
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

    // One-shot guard: under MDM kiosk (lock task) the permission dialog is
    // suppressed and auto-denied, so re-requesting on every onResume produces an
    // infinite pause/resume flash loop. Ask once per process; after a denial we
    // show a "grant via MDM" status instead of asking again.
    private var permissionsRequested = false

    private val requestPermissions = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { _ -> startServiceIfPermitted() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        applyKioskWindowFlags()
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        // Phone "name" = the (codeword) device id. The ingest endpoint URI is
        // deliberately NOT displayed — its hostname is telling.
        binding.valueDevice.text = DeviceIdentity.get(this).deviceId

        // Version: "Gen 3.${VERSION_CODE}", bumped on each release; also reported
        // to IoT Hub so OTA can compare against the desired version.
        binding.valueVersion.text = "Gen 3.${BuildConfig.VERSION_CODE}"

        kiosk = KioskController(this)
        kiosk.applyKioskPolicies()

        // No on-device Start/Stop — capture is service-driven (auto-starts) and
        // cloud-controlled via the signed /v1/device-config capture flag.

        wifiSetup = WifiSetupHelper(this) { ssid ->
            ServiceStatus.setRecovery(false)
            binding.setupResultLabel.text = getString(R.string.setup_attempting, ssid)
            renderViewMode()
        }
        binding.setupScanButton.setOnClickListener { wifiSetup.scan() }
        binding.setupJoinButton.setOnClickListener { onJoinClicked() }

        // Block the back gesture/button while we are the Device Owner kiosk.
        // Non-DO builds (USB direct load, dev) still get normal back behaviour.
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (kiosk.isDeviceOwner) return   // swallow — no escape from kiosk
                isEnabled = false
                onBackPressedDispatcher.onBackPressed()
                isEnabled = true
            }
        })

        observeServiceStatus()
        observeSetupSignals()
        observeUptime()
        observeRecovery()
    }

    private fun applyKioskWindowFlags() {
        // NB: we intentionally do NOT keep the screen on. Audio capture runs on the
        // service PARTIAL_WAKE_LOCK (CPU alive regardless of the display), so the
        // screen is free to sleep on its own timeout (≤60 s, set in KioskController)
        // — saves power and, more importantly, heat on sun-exposed field units.
        // Show over the lock screen and turn the screen on if it was off — needed
        // after a DPM.reboot() or watchdog reboot with no human present.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
        } else {
            @Suppress("DEPRECATION")
            window.addFlags(
                WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or
                WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON
            )
        }
        applyImmersiveMode()
    }

    private fun applyImmersiveMode() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        WindowInsetsControllerCompat(window, window.decorView).apply {
            hide(WindowInsetsCompat.Type.systemBars())
            systemBarsBehavior =
                WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        // Re-apply immersive mode when focus returns — the system can restore bars
        // on certain interactions (dialogs, toasts, incoming calls).
        if (hasFocus) applyImmersiveMode()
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
                    binding.valueEnrollment.text = enrollmentStatusText()
                    delay(1_000)
                }
            }
        }
    }

    /** Enrollment state + the kid-derived readback code. The readback matches the
     *  server's `readback_for(kid)` (SHA-256 of the kid, first 8 hex, XXXX-XXXX) —
     *  the admin compares it against the Pending Phones page before approving. */
    private fun enrollmentStatusText(): String {
        val readback = runCatching {
            val kid = DeviceIdentity.get(this).kid()
            val hex = java.security.MessageDigest.getInstance("SHA-256")
                .digest(kid.toByteArray(Charsets.UTF_8))
                .joinToString("") { String.format(Locale.US, "%02x", it) }
                .take(8).uppercase(Locale.US)
            "${hex.take(4)}-${hex.drop(4)}"
        }.getOrElse { "—" }
        return when (AppConfig.get(this).lastConsumedOtp) {
            "" -> "Not enrolled  ·  readback $readback"
            EnrollmentProvisioner.PENDING_SENTINEL ->
                "Pending approval  ·  readback $readback"
            else -> "Active  ·  readback $readback"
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
                if (setupComplete) applyKiosk()
                wifiSetup.scan()
            }
            setupComplete -> {
                binding.setupContainer.visibility = View.GONE
                binding.statusContainer.visibility = View.VISIBLE
                binding.valueDevice.text = DeviceIdentity.get(this).deviceId  // reflect adopted id
                applyKiosk()
            }
            else -> {
                binding.setupContainer.visibility = View.VISIBLE
                binding.statusContainer.visibility = View.GONE
                kiosk.exitLockTask(this)
            }
        }
    }

    /** Enter lock-task only when kiosk is enabled (cloud-toggleable, default on).
     *  When disabled we stay Device-Owner — OTA/streaming keep working — but the
     *  launcher is not locked, so an operator can reach Settings/Wi-Fi to debug. */
    private fun applyKiosk() {
        if (AppConfig.get(this).kioskEnabled) kiosk.enterLockTask(this)
        else kiosk.exitLockTask(this)
    }

    private fun observeServiceStatus() {
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                combine(ServiceStatus.state, ServiceStatus.metrics) { state, metrics ->
                    state to metrics
                }.collect { (state, metrics) -> renderStatus(state, metrics) }
            }
        }
        // Live kiosk toggle: when the cloud flips kiosk_enabled, enter/exit
        // lock-task immediately (no reboot needed).
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                ServiceStatus.kioskEnabled.collect { renderViewMode() }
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
        when {
            needed.isEmpty() -> startServiceIfPermitted()
            !permissionsRequested -> {
                permissionsRequested = true
                requestPermissions.launch(needed.toTypedArray())
            }
            else -> renderPermissionBlocked()
        }
    }

    private fun startServiceIfPermitted() {
        if (!hasPermission(Manifest.permission.RECORD_AUDIO)) {
            renderPermissionBlocked()
            return
        }
        AudioCaptureService.start(this)
    }

    /** Mic permission denied (typically: MDM kiosk suppressed the dialog). Surface
     *  the reason on-screen — the fix is a runtime-permission grant policy in the
     *  MDM console, not another dialog. */
    private fun renderPermissionBlocked() {
        binding.headerStatus.text = getString(R.string.state_permission_blocked)
        binding.headerStatus.setTextColor(Color.RED)
        binding.statusDot.setBackgroundColor(Color.RED)
    }

    private fun hasPermission(name: String): Boolean =
        ContextCompat.checkSelfPermission(this, name) == PackageManager.PERMISSION_GRANTED
}
