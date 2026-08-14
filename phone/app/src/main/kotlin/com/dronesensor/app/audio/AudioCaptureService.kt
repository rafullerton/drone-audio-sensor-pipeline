package com.dronesensor.app.audio

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.app.admin.DevicePolicyManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import com.dronesensor.app.MainActivity
import com.dronesensor.app.R
import com.dronesensor.app.admin.DeviceOwnerReceiver
import com.dronesensor.app.admin.WipeHandler
import com.dronesensor.app.EdgeConfig
import com.dronesensor.app.config.AppConfig
import com.dronesensor.app.detect.DetectionResult
import com.dronesensor.app.detect.DetectorHarness
import com.dronesensor.app.detect.EdgeDetector
import com.dronesensor.app.detect.GanonChaquopyDetector
import com.dronesensor.app.event.Distiller
import com.dronesensor.app.event.EventAudioPump
import com.dronesensor.app.health.HealthReporter
import com.dronesensor.app.health.ImuProbe
import com.dronesensor.app.mag.MagCollector
import com.dronesensor.app.mag.MagUploader
import com.dronesensor.app.identity.DeviceIdentity
import com.dronesensor.app.net.EventUploadQueue
import com.dronesensor.app.iot.ConnectionStatus
import com.dronesensor.app.iot.DeviceCommand
import com.dronesensor.app.iot.IotHubManager
import com.dronesensor.app.location.LocationProvider
import com.dronesensor.app.net.TlsClients
import com.dronesensor.app.setup.ConnectionPhase
import com.dronesensor.app.setup.ConnectivityMonitor
import com.dronesensor.app.setup.ConnectivityWatchdog
import com.dronesensor.app.stream.AudioUploader
import com.dronesensor.app.stream.StreamMetrics
import com.dronesensor.app.time.TimeSync
import com.dronesensor.app.stream.StreamState
import com.dronesensor.app.update.OtaUpdater
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import org.json.JSONObject

class AudioCaptureService : Service() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var producer: AudioFrameProducer? = null
    private var timeSync: TimeSync? = null
    private var uploader: AudioUploader? = null

    // Unified-app capture gating: cloud capture_enabled AND capture_mode together
    // decide whether the raw uploader streams AND whether the on-device detector
    // runs. "raw"=stream only; "edge"=detect only; "both"=stream + detect.
    @Volatile private var captureEnabled = true
    @Volatile private var captureMode = "raw"

    // Bonded 4.2: opt-in preference for a USB-audio input device (TYPE_USB_DEVICE, a
    // standalone USB-C mic) as the capture source. Read live by the producer at each
    // capture (re)start via the supplier below; toggled by the signed config
    // (prefer_usb_mic) and persisted in AppConfig. Default false.
    @Volatile private var preferUsbMic = false

    // Bonded 4.0 edge chain — built LAZILY on first edge/both (GANON via Chaquopy is
    // heavy, so raw-only phones never pay for it) and kept warm across mode toggles;
    // closed only in onDestroy. The ring is fed off the producer's onDecimated tee,
    // but only while detectorActive so raw mode costs no RAM/CPU.
    private var ring: RingBuffer? = null
    private var detector: EdgeDetector? = null
    private var harness: DetectorHarness? = null
    private var distiller: Distiller? = null
    private var pump: EventAudioPump? = null
    private var eventQueue: EventUploadQueue? = null
    private var pumpJob: Job? = null
    private var tickJob: Job? = null
    @Volatile private var detectorActive = false
    @Volatile private var detectorBackend = "none"      // which edge backend started (SoH)
    @Volatile private var latestResult = DetectionResult(false, 0f, 0f, 0f, 0, 0)
    // Phase 3: last pushed GANON config (applied on arrival if the detector is up,
    // else re-applied when the detector is next built).
    @Volatile private var pendingGanon: JSONObject? = null
    private var iotHub: IotHubManager? = null
    private var ota: OtaUpdater? = null
    private var locationProvider: LocationProvider? = null
    private var watchdog: AudioWatchdog? = null
    private var healthReporter: HealthReporter? = null
    // Bonded 4.5: IMU + 50 Hz magnetometer, delivered on the DATA cadence (the 5 s
    // audio-burst period) rather than the 60 s SoH heartbeat. The radio is already
    // up for every burst, so a frame rides along without waking anything extra.
    // SINGLE owner for the probe: sampleAndDrain() drains the significant-motion
    // latch, so two callers would race and each see a fraction of the events.
    private var imuProbe: ImuProbe? = null
    private var magCollector: MagCollector? = null
    private var magUploader: MagUploader? = null
    private var magJob: Job? = null
    @Volatile private var magEnabled = true
    @Volatile private var lastMagOk: Boolean? = null
    private var connectivityMonitor: ConnectivityMonitor? = null
    private var connectivityWatchdog: ConnectivityWatchdog? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var restrictionsReceiver: BroadcastReceiver? = null
    private var simKnoxReceiver: BroadcastReceiver? = null
    private var enrollmentProvisioner: com.dronesensor.app.identity.EnrollmentProvisioner? = null
    private var observerJob: Job? = null
    private var phaseObserverJob: Job? = null

    override fun onCreate() {
        super.onCreate()
        ensureNotificationChannel()
        acquireWakeLock()
        ServiceStatus.setRunning(true)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startInForeground()

        if (producer == null) {
            val config = AppConfig.get(this)
            val loc = LocationProvider(this)
            // WiFi-only SNTP time correction (hourly) — WiFi-only phones get no
            // cellular NITZ, so their RTC drifts. nowMs() stamps each burst with
            // corrected time on WiFi, raw device clock on cellular. When the
            // system clock has drifted >2 s, a Device Owner build also hard-sets
            // it (Knox builds aren't DO — Knox Manage owns date/time policy there).
            val kioskCtl = com.dronesensor.app.admin.KioskController(this)
            val ts = TimeSync(this, onLargeSkew = { correctedNow ->
                if (kioskCtl.trySetSystemTime(correctedNow)) {
                    android.util.Log.i("AudioCaptureService", "system clock corrected via SNTP")
                }
            }).also { it.start() }
            // Edge ring (Bonded 4.0): a RAM ring the detector pulls windows from,
            // fed off the SAME decimated 16 kHz stream the uploader sees via the
            // producer's onDecimated tee — one AudioRecord, numerics match the cloud
            // cascade. Only appended while detectorActive so raw mode pays nothing.
            val edgeRing = RingBuffer(config.sampleRateHz, EdgeConfig.RING_SECONDS) { ts.nowMs() }
            ring = edgeRing
            // Seed the USB-mic preference from persisted config before capture starts
            // so a reboot honours the last cloud value on the first AudioRecord open.
            preferUsbMic = config.preferUsbMic
            val p = AudioFrameProducer(
                context = this,
                sampleRateHz = config.sampleRateHz,
                frameDurationMs = config.burstDurationMs,   // 5-second bursts
                queueCapacity = config.maxLocalQueueBursts,
                clock = ts::nowMs,
                onDecimated = { buf, n -> if (detectorActive) edgeRing.append(buf, n) },
                preferUsbMic = { preferUsbMic },
            )
            val up = AudioUploader(this, p, loc)

            // Management plane — IoT Hub. Commands and twin (config + OTA) flow
            // down; SoH telemetry flows up.
            val otaUpdater = OtaUpdater(this) { props ->
                iotHub?.reportTwin(props)
                // The IoT twin sink is decommissioned, so also stash the OTA
                // outcome locally -> surfaced in SoH, making a stuck update
                // (e.g. a download that never completes) diagnosable remotely.
                (props["ota"] as? Map<*, *>)?.let { o ->
                    (o["phase"] as? String)?.let { config.lastOtaPhase = it }
                    config.lastOtaError = (o["error"] as? String) ?: ""
                    (o["targetVersionCode"] as? Int)?.let { if (it > 0) config.lastOtaTargetVc = it }
                }
            }
            // IoT cutover: the management plane is OFF by default — identity/config/
            // SoH/OTA/commands all run over the signed paths (KeyRotator /
            // ConfigPoller / SohUploader). hub is null unless iotEnabled is set
            // (legacy fallback). When null nothing touches IoT Hub.
            val hub = if (config.iotEnabled) IotHubManager(
                context = this,
                onCommand = { cmd -> handleCommand(cmd) },
                onDesired = { desired -> handleDesired(desired, otaUpdater) },
            ) else null

            val wd = AudioWatchdog(p, onUnrecoverable = { escalateCaptureRecovery() })
            val hr = HealthReporter(this, p, up, hub, loc, config.healthReportIntervalMs, wd,
                edgeSoh = ::buildEdgeSoh,
                magSoh = { magCollector?.sohFields() ?: emptyMap() })
            imuProbe = ImuProbe(this).also { it.start() }
            magUploader = MagUploader(this)
            // Delivery period = the burst duration, so mag frames land on the same
            // cadence as audio. It also CAPS the sensor-hub batch window: batching
            // for longer than we ship would only add latency.
            magCollector = MagCollector(
                this,
                deliverySeconds = (config.burstDurationMs / 1000).coerceAtLeast(1),
            ).also { if (magEnabled) it.start() }
            startMagLoop()
            // Enrollment owner — created here so KeyRotator can hand off to it when
            // the server reports this device was deprovisioned (→ reset + re-enroll).
            val ep = com.dronesensor.app.identity.EnrollmentProvisioner(this)
            enrollmentProvisioner = ep
            val kr = com.dronesensor.app.identity.KeyRotator(this, onDeprovisioned = ep::resetAndReenroll)
            // Operational config via the signed /v1/device-config path (IoT-twin
            // `desired` + C2D + OTA replacement): cloud-authoritative capture
            // on/off, OTA descriptor, and remote commands (wipe/reboot).
            val cp = com.dronesensor.app.identity.ConfigPoller(
                this,
                onConfig = { enabled -> captureEnabled = enabled; applyCapture() },
                onOta = { desired -> otaUpdater.onDesired(desired) },
                onCommand = { action -> executeRemoteAction(action) },
                // Unified-app capture mode (raw|edge|both): gates raw uploader + detector.
                onMode = { mode -> captureMode = mode; applyCapture() },
                // Phase 3: pushed GANON config/template — reload the running detector
                // (or stash until one is built) with a baked-in fallback on failure.
                onGanon = { g -> onGanonPush(g) },
                onTuning = { cfg ->
                    // Cloud-toggled kiosk. Default true (fail-safe to kiosk) so a
                    // config that omits the field never drops lock-task. The UI
                    // (MainActivity) observes ServiceStatus to enter/exit live.
                    val k = cfg.optBoolean("kiosk_enabled", true)
                    if (k != config.kioskEnabled) config.kioskEnabled = k
                    ServiceStatus.setKioskEnabled(k)
                    // USB-audio external mic preference (default off, persisted). The
                    // producer reads it at capture (re)start, so a live change is
                    // applied by recycling the recorder — same stop()/start() the
                    // watchdog uses; the burst sequence + edge ring survive it.
                    val u = cfg.optBoolean("prefer_usb_mic", config.preferUsbMic)
                    if (u != preferUsbMic) {
                        preferUsbMic = u
                        config.preferUsbMic = u
                        Log.i(TAG, "prefer_usb_mic -> $u; recycling capture to re-select input")
                        producer?.runCatching { stop(); start() }
                    }
                    // Magnetometer is cloud-steerable, same keys as Gauger: kill it
                    // fleet-wide or retune the rate with no rebuild/OTA. An absent
                    // `mag_enabled` leaves the current state alone.
                    if (cfg.has("mag_enabled")) {
                        val want = cfg.optBoolean("mag_enabled", true)
                        if (want != magEnabled) {
                            magEnabled = want
                            if (want) magCollector?.start() else magCollector?.stop()
                            Log.i(TAG, "mag capture -> $want (cloud config)")
                        }
                    }
                    cfg.optInt("mag_rate_hz", 0).takeIf { it > 0 }?.let {
                        if (magEnabled) magCollector?.setRate(it)
                    }
                },
            )
            // Reflect the persisted kiosk setting immediately at start (before the
            // first config poll) so a reboot honors the last cloud value.
            ServiceStatus.setKioskEnabled(config.kioskEnabled)

            producer = p
            timeSync = ts
            uploader = up
            iotHub = hub
            ota = otaUpdater
            locationProvider = loc
            watchdog = wd
            healthReporter = hr

            val cm = ConnectivityMonitor(
                context = this,
                streamState = up.state,
                // No IoT means there is no management connection to authenticate.
                // Keep this DISCONNECTED so an associated AP without validated
                // internet can still enter Wi-Fi recovery; successful audio
                // uploads (STREAMING) remain the cloud-reachability signal.
                iotStatus = hub?.status ?: MutableStateFlow(ConnectionStatus.DISCONNECTED),
            )
            val cwd = ConnectivityWatchdog(this, cm.phase)
            connectivityMonitor = cm
            connectivityWatchdog = cwd

            loc.start()
            p.start()
            // Resume the persisted capture mode before the first config poll, so a
            // reboot honours the last cloud value (raw streams; edge stays silent).
            captureMode = config.captureMode
            applyCapture()
            hub?.start()
            wd.start()
            hr.start()
            kr.start()
            cp.start()
            cm.start()
            cwd.start()

            // Knox batch enrollment (Case 1): pick up a managed-config OTP now, and
            // react to Knox pushing/changing it. EnrollmentProvisioner reads
            // RestrictionsManager and (re)enrolls with a fresh key when the OTP is new.
            scope.launch { ep.maybeEnroll() }
            ep.startRetryLoop()
            val rc = object : BroadcastReceiver() {
                override fun onReceive(c: Context?, i: Intent?) { scope.launch { ep.maybeEnroll() } }
            }
            ContextCompat.registerReceiver(this, rc,
                IntentFilter(Intent.ACTION_APPLICATION_RESTRICTIONS_CHANGED),
                ContextCompat.RECEIVER_NOT_EXPORTED)
            restrictionsReceiver = rc
            if (com.dronesensor.app.BuildConfig.DEBUG) {
                // TEST-ONLY: simulate Knox delivering the OTP via managed config —
                // as Device Owner, set our own enrollment_otp restriction, which
                // fires ACTION_APPLICATION_RESTRICTIONS_CHANGED -> maybeEnroll().
                val sim = object : BroadcastReceiver() {
                    override fun onReceive(c: Context?, i: Intent?) {
                        val otp = i?.getStringExtra("otp")?.takeIf { it.isNotBlank() } ?: return
                        val dpm = ContextCompat.getSystemService(this@AudioCaptureService, DevicePolicyManager::class.java)
                        val admin = DeviceOwnerReceiver.componentName(this@AudioCaptureService)
                        if (dpm?.isDeviceOwnerApp(packageName) == true) {
                            dpm.setApplicationRestrictions(admin, packageName,
                                Bundle().apply { putString("enrollment_otp", otp) })
                            Log.i(TAG, "SIM_KNOX_OTP: set managed-config OTP (DO)")
                        }
                        scope.launch { ep.maybeEnroll() }
                    }
                }
                ContextCompat.registerReceiver(this, sim,
                    IntentFilter("com.dronesensor.app.SIM_KNOX_OTP"), ContextCompat.RECEIVER_EXPORTED)
                simKnoxReceiver = sim
            }

            observerJob = scope.launch {
                combine(up.state, up.metrics) { state, metrics -> state to metrics }
                    .collect { (state, metrics) -> ServiceStatus.update(state, metrics) }
            }
            phaseObserverJob = scope.launch {
                cm.phase.collect { ServiceStatus.updatePhase(it) }
            }
        }

        return START_STICKY
    }

    /**
     * Apply the current capture gate. The mode + capture_enabled together decide
     * two independent sinks off the single AudioRecord:
     *  - raw uploader streams when enabled AND mode in {raw, both}
     *  - on-device detector runs when enabled AND mode in {edge, both}
     */
    private fun applyCapture() {
        val streamRaw = captureEnabled && (captureMode == "raw" || captureMode == "both")
        val runDetector = captureEnabled && (captureMode == "edge" || captureMode == "both")
        if (streamRaw) uploader?.start() else uploader?.stop()
        if (runDetector) startEdgeDetector() else stopEdgeDetector()
        Log.i(TAG, "applyCapture: enabled=$captureEnabled mode=$captureMode streamRaw=$streamRaw runDetector=$runDetector")
    }

    /** Start the on-device GANON edge chain (edge/both). The chain is built lazily on
     *  first use — GANON via Chaquopy is heavy — then kept warm across toggles
     *  (closed only in onDestroy). If GANON can't start (pkg missing / OOM) it logs
     *  and leaves the detector off; the raw path is unaffected. */
    private fun startEdgeDetector() {
        if (detectorActive) return
        val theRing = ring ?: return
        val loc = locationProvider
        val ts = timeSync
        if (loc == null || ts == null) { Log.w(TAG, "edge: service not ready yet"); return }
        if (detector == null) {
            val d = createDetector() ?: return   // GANON failed — stay raw-capable, no crash
            detector = d
            val q = EventUploadQueue(this, filesDir, EdgeConfig.SPOOL_MAX_BYTES, loc)
            eventQueue = q
            val pmp = EventAudioPump(this, theRing, q, loc)
            pump = pmp
            distiller = Distiller(pmp) { ts.nowMs() }
            harness = DetectorHarness(theRing, d, ::onDetectorResult)
        }
        eventQueue?.start()
        harness?.start()
        startPump()
        startTick()
        detectorActive = true
        // Apply any GANON config that was pushed while the detector was idle.
        (detector as? GanonChaquopyDetector)?.let { d -> pendingGanon?.let { applyGanonConfig(d, it) } }
        Log.i(TAG, "edge detector started (backend=$detectorBackend)")
    }

    /** Stop the detector chain (mode -> raw, or capture disabled). Keeps the built
     *  objects warm so switching back to edge is instant (no Chaquopy re-init). */
    private fun stopEdgeDetector() {
        if (!detectorActive) return
        detectorActive = false
        harness?.stop()
        eventQueue?.stop()
        pumpJob?.cancel(); pumpJob = null
        tickJob?.cancel(); tickJob = null
        Log.i(TAG, "edge detector stopped")
    }

    /** GANON (Chaquopy) is the only edge backend in Bonded 4.0 — no native fallback. */
    private fun createDetector(): EdgeDetector? =
        runCatching { GanonChaquopyDetector.create(this).also { detectorBackend = "ganon" } }
            .onFailure { Log.e(TAG, "GANON edge backend failed to start: ${it.message}") }
            .getOrNull()

    /** Detector verdict -> event engine (single-threaded Distiller). */
    private fun onDetectorResult(r: DetectionResult) {
        latestResult = r
        distiller?.onResult(r)
    }

    private var lastPumpErrMs = 0L
    /** Extract + enqueue newly-available event audio on a short timer. Failures are
     *  logged (rate-limited) — a bare catch here once hid a dead audio path. */
    private fun startPump() {
        if (pumpJob?.isActive == true) return
        pumpJob = scope.launch {
            while (isActive) {
                try { pump?.pump() } catch (t: Throwable) {
                    val now = System.currentTimeMillis()
                    if (now - lastPumpErrMs > 30_000) { lastPumpErrMs = now; Log.e(TAG, "event-audio pump failed", t) }
                }
                delay(1_000)
            }
        }
    }

    /** Distiller housekeeping — still-active heartbeats + event close — on the detector cadence. */
    private fun startTick() {
        if (tickJob?.isActive == true) return
        tickJob = scope.launch {
            while (isActive) { runCatching { distiller?.tick() }; delay(EdgeConfig.HOP_MS) }
        }
    }

    /** Edge/GANON SoH block (Bonded 4.0), merged into every HealthReporter heartbeat.
     *  `captureMode` is always present so the admin sees which mode each phone is in;
     *  the GANON config/state block appears once the detector has been built (edge/
     *  both). The config identity is BAKED in Phase 2 (mirrors ganon_bridge defaults);
     *  Phase 3's config push reports the actually-loaded config from the bridge and
     *  flips ganonConfigSource "baked-in" -> "pushed". This is the read-back that
     *  confirms, per phone, which GANON config is really running. */
    private fun buildEdgeSoh(): Map<String, Any?> {
        val m = mutableMapOf<String, Any?>("captureMode" to captureMode)
        val d = detector
        if (d != null) {
            m["ganonBackend"] = detectorBackend                       // "ganon" (only backend in 4.0)
            m["ganonActive"] = detectorActive
            m["ganonName"] = EdgeConfig.EDGE_VALIDATOR_NAME           // "Cask"
            m["ganonVersion"] = EdgeConfig.GANON_VERSION              // "v6p"
            // LIVE config identity from the bridge — reflects a pushed config so the
            // admin can confirm a Phase 3 push landed (config_version + source
            // "pushed"). Falls back to the baked constants if the query fails.
            val info = (d as? GanonChaquopyDetector)
                ?.let { runCatching { JSONObject(it.configInfo()) }.getOrNull() }
            m["ganonConfigVersion"] = info?.optInt("config_version", 0) ?: 0
            m["ganonConfigSource"] = info?.optString("source") ?: EdgeConfig.GANON_CONFIG_SOURCE
            m["ganonDetectionConfig"] = info?.optString("detection_config") ?: EdgeConfig.GANON_DETECTION_CONFIG
            m["ganonTemplateBank"] = info?.optString("template_bank") ?: EdgeConfig.GANON_TEMPLATE_BANK
            m["ganonProbTpThreshold"] = EdgeConfig.PROB_TP_THRESHOLD
            m["ganonWindowMs"] = EdgeConfig.WINDOW_MS
            m["ganonHopMs"] = EdgeConfig.HOP_MS
            distiller?.let { m["edgePhase"] = it.phase.name }
            eventQueue?.let { m["edgeSpoolBytes"] = it.spoolBytes(); m["edgePendingMsgs"] = it.pendingMessages() }
            m["edgeCorrelation"] = latestResult.correlation
        }
        return m
    }

    /** Phase 3: a pushed GANON config arrived (ConfigPoller, version-gated). Apply it
     *  now if the detector is up, else stash it for when the detector is next built. */
    /**
     * Ship one magnetometer frame per audio-burst period, carrying the IMU snapshot
     * with it. This is the DATA cadence, not the SoH cadence: a 5 s frame costs ~24%
     * more bytes/minute than a 60 s one (the FLAC container overhead is amortised
     * over fewer samples), which buys freshness on a phone whose radio is already up
     * every 5 s for audio.
     *
     * Independent of the SoH loop and of audio upload — a failed frame must not cost
     * a heartbeat or a burst, and vice versa. Frames are memory-only on the device
     * with no retry, so a failed upload loses that frame; `magDeliveryOk` says so.
     */
    private fun startMagLoop() {
        if (magJob?.isActive == true) return
        val periodMs = AppConfig.get(this).burstDurationMs.toLong().coerceAtLeast(1_000L)
        magJob = scope.launch {
            while (isActive) {
                delay(periodMs)
                if (!magEnabled) continue
                val frame = runCatching { magCollector?.drainFrame() }.getOrNull() ?: continue
                // IMU rides in the frame manifest so it arrives at the data cadence
                // too. ONE drain per cycle — this is the probe's only consumer.
                val imu = runCatching { imuProbe?.sampleAndDrain() }.getOrNull()
                val loc = locationProvider?.state?.value
                val ok = runCatching {
                    magUploader?.post(frame, loc?.latitude, loc?.longitude, loc?.altitude, imu)
                }.getOrNull() ?: false
                if (ok != lastMagOk) {      // transitions only — 12/min would flood
                    lastMagOk = ok
                    Log.i(TAG, if (ok) "mag uplink UP (${frame.samples} samples, "
                                       + "${frame.body.size}B, ${frame.observedHz.toInt()}Hz)"
                               else "mag uplink DOWN — frame dropped")
                }
            }
        }
    }

    private fun onGanonPush(g: JSONObject) {
        pendingGanon = g
        val d = detector as? GanonChaquopyDetector
        if (d != null && detectorActive) applyGanonConfig(d, g)
        else Log.i(TAG, "ganon push v${g.optInt("config_version")} stashed (detector idle) — applies on edge/both")
    }

    /** Reload the running GANON detector with a pushed config/template. A pushed
     *  template bank is downloaded to a content-addressed cache in filesDir (the
     *  bundled ganon_pkg in the APK assets is read-only) and sha256-verified before
     *  use. Any failure logs and leaves the running config intact — the bridge swaps
     *  only on a successful build, so a bad push can't brick the detector. */
    private fun applyGanonConfig(d: GanonChaquopyDetector, g: JSONObject) {
        scope.launch {
            runCatching {
                val version = g.optInt("config_version", 0)
                val detConfig = g.optString("detection_config").ifBlank { EdgeConfig.GANON_DETECTION_CONFIG }
                var templateBank = g.optString("template_bank").ifBlank { EdgeConfig.GANON_TEMPLATE_BANK }
                g.optJSONObject("templates_blob")?.let { blob ->
                    val url = blob.optString("url"); val sha = blob.optString("sha256")
                    if (url.isNotBlank() && sha.isNotBlank()) templateBank = fetchTemplate(url, sha)
                }
                val status = d.reload(detConfig, templateBank, version)
                Log.i(TAG, "ganon reload v$version -> $status (config=$detConfig bank=$templateBank)")
            }.onFailure { Log.e(TAG, "ganon reload failed (keeping current config): ${it.message}") }
        }
    }

    /** Download a pushed template bank to filesDir/ganon_pushed/<sha>.npz (content-
     *  addressed — a cache hit skips the download) and sha256-verify it. Returns the
     *  absolute path; throws on download/verify failure so the caller keeps the
     *  current config. */
    private fun fetchTemplate(url: String, sha256: String): String {
        val want = sha256.lowercase()
        val dir = java.io.File(filesDir, "ganon_pushed").apply { mkdirs() }
        val dest = java.io.File(dir, "$want.npz")
        if (dest.exists() && sha256Hex(dest) == want) return dest.absolutePath   // cache hit
        val req = okhttp3.Request.Builder().url(url).build()
        TlsClients.forHost(url).newCall(req).execute().use { r ->
            if (!r.isSuccessful) error("template download HTTP ${r.code}")
            val body = r.body ?: error("empty template body")
            dest.outputStream().use { out -> body.byteStream().copyTo(out) }
        }
        val got = sha256Hex(dest)
        if (got != want) { dest.delete(); error("template sha256 mismatch (want $want got $got)") }
        return dest.absolutePath
    }

    private fun sha256Hex(f: java.io.File): String {
        val md = java.security.MessageDigest.getInstance("SHA-256")
        f.inputStream().use { ins ->
            val buf = ByteArray(8192)
            while (true) { val n = ins.read(buf); if (n < 0) break; md.update(buf, 0, n) }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    /**
     * Remote command from the SIGNED config path (/v1/device-config) — the C2D
     * replacement. Same actions as the IoT command dispatch, keyed by string.
     */
    private fun executeRemoteAction(action: String) {
        when (action) {
            "wipe" -> {
                Log.w(TAG, "signed-config wipe command")
                runCatching { WipeHandler(this).execute(reason = "signed-config-command") }
                    .onFailure { Log.e(TAG, "WipeHandler failed", it) }
            }
            "reboot" -> reboot()
            "locate", "gps", "gps_fix", "fix" -> forceLocate()
            "active" -> uploader?.start()
            "inactive", "stop" -> uploader?.stop()
            else -> Log.d(TAG, "unknown remote action: $action")
        }
    }

    /** `locate` command: force a fresh high-accuracy GPS fix, then push it to the
     *  dashboard immediately (don't wait for the next SoH cycle). */
    private fun forceLocate() {
        Log.i(TAG, "remote locate — forcing high-accuracy GPS fix")
        locationProvider?.forceHighAccuracyFix(timeoutMs = 60_000) { fix ->
            Log.i(TAG, "locate: ${fix?.let { "${it.latitude},${it.longitude} ±${it.accuracyM}m" } ?: "no GPS fix (timeout)"}")
            healthReporter?.reportNow()
        } ?: Log.w(TAG, "locate: no LocationProvider")
    }

    /** IoT Hub command dispatch (wipe / set-state / reboot). */
    private fun handleCommand(cmd: DeviceCommand) {
        when (cmd) {
            is DeviceCommand.Wipe -> {
                Log.w(TAG, "remote wipe command")
                runCatching { WipeHandler(this).execute(reason = "iot-hub-command") }
                    .onFailure { Log.e(TAG, "WipeHandler failed", it) }
                iotHub?.reportTwin(mapOf("state" to "wipe_sent"))
            }
            is DeviceCommand.SetState -> {
                Log.i(TAG, "set-state -> ${cmd.state}")
                // active = publish audio; anything else = management-only.
                if (cmd.state == "active") uploader?.start() else uploader?.stop()
                iotHub?.reportTwin(mapOf("state" to cmd.state))
            }
            is DeviceCommand.Reboot -> reboot()
            is DeviceCommand.Locate -> forceLocate()
            is DeviceCommand.Unknown -> Log.d(TAG, "unknown command: ${cmd.name}")
        }
    }

    /**
     * Twin desired-properties: route OTA descriptor + apply config overrides.
     *
     * This is the **remote self-recovery path**. The device fetches desired
     * config on every IoT Hub connect (cold boot included), so a sensor that has
     * been dark for months — solar panel snowed over, then cleared by wind —
     * pulls its *current* ingest URL/token the moment it reconnects, with no
     * human on site. That only works if the field names match what the cloud
     * pushes: the canonical wire convention is **snake_case** (`ingest_token` /
     * `ingest_url`, per [ProvisioningPayload] and scripts/sensor_cred.py rotate).
     * We read snake_case first and keep the old camelCase as a fallback so either
     * convention recovers a device. A rotated token pushed cloud-side that the
     * device silently ignored would defeat recovery entirely — hence the dual read.
     */
    private fun handleDesired(desired: JSONObject, otaUpdater: OtaUpdater) {
        otaUpdater.onDesired(desired)
        desired.optJSONObject("config")?.let { c ->
            val config = AppConfig.get(this)
            fun pick(vararg keys: String): String? =
                keys.asSequence().map { c.optString(it) }.firstOrNull { it.isNotBlank() }

            var changed = false
            pick("ingest_url", "ingestUrl")?.let {
                if (it != config.ingestUrl) { config.ingestUrl = it; changed = true }
            }
            pick("ingest_token", "ingestToken")?.let {
                if (it != config.ingestToken) { config.ingestToken = it; changed = true }
            }
            // Codeword device id, set server-side. The IoT identity (management
            // anchor) keeps its own name; this is the DATA-plane id (x-device-id
            // + kiosk display). Applied live (DeviceIdentity isn't memoized).
            pick("device_id", "deviceId")?.let {
                val ident = DeviceIdentity.get(this)
                if (it != ident.deviceId) {
                    ident.overrideDeviceId(it)
                    changed = true
                    Log.i(TAG, "applied twin device-id override")
                }
            }
            if (changed) {
                Log.i(TAG, "applied twin config overrides (recovered ingest creds from twin)")
                // Report consumption so the cloud twin-refresher can confirm the
                // device actually picked up a rotated token (vs. silently dropping
                // it). configRev = a short fingerprint of the live token, not the
                // token itself — never report the secret to reported twin.
                iotHub?.reportTwin(
                    mapOf(
                        "configAppliedMs" to System.currentTimeMillis(),
                        "ingestTokenRev" to config.ingestToken.takeLast(6),
                    )
                )
            } else {
                Log.d(TAG, "twin config overrides unchanged")
            }
        }
    }

    private fun reboot() {
        val dpm = ContextCompat.getSystemService(this, DevicePolicyManager::class.java)
        if (dpm?.isDeviceOwnerApp(packageName) == true) {
            runCatching { dpm.reboot(DeviceOwnerReceiver.componentName(this)) }
                .onFailure { Log.e(TAG, "DPM reboot failed", it) }
        } else {
            Log.w(TAG, "reboot requested but not Device Owner; restarting service")
            stop(this); start(applicationContext)
        }
    }

    /** The watchdog's in-process restarts failed to revive capture — an S8 mic/HAL
     *  wedge only clears on a process/OS restart. Reboot as Device Owner (matches
     *  the manual recovery that fixed the Patrick fleet); otherwise kill our process
     *  so the START_STICKY service relaunches with a clean mic. Guarded by uptime so
     *  a capture failure right after boot can't turn into a reboot loop. */
    private fun escalateCaptureRecovery() {
        if (android.os.SystemClock.elapsedRealtime() < 10 * 60_000L) {
            Log.w(TAG, "capture escalation suppressed (uptime < 10m) — avoiding a reboot loop")
            return
        }
        val dpm = ContextCompat.getSystemService(this, DevicePolicyManager::class.java)
        if (dpm?.isDeviceOwnerApp(packageName) == true) {
            Log.e(TAG, "capture unrecoverable — Device Owner reboot to clear the mic/HAL wedge")
            runCatching { dpm.reboot(DeviceOwnerReceiver.componentName(this)) }
                .onFailure {
                    Log.e(TAG, "capture-recovery reboot failed; killing process instead", it)
                    android.os.Process.killProcess(android.os.Process.myPid())
                }
        } else {
            Log.e(TAG, "capture unrecoverable — killing process; START_STICKY relaunches capture clean")
            android.os.Process.killProcess(android.os.Process.myPid())
        }
    }

    override fun onDestroy() {
        observerJob?.cancel()
        phaseObserverJob?.cancel()
        enrollmentProvisioner?.stopRetryLoop()
        enrollmentProvisioner = null
        restrictionsReceiver?.let { runCatching { unregisterReceiver(it) } }
        simKnoxReceiver?.let { runCatching { unregisterReceiver(it) } }
        restrictionsReceiver = null
        simKnoxReceiver = null
        connectivityWatchdog?.stop()
        connectivityMonitor?.stop()
        healthReporter?.stop()
        magJob?.cancel(); magJob = null
        runCatching { magCollector?.stop() }; magCollector = null
        runCatching { imuProbe?.stop() }; imuProbe = null
        magUploader = null
        watchdog?.stop()
        // Tear down the edge chain + release the embedded-Python detector.
        stopEdgeDetector()
        detector?.runCatching { close() }
        detector = null; harness = null; distiller = null; pump = null; eventQueue = null; ring = null
        uploader?.stop()
        iotHub?.stop()
        producer?.stop()
        timeSync?.stop()
        locationProvider?.stop()
        connectivityWatchdog = null
        connectivityMonitor = null
        healthReporter = null
        watchdog = null
        producer = null
        timeSync = null
        uploader = null
        iotHub = null
        ota = null
        locationProvider = null
        releaseWakeLock()
        ServiceStatus.setRunning(false)
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun startInForeground() {
        val notification = buildNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val type = if (hasLocationPermission()) {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or
                        ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
            } else {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
            }
            ServiceCompat.startForeground(this, NOTIF_ID, notification, type)
        } else {
            startForeground(NOTIF_ID, notification)
        }
    }

    private fun hasLocationPermission(): Boolean =
        ContextCompat.checkSelfPermission(this, android.Manifest.permission.ACCESS_FINE_LOCATION) ==
                android.content.pm.PackageManager.PERMISSION_GRANTED ||
                ContextCompat.checkSelfPermission(this, android.Manifest.permission.ACCESS_COARSE_LOCATION) ==
                android.content.pm.PackageManager.PERMISSION_GRANTED

    private fun buildNotification(): Notification {
        val openIntent = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle(getString(R.string.notification_title))
            .setContentText(getString(R.string.notification_text))
            .setOngoing(true)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setContentIntent(openIntent)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .build()
    }

    private fun ensureNotificationChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val nm = ContextCompat.getSystemService(this, NotificationManager::class.java) ?: return
        if (nm.getNotificationChannel(CHANNEL_ID) != null) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.notification_channel_name),
            NotificationManager.IMPORTANCE_LOW
        ).apply {
            description = getString(R.string.notification_channel_description)
            setShowBadge(false)
            enableLights(false)
            enableVibration(false)
        }
        nm.createNotificationChannel(channel)
    }

    private fun acquireWakeLock() {
        val pm = ContextCompat.getSystemService(this, PowerManager::class.java) ?: return
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKELOCK_TAG).also {
            it.setReferenceCounted(false)
            it.acquire()
        }
    }

    private fun releaseWakeLock() {
        wakeLock?.runCatching { if (isHeld) release() }
        wakeLock = null
    }

    companion object {
        private const val TAG = "AudioCaptureService"
        private const val NOTIF_ID = 1001
        private const val CHANNEL_ID = "drone_sensor_monitoring"
        private const val WAKELOCK_TAG = "drone-sensor:capture"

        fun start(context: Context) {
            ContextCompat.startForegroundService(context, Intent(context, AudioCaptureService::class.java))
        }

        fun stop(context: Context) {
            context.stopService(Intent(context, AudioCaptureService::class.java))
        }
    }
}

object ServiceStatus {
    private val _running = MutableStateFlow(false)
    val running: StateFlow<Boolean> = _running.asStateFlow()

    private val _state = MutableStateFlow(StreamState.IDLE)
    val state: StateFlow<StreamState> = _state.asStateFlow()

    private val _metrics = MutableStateFlow(StreamMetrics())
    val metrics: StateFlow<StreamMetrics> = _metrics.asStateFlow()

    private val _connectionPhase = MutableStateFlow(ConnectionPhase.NO_NETWORK)
    val connectionPhase: StateFlow<ConnectionPhase> = _connectionPhase.asStateFlow()

    // Field WiFi-recovery: set by the connectivity watchdog when the device has
    // had no usable network long enough that the known AP is presumed gone. The
    // UI surfaces the WiFi picker (inside kiosk) so an on-site operator can join
    // a new network without leaving lock-task.
    private val _recoveryActive = MutableStateFlow(false)
    val recoveryActive: StateFlow<Boolean> = _recoveryActive.asStateFlow()

    // Cloud-toggled kiosk (lock-task) enable. Default true; ConfigPoller updates
    // it from the signed config so the UI can enter/exit lock-task live.
    private val _kioskEnabled = MutableStateFlow(true)
    val kioskEnabled: StateFlow<Boolean> = _kioskEnabled.asStateFlow()

    internal fun setRecovery(v: Boolean) {
        _recoveryActive.value = v
    }

    internal fun setKioskEnabled(v: Boolean) {
        _kioskEnabled.value = v
    }

    internal fun setRunning(v: Boolean) {
        _running.value = v
        if (!v) _state.value = StreamState.IDLE
    }

    internal fun update(state: StreamState, metrics: StreamMetrics) {
        _state.value = state
        _metrics.value = metrics
    }

    internal fun updatePhase(phase: ConnectionPhase) {
        _connectionPhase.value = phase
    }
}
