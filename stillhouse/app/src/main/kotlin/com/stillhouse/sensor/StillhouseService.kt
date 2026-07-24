package com.stillhouse.sensor

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.util.Log
import com.stillhouse.sensor.audio.RingBuffer
import com.stillhouse.sensor.audio.RingCapture
import com.stillhouse.sensor.detect.DetectionResult
import com.stillhouse.sensor.detect.DetectorHarness
import com.stillhouse.sensor.detect.EdgeDetector
import com.stillhouse.sensor.detect.GanonChaquopyDetector
import com.stillhouse.sensor.detect.SpecterDetector
import com.stillhouse.sensor.event.Distiller
import com.stillhouse.sensor.event.EventAudioPump
import com.stillhouse.sensor.admin.WipeHandler
import com.stillhouse.sensor.health.CrashReporter
import com.stillhouse.sensor.health.SohUploader
import com.stillhouse.sensor.health.DeviceHealthSnapshot
import com.stillhouse.sensor.identity.ConfigPoller
import com.stillhouse.sensor.identity.EnrollmentProvisioner
import com.stillhouse.sensor.identity.KeyRotator
import com.stillhouse.sensor.location.LocationProvider
import com.stillhouse.sensor.net.EventUploadQueue
import com.stillhouse.sensor.time.TimeSync
import com.stillhouse.sensor.update.OtaUpdater
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.util.concurrent.atomic.AtomicReference

/**
 * The always-on edge sensor. Wires the full Stillhouse chain:
 *
 *   RingCapture ─▶ RingBuffer ─▶ DetectorHarness(Specter) ─▶ Distiller
 *                                                              │
 *              EventAudioPump ◀── audio range requests ────────┤
 *                    │                                          │
 *              EventUploadQueue ◀── detection messages (priority)┘
 *                    │
 *              /v1/detections (msgs, priority) · /v1/bursts (event audio, spooled)
 *
 * Alongside it runs the SHARED management plane copied from Bonded — enrollment,
 * key rotation, SoH, signed config polling — so a Stillhouse device enrolls,
 * adopts its codeword id, rotates keys and reports SoH exactly like a phone.
 *
 * Everything is serialized onto one dispatcher where it must be (the Distiller is
 * single-threaded): detector results and the housekeeping tick both post through
 * [onDetectorResult] / the tick loop on the same scope.
 */
class StillhouseService : Service() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private lateinit var timeSync: TimeSync
    private lateinit var location: LocationProvider
    private lateinit var ring: RingBuffer
    private lateinit var capture: RingCapture
    private lateinit var detector: EdgeDetector
    private lateinit var harness: DetectorHarness
    private lateinit var distiller: Distiller
    private lateinit var pump: EventAudioPump
    private lateinit var queue: EventUploadQueue
    private lateinit var sohUploader: SohUploader
    private lateinit var configPoller: ConfigPoller
    private lateinit var keyRotator: KeyRotator
    private lateinit var enroll: EnrollmentProvisioner

    private val latest = AtomicReference(DetectionResult(false, 0f, 0f, 0f, 0, 0))
    private var pumpJob: Job? = null
    private var tickJob: Job? = null
    private var mgmtJob: Job? = null

    override fun onCreate() {
        super.onCreate()
        startForeground(NOTIF_ID, buildNotification("Stillhouse — arming"))

        timeSync = TimeSync(this)
        location = LocationProvider(this).also { it.start() }
        ring = RingBuffer(StillhouseConfig.SAMPLE_RATE_HZ, StillhouseConfig.RING_SECONDS) { timeSync.nowMs() }
        capture = RingCapture(this, ring) { timeSync.nowMs() }

        detector = createDetector()
        queue = EventUploadQueue(this, filesDir, StillhouseConfig.SPOOL_MAX_BYTES, location)
        pump = EventAudioPump(this, ring, queue, location)
        distiller = Distiller(pump) { timeSync.nowMs() }
        harness = DetectorHarness(ring, detector, ::onDetectorResult)

        // Shared management plane (self-driving, ported from Bonded). Callbacks
        // route capture-gate / OTA / remote-command / deprovision into Stillhouse.
        sohUploader = SohUploader(this)
        enroll = EnrollmentProvisioner(this)
        keyRotator = KeyRotator(this, onDeprovisioned = { enroll.resetAndReenroll() })
        configPoller = ConfigPoller(
            this,
            onConfig = { enabled -> setCaptureEnabled(enabled) },
            onOta = { desired -> OtaUpdater(this) { /* SoH carries appVersion; no twin report */ }.onDesired(desired) },
            onCommand = { action -> onRemoteCommand(action) },
        )

        timeSync.start()
        queue.start()
        capture.start()
        harness.start()
        startPump()
        startTick()
        enroll.startRetryLoop()
        keyRotator.start()
        configPoller.start()
        startSoh()
        Log.i(TAG, "Stillhouse service up")
    }

    /** Cloud is the authority for capture on/off (Device-Owner kiosk). Off = keep
     *  the mic/ring running but pause the DETECTOR (so no events fire). */
    @Volatile private var captureEnabled = true
    @Volatile private var lastSohOkMs = 0L   // last successful SoH heartbeat
    private fun setCaptureEnabled(enabled: Boolean) {
        captureEnabled = enabled
        if (enabled) harness.start() else harness.stop()
        Log.i(TAG, "capture_enabled=$enabled")
    }

    /** Build the configured detector backend. GANON (real, via Chaquopy) is the
     *  default; if it can't start (Chaquopy/GANON pkg missing) fall back to the
     *  native placeholder so the sensor still runs rather than crash-looping. */
    @Volatile private var detectorBackend = "?"   // which backend actually started (SoH)
    private fun createDetector(): EdgeDetector {
        if (StillhouseConfig.DETECTOR_BACKEND == "ganon") {
            runCatching { return GanonChaquopyDetector.create(this).also { detectorBackend = "ganon" } }
                .onFailure { Log.e(TAG, "GANON backend failed to start; falling back to native: ${it.message}") }
        }
        return SpecterDetector.create(this).also { detectorBackend = "specter-native" }
    }

    /** Detector verdicts feed the event engine; keep the latest for the UI. */
    private fun onDetectorResult(r: DetectionResult) {
        latest.set(r)
        distiller.onResult(r)
        publishStatus()
    }

    /** Extract + enqueue newly-available event audio on a short timer.
     *  Failures are LOGGED (rate-limited) — a bare runCatching here once hid a
     *  permanently-broken audio path behind total silence. */
    private var lastPumpErrMs = 0L
    private fun startPump() {
        pumpJob = scope.launch {
            while (isActive) {
                try { pump.pump() } catch (t: Throwable) {
                    val now = System.currentTimeMillis()
                    if (now - lastPumpErrMs > 30_000) {
                        lastPumpErrMs = now
                        Log.e(TAG, "event-audio pump failed (will keep retrying)", t)
                    }
                }
                delay(1_000)
            }
        }
    }

    /** Distiller housekeeping — still-active heartbeats + event close — on the detector cadence. */
    private fun startTick() {
        tickJob = scope.launch {
            while (isActive) { runCatching { distiller.tick() }; delay(StillhouseConfig.HOP_MS) }
        }
    }

    /** Signed SoH heartbeat every 60 s (management plane). Uses the ported
     *  DeviceHealthSnapshot.reportedSoh + SohUploader — same schema Bonded reports,
     *  so a Stillhouse device shows on the admin Sensors page identically. */
    private fun startSoh() {
        mgmtJob = scope.launch {
            while (isActive) {
                postSohOnce()
                updateNotification()
                delay(60_000)
            }
        }
    }

    /** Build + POST one signed SoH heartbeat. Extracted so the `locate` command can
     *  push a fresh coord immediately instead of waiting for the 60 s loop. */
    private suspend fun postSohOnce() {
        runCatching {
                    val loc = location.state.value
                    val soh = DeviceHealthSnapshot.reportedSoh(this@StillhouseService, loc, CrashReporter.take(this@StillhouseService))
                        .toMutableMap().apply {
                            // Stillhouse-specific SoH: event phase + spool depth so the
                            // operator can see the edge detector is alive + draining.
                            put("edgePhase", distiller.phase.name)
                            put("spoolBytes", queue.spoolBytes())
                            put("pendingMsgs", queue.pendingMessages())
                            put("captureEnabled", captureEnabled)
                            // Audio-path liveness: this failure mode used to be
                            // invisible (detections flowed, audio silently didn't).
                            put("captureRunning", capture.running)
                            // Bonded-canonical key too, so the admin Sensors page
                            // reads capture liveness the same way across both apps.
                            put("captureActive", capture.running)
                            put("captureRestarts", capture.restarts)
                            put("ringAgeS", if (ring.newestMs() == 0L) -1
                                else ((timeSync.nowMs() - ring.newestMs()) / 1000L).coerceAtLeast(0))
                            put("pumpedBursts", pump.pumpedBursts)
                            put("audioSent", queue.audioSentCount())
                            put("audioFailed", queue.audioFailedCount())
                            put("pumpState", pump.debugState())
                            put("spoolFailures", queue.spoolFailureCount())
                            put("audioMemQueued", queue.memQueued())
                            // which detector actually started (GANON is retried each
                            // boot and silently falls back — thresholds differ)
                            put("detectorBackend", detectorBackend)
                            put("spoolKeyMode", queue.spoolKeyMode())  // 0 keystore, 1 recreated, 2 file
                        }
                    if (sohUploader.post(soh, timeSync.nowMs(), loc))
                        lastSohOkMs = System.currentTimeMillis()   // "connected" + last-upload clock
                }
    }

    private fun updateNotification() {
        val r = latest.get()
        val phase = distiller.phase
        val spool = queue.spoolBytes() / 1024
        val txt = "$phase · corr=${"%.2f".format(r.correlation)} · spool=${spool}KB · pend=${queue.pendingMessages()}"
        (getSystemService(NOTIFICATION_SERVICE) as NotificationManager)
            .notify(NOTIF_ID, buildNotification(txt))
        publishStatus()
    }

    /** Lightweight status snapshot for the MainActivity screen (no backend detail).
     *  Cheap — refreshed on every detector tick so the screen is live. */
    private fun publishStatus() {
        val r = latest.get()
        status = Status(
            edgePhase = distiller.phase.name,
            correlation = r.correlation,
            spoolKb = queue.spoolBytes() / 1024,
            pendingMsgs = queue.pendingMessages(),
            captureEnabled = captureEnabled,
            sentCount = queue.sentCount(),
            // Last upload = most recent of an event item OR a SoH heartbeat, so a
            // quiet-but-healthy edge device reads "Xs ago", not "never".
            lastUploadMs = maxOf(queue.lastUploadMs(), lastSohOkMs),
            atMs = System.currentTimeMillis(),
        )
    }

    /** Signed remote command (wipe/reboot), the C2D replacement. */
    private fun onRemoteCommand(action: String) {
        when (action.lowercase()) {
            "wipe" -> WipeHandler(this).execute("remote-wipe-command")
            "reboot" -> runCatching {
                val dpm = getSystemService(DEVICE_POLICY_SERVICE) as android.app.admin.DevicePolicyManager
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N)
                    dpm.reboot(android.content.ComponentName(this, com.stillhouse.sensor.admin.DeviceOwnerReceiver::class.java))
            }.onFailure { Log.w(TAG, "reboot failed: ${it.message}") }
            "locate", "gps", "gps_fix", "fix" -> {
                Log.i(TAG, "remote locate — forcing high-accuracy GPS fix")
                location.forceHighAccuracyFix(timeoutMs = 60_000) { fix ->
                    Log.i(TAG, "locate: ${fix?.let { "${it.latitude},${it.longitude} ±${it.accuracyM}m" } ?: "no GPS fix (timeout)"}")
                    scope.launch { postSohOnce() }   // push the fresh coord at once
                }
            }
            else -> Log.w(TAG, "unknown remote command: $action")
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_STICKY
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        harness.stop(); capture.stop(); queue.stop()
        pumpJob?.cancel(); tickJob?.cancel(); mgmtJob?.cancel()
        enroll.stopRetryLoop(); keyRotator.stop(); configPoller.stop(); timeSync.stop()
        detector.close(); location.stop(); scope.cancel()
        super.onDestroy()
    }

    private fun buildNotification(text: String): Notification {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(CHANNEL, "Stillhouse sensor", NotificationManager.IMPORTANCE_LOW)
            (getSystemService(NOTIFICATION_SERVICE) as NotificationManager).createNotificationChannel(ch)
        }
        return Notification.Builder(this, CHANNEL)
            .setContentTitle("Stillhouse")
            .setContentText(text)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .build()
    }

    /** Live edge-detector status for the status screen (no destination/backend). */
    data class Status(
        val edgePhase: String,
        val correlation: Float,
        val spoolKb: Long,
        val pendingMsgs: Int,
        val captureEnabled: Boolean,
        val sentCount: Int,
        val lastUploadMs: Long,
        val atMs: Long,
    )

    companion object {
        private const val TAG = "StillhouseService"
        private const val CHANNEL = "stillhouse"
        private const val NOTIF_ID = 42

        /** Latest detector status snapshot, read by [MainActivity]. */
        @Volatile var status: Status? = null

        fun start(ctx: Context) {
            val i = Intent(ctx, StillhouseService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) ctx.startForegroundService(i) else ctx.startService(i)
        }
    }
}
