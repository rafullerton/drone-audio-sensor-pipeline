package com.connectivity.monitor

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.Manifest
import android.app.Service
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.location.Location
import android.location.LocationManager
import android.os.Build
import android.os.CancellationSignal
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.content.ContextCompat
import com.connectivity.monitor.admin.DeviceOwnerReceiver
import com.connectivity.monitor.admin.WipeHandler
import com.connectivity.monitor.config.AppConfig
import com.connectivity.monitor.health.CrashReporter
import com.connectivity.monitor.health.GaugerHealth
import com.connectivity.monitor.health.ImuProbe
import com.connectivity.monitor.mag.MagCollector
import com.connectivity.monitor.mag.MagUploader
import com.connectivity.monitor.health.SohUploader
import com.connectivity.monitor.identity.ConfigPoller
import com.connectivity.monitor.identity.EnrollmentProvisioner
import com.connectivity.monitor.identity.KeyRotator
import com.connectivity.monitor.time.TimeSync
import com.connectivity.monitor.update.OtaUpdater
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import com.google.android.gms.location.FusedLocationProviderClient
import com.google.android.gms.location.LocationServices
import com.google.android.gms.location.Priority
import com.google.android.gms.tasks.CancellationTokenSource
import com.google.android.gms.tasks.Tasks
import java.util.ArrayDeque
import java.util.concurrent.TimeUnit

/**
 * The always-on, LIGHT health reporter. No mic, no detection — just the shared
 * management plane (enrollment, key rotation, signed config polling, SoH) plus a
 * rich [GaugerHealth] heartbeat and store-and-forward. Location is last-known-only
 * (plus one rare, timeboxed fix) purely so a fixed monitor can show its position
 * and auto-pair; the location FGS type is added only when the permission is held.
 *
 * Runs light on purpose (it must never be the cause of overheating): the CPU
 * sleeps between reports (a coroutine `delay`, not a busy loop), a short wakelock
 * is held only for the ~1 s it takes to sample + upload each cycle, and the
 * thermal listener is event-driven. The only reason it fights to stay alive
 * (foreground service + Doze exemption) is so it can witness the phone shutting
 * subsystems down as it overheats.
 */
class MonitorService : Service() {

    // IO dispatcher — the loop's work is blocking network + file I/O, not CPU.
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var serviceStartMs = 0L
    private lateinit var timeSync: TimeSync
    private lateinit var sohUploader: SohUploader
    private lateinit var spool: SohSpool
    private lateinit var enroll: EnrollmentProvisioner
    private lateinit var keyRotator: KeyRotator
    private lateinit var configPoller: ConfigPoller
    private var powerManager: PowerManager? = null
    private var thermalListener: PowerManager.OnThermalStatusChangedListener? = null
    // GG 1.21: IMU status. Sampled one-shot at each heartbeat; also keeps the
    // hardware significant-motion trigger armed so a bump BETWEEN heartbeats is
    // still counted. Owned here (not inside GaugerHealth) because the latch has to
    // outlive a single report.
    private var imu: ImuProbe? = null
    // GG 1.22: continuous 50 Hz magnetometer, hardware-batched, held in RAM and
    // delivered as ONE compressed binary frame per heartbeat on /v1/mag.
    private var mag: MagCollector? = null
    private var magUploader: MagUploader? = null
    @Volatile private var magEnabled = true
    @Volatile private var lastMagOk: Boolean? = null
    private var locationManager: LocationManager? = null
    // GG 1.19: the FUSED provider (Play Services). On a GMS device this is where the
    // OS keeps the current fix — the legacy LocationManager GPS/NETWORK last-known
    // caches are empty for an app that never drives the raw providers, which is why
    // a demonstrably-located phone was reporting err-no-fix. Null on a non-GMS unit
    // (or if Play Services is missing) — then every read falls back to LocationManager.
    private var fused: FusedLocationProviderClient? = null
    @Volatile private var lastLocation: Location? = null
    // Adaptive cadence (overridable via signed device-config).
    @Volatile private var sohIdleMs = MonitorConfig.SOH_INTERVAL_IDLE_MS
    @Volatile private var sohHotMs = MonitorConfig.SOH_INTERVAL_HOT_MS
    @Volatile private var lastUplinkOk: Boolean? = null   // for transition-only connect logging
    @Volatile private var lastNotifText = "Connectivity Monitor — starting"

    private var sohJob: Job? = null
    private var locJob: Job? = null
    private var earlyLocateJob: Job? = null
    // A forced (on-demand or early-boot) high-accuracy fix is in flight — don't
    // stack another provider request on top of it.
    @Volatile private var forceFixInFlight = false
    // reportOnce() is normally serialized on sohJob; the locate path also calls it,
    // so guard the sample+upload+spool body so the two callers can't interleave.
    private val reportLock = Any()
    private val throttleLog = ArrayDeque<String>()   // bounded; accessed on tick + listener

    override fun onCreate() {
        super.onCreate()
        serviceStartMs = System.currentTimeMillis()
        ensureChannel()
        grantSelfPolicies()          // silent: no dialogs on unmonitored phones
        postForeground(lastNotifText)

        timeSync = TimeSync(this)
        sohUploader = SohUploader(this)
        spool = SohSpool(this)
        spoolCount = spool.count()   // one read: pick up any backlog left by a prior run
        enroll = EnrollmentProvisioner(this)
        keyRotator = KeyRotator(this, onDeprovisioned = { enroll.resetAndReenroll() })
        configPoller = ConfigPoller(
            this,
            onConfig = { /* Gauger has no capture to toggle — health only */ },
            onOta = { desired -> OtaUpdater(this) { /* SoH carries appVersion */ }.onDesired(desired) },
            onCommand = { action -> onRemoteCommand(action) },
            onTuning = { cfg ->   // fleet-steer the adaptive cadence, no rebuild
                cfg.optInt("soh_idle_s", 0).takeIf { it > 0 }?.let { sohIdleMs = it * 1000L }
                cfg.optInt("soh_hot_s", 0).takeIf { it > 0 }?.let { sohHotMs = it * 1000L }
                // Magnetometer is cloud-steerable: kill it fleet-wide or retune the
                // rate without a rebuild/OTA. `mag_enabled` absent = leave as-is.
                if (cfg.has("mag_enabled")) {
                    val want = cfg.optBoolean("mag_enabled", true)
                    if (want != magEnabled) {
                        magEnabled = want
                        if (want) mag?.start() else mag?.stop()
                        Log.i(TAG, "mag capture -> $want (cloud config)")
                    }
                }
                cfg.optInt("mag_rate_hz", 0).takeIf { it > 0 }?.let {
                    if (magEnabled) mag?.setRate(it)
                }
            },
        )
        powerManager = getSystemService(POWER_SERVICE) as? PowerManager
        locationManager = getSystemService(LOCATION_SERVICE) as? LocationManager
        fused = runCatching { LocationServices.getFusedLocationProviderClient(this) }.getOrNull()
        lastLocation = lastKnownFree()          // cheap seed; fused primed async below
        primeFusedLastLocation()                // pull the fused cache (Knox's fix) in
        registerThermalListener()
        imu = ImuProbe(this).also { it.start() }
        magUploader = MagUploader(this)
        mag = MagCollector(
            this,
            deliverySeconds = MonitorConfig.MAG_DELIVERY_SECONDS,
            bufferSeconds = MonitorConfig.MAG_BUFFER_SECONDS,
        ).also { if (magEnabled) it.start() }

        timeSync.start()
        enroll.startRetryLoop()
        keyRotator.start()
        configPoller.start()
        startSohLoop()
        startLocationLoop()
        startEarlyLocate()
        val host = runCatching { java.net.URI(AppConfig.get(this).ingestUrl).host }.getOrNull() ?: "?"
        Log.i(TAG, "Gauger ${BuildConfig.VERSION_NAME} up → ingest host=$host "
              + "(enrollment attempts log as [EnrollmentProvisioner]; uplink transitions log below)")
    }

    /** Record each thermal-status transition ("phone turning things off") so the
     *  overheating cascade is visible in SoH even between heartbeats. */
    private fun registerThermalListener() {
        if (Build.VERSION.SDK_INT < 29) return
        val pm = powerManager ?: return
        val l = PowerManager.OnThermalStatusChangedListener { status ->
            val entry = "${timeSync.nowMs()} ${thermalName(status)}"
            synchronized(throttleLog) {
                throttleLog.addLast(entry)
                while (throttleLog.size > MonitorConfig.THROTTLE_LOG_MAX) throttleLog.removeFirst()
            }
            Log.i(TAG, "thermal -> ${thermalName(status)}")
        }
        runCatching { pm.addThermalStatusListener(mainExecutor, l); thermalListener = l }
    }

    /** Signed SoH heartbeat on a slow cadence. A brief wakelock brackets each
     *  sample+upload so a dozing phone still reports, then is released so the CPU
     *  can sleep for the rest of the interval. Store-and-forward: on a failed
     *  upload the report is spooled; on a success the spool is drained oldest-first. */
    private fun startSohLoop() {
        sohJob = scope.launch {
            while (isActive) {
                val wl = runCatching {
                    powerManager?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKE_TAG)
                        ?.also { it.acquire(30_000L) }
                }.getOrNull()
                try {
                    runCatching { reportOnce() }.onFailure { Log.w(TAG, "report failed: ${it.message}") }
                } finally {
                    runCatching { if (wl?.isHeld == true) wl.release() }
                }
                // Adaptive: fast while the phone is hot, slow when it's cool.
                val hot = latestSoh?.let { isHot(it) } == true
                delay(if (hot) sohHotMs else sohIdleMs)
            }
        }
    }

    /** Hot = the phone is throttling or on its way there — burst to the fast rate. */
    private fun isHot(soh: Map<String, Any?>): Boolean {
        (soh["thermalState"] as? String)?.lowercase()?.let {
            if (it !in setOf("nominal", "none", "unspecified")) return true
        }
        (soh["batteryTemperatureDeciC"] as? Number)?.let { if (it.toInt() >= MonitorConfig.HOT_BATTERY_TEMP_DECIC) return true }
        (soh["thermalHeadroom"] as? Number)?.let { if (it.toDouble() >= MonitorConfig.HOT_THERMAL_HEADROOM) return true }
        return false
    }

    private fun reportOnce() = synchronized(reportLock) {
        val uptime = System.currentTimeMillis() - serviceStartMs
        val log = synchronized(throttleLog) { throttleLog.toList() }
        // Freshest across: fused cache FIRST (the GMS provider where a Knox-managed
        // device's fix actually lives), then the last active fix, then the legacy
        // LocationManager last-known. lastKnownFused() blocks briefly — fine here (IO).
        val loc = freshest(freshest(lastLocation, lastKnownFused()), lastKnownFree())
        // One-shot IMU burst + drain of the significant-motion latch. Blocks this IO
        // thread for at most ~0.6 s, same posture as the last-known location reads.
        val imuFields = runCatching { imu?.sampleAndDrain() }.getOrNull()
        val soh = (GaugerHealth.rich(this, uptime, log, CrashReporter.take(this), loc, imuFields)
            + (runCatching { mag?.sohFields() }.getOrNull() ?: emptyMap()))
            .toMutableMap()
        val capturedMs = timeSync.nowMs()

        // Ship the buffered magnetometer frame on the DATA plane, before the SoH, so
        // the heartbeat can report whether it landed. Independent of the SoH POST: a
        // failed frame must not cost us the health report, and vice versa. Samples
        // stay in the ring only until drained — a failed upload loses that frame
        // (in-memory by design), which `magDeliveryOk=false` makes visible.
        if (magEnabled) {
            val frame = runCatching { mag?.drainFrame() }.getOrNull()
            if (frame != null) {
                val ok = runCatching {
                    magUploader?.post(frame, loc?.latitude, loc?.longitude,
                                      loc?.takeIf { it.hasAltitude() }?.altitude)
                }.getOrNull() ?: false
                soh["magDeliveryOk"] = ok
                soh["magFrameBytes"] = frame.body.size
                soh["magFrameSamples"] = frame.samples
                soh["magObservedHz"] = Math.round(frame.observedHz * 10.0) / 10.0
                soh["magDroppedSamples"] = frame.droppedSamples
                if (ok != lastMagOk) {      // log transitions only — 1/min would flood
                    lastMagOk = ok
                    Log.i(TAG, if (ok) "mag uplink UP (${frame.samples} samples, "
                                       + "${frame.body.size}B, ${frame.observedHz.toInt()}Hz)"
                               else "mag uplink DOWN — frame dropped")
                }
            }
        }

        val ok = sohUploader.post(soh, capturedMs, null)
        if (ok != lastUplinkOk) {            // log ONLY on a state change (incl. the first) — can't flood
            lastUplinkOk = ok
            Log.i(TAG, if (ok) "uplink UP — cloud accepted SoH" else "uplink DOWN — cloud unreachable, spooling")
        }
        if (ok) {
            lastUploadMs = System.currentTimeMillis()
            if (spoolCount > 0) {                 // only touch the spool when there IS a backlog
                spool.drain { t, s -> sohUploader.post(s, t, null) }   // flush oldest-first
                spoolCount = spool.count()
            }
        } else {
            spool.add(capturedMs, soh)
            spoolCount = spool.count()
        }
        latestSoh = soh
        updateNotification(soh)
        // If the location permission was granted after startup (Knox policy or the
        // in-app prompt), begin refreshing fixes now — the loop no-ops until then.
        if (locJob == null && hasLocationPerm()) startLocationLoop()
    }

    /** Refresh the location cache RARELY (fixed sensors don't move). The heartbeat
     *  already attaches the free last-known + its age every cycle; this is the only
     *  part that powers up a provider, and only every [MonitorConfig.LOCATION_REFRESH_MS]. */
    private fun startLocationLoop() {
        if (!hasLocationPerm()) { Log.i(TAG, "location permission not granted — skipping fixes"); return }
        locJob = scope.launch {
            while (isActive) {
                runCatching { requestFreshFix() }.onFailure { Log.w(TAG, "location fix failed: ${it.message}") }
                delay(MonitorConfig.LOCATION_REFRESH_MS)
            }
        }
    }

    private fun requestFreshFix() {
        // Fused first (balanced power) — resolves off the GMS provider that has the
        // fix; only touch the legacy LocationManager if there is no fused client.
        if (fusedCurrent(Priority.PRIORITY_BALANCED_POWER_ACCURACY) { loc ->
                if (loc != null) lastLocation = freshest(lastLocation, loc)
            }) return
        val lm = locationManager ?: return
        val provider = when {                       // NETWORK first — far lower power than GPS
            lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER) -> LocationManager.NETWORK_PROVIDER
            lm.isProviderEnabled(LocationManager.GPS_PROVIDER) -> LocationManager.GPS_PROVIDER
            else -> return
        }
        if (Build.VERSION.SDK_INT >= 30) {
            val cancel = CancellationSignal()
            // Hard cap the provider's on-time so it can never stay powered.
            scope.launch { delay(MonitorConfig.LOCATION_FIX_TIMEOUT_MS); runCatching { cancel.cancel() } }
            runCatching {
                lm.getCurrentLocation(provider, cancel, mainExecutor) { loc ->
                    if (loc != null) lastLocation = freshest(lastLocation, loc)
                }
            }
        } else {
            lastLocation = freshest(lastLocation, lastKnownFree())   // API 28–29: cache only
        }
    }

    /** Force a fresh, HIGH-ACCURACY fix on demand — the remote `locate` command and
     *  the early post-boot attempt both route here. Prefers the FUSED provider
     *  (PRIORITY_HIGH_ACCURACY), which returns the GMS fix the device already holds
     *  almost immediately on a located phone; only a non-GMS unit falls back to raw
     *  GPS via LocationManager. Either way it pushes an immediate SoH so the fix (or,
     *  on timeout, the freshest location we still have) reaches the cloud without
     *  waiting for the next heartbeat. Timeboxed so no provider stays powered;
     *  single-flight so requests don't stack. */
    private fun forceHighAccuracyFix(reason: String) {
        if (!hasLocationPerm()) { Log.i(TAG, "locate[$reason]: no location permission"); return }
        if (forceFixInFlight) { Log.i(TAG, "locate[$reason]: fix already in flight — skipping"); return }
        // Push a fresh SoH once the attempt resolves (with the fix, or the freshest
        // location we still have if it times out) so the admin sees an update either way.
        fun reportAfter() = scope.launch {
            runCatching { reportOnce() }.onFailure { Log.w(TAG, "locate[$reason] report failed: ${it.message}") }
        }
        forceFixInFlight = true

        // FUSED first — the GMS provider that has the fix on a Knox-managed device.
        val dispatched = fusedCurrent(Priority.PRIORITY_HIGH_ACCURACY) { loc ->
            forceFixInFlight = false
            if (loc != null) {
                lastLocation = freshest(lastLocation, loc)
                Log.i(TAG, "locate[$reason]: fused fix ${loc.latitude},${loc.longitude} " +
                      "±${if (loc.hasAccuracy()) loc.accuracy else -1f}m — reporting now")
            } else {
                Log.w(TAG, "locate[$reason]: fused returned no fix — reporting last-known")
            }
            reportAfter()
        }
        if (dispatched) { Log.i(TAG, "locate[$reason]: requested fused HIGH_ACCURACY fix"); return }

        // No fused client (non-GMS unit) — fall back to raw GPS via LocationManager.
        val lm = locationManager
        val provider = when {                         // GPS for accuracy; NETWORK only if GPS is off
            lm?.isProviderEnabled(LocationManager.GPS_PROVIDER) == true -> LocationManager.GPS_PROVIDER
            lm?.isProviderEnabled(LocationManager.NETWORK_PROVIDER) == true -> LocationManager.NETWORK_PROVIDER
            else -> { forceFixInFlight = false; Log.w(TAG, "locate[$reason]: no location provider enabled"); return }
        }
        Log.i(TAG, "locate[$reason]: requesting $provider fix (LocationManager fallback)")
        if (Build.VERSION.SDK_INT >= 30) {
            val cancel = CancellationSignal()
            scope.launch { delay(MonitorConfig.LOCATION_FIX_TIMEOUT_MS); runCatching { cancel.cancel() } }
            runCatching {
                lm!!.getCurrentLocation(provider, cancel, mainExecutor) { loc ->
                    forceFixInFlight = false
                    if (loc != null) {
                        lastLocation = freshest(lastLocation, loc)
                        Log.i(TAG, "locate[$reason]: fix ${loc.latitude},${loc.longitude} — reporting now")
                    } else {
                        Log.w(TAG, "locate[$reason]: no fix within timeout — reporting last-known")
                    }
                    reportAfter()
                }
            }.onFailure { forceFixInFlight = false; Log.w(TAG, "locate[$reason] request failed: ${it.message}") }
        } else {
            // API 28–29: no getCurrentLocation — settle for the cached last-known and report.
            forceFixInFlight = false
            lastLocation = freshest(lastLocation, lastKnownFree())
            reportAfter()
        }
    }

    /** Kick a fused getCurrentLocation at [priority], timeboxed by
     *  LOCATION_FIX_TIMEOUT_MS. Returns true if the request was dispatched (a fused
     *  client exists), false when there is none so the caller can fall back to the
     *  legacy LocationManager. The callback always fires exactly once (success or
     *  failure), so single-flight state is cleared reliably. */
    private fun fusedCurrent(priority: Int, onResult: (Location?) -> Unit): Boolean {
        val f = fused ?: return false
        val cts = CancellationTokenSource()
        scope.launch { delay(MonitorConfig.LOCATION_FIX_TIMEOUT_MS); runCatching { cts.cancel() } }
        return runCatching {
            f.getCurrentLocation(priority, cts.token)
                .addOnSuccessListener { onResult(it) }
                .addOnFailureListener { onResult(null) }
            true
        }.getOrDefault(false)
    }

    /** Non-blocking pull of the fused provider's last fix into the cache. Cheap —
     *  reads a cache, powers no radio. Safe from the main thread. */
    private fun primeFusedLastLocation() {
        if (!hasLocationPerm()) return
        val f = fused ?: return
        runCatching {
            f.lastLocation.addOnSuccessListener { loc ->
                if (loc != null) { lastLocation = freshest(lastLocation, loc); Log.i(TAG, "fused last-location primed t=${loc.time}") }
            }
        }
    }

    /** The fused provider's last fix, read synchronously (bounded). MUST be called
     *  off the main thread (the SoH loop is on Dispatchers.IO). Returns null if Play
     *  Services is absent, the app lacks background-location entitlement, or nothing
     *  is cached yet — callers already fold in the LocationManager last-known. */
    private fun lastKnownFused(): Location? {
        if (!hasLocationPerm()) return null
        val f = fused ?: return null
        return runCatching { Tasks.await(f.lastLocation, 3, TimeUnit.SECONDS) }.getOrNull()
    }

    /** One-shot early locate. Fixed monitors that just rebooted (post-OTA) start
     *  with an empty last-known cache and won't refresh for 6 h, so the admin sees
     *  no position. Make a few GPS-first attempts within the first [MonitorConfig
     *  .EARLY_LOCATE_WINDOW_MS] so a fresh install delivers coordinates promptly,
     *  then let the 6 h cadence own the long tail. Stops as soon as we hold a fix. */
    private fun startEarlyLocate() {
        earlyLocateJob = scope.launch {
            delay(MonitorConfig.EARLY_LOCATE_FIRST_DELAY_MS)
            val deadline = System.currentTimeMillis() + MonitorConfig.EARLY_LOCATE_WINDOW_MS
            while (isActive && System.currentTimeMillis() < deadline) {
                if (lastLocation != null) { Log.i(TAG, "early-locate: already have a fix — done"); return@launch }
                if (hasLocationPerm()) forceHighAccuracyFix("early-boot")
                delay(MonitorConfig.EARLY_LOCATE_RETRY_MS)
            }
        }
    }

    /** Cheapest possible position: the cached fix from any provider, freshest wins.
     *  Never requests a fix, so it never powers a provider. */
    private fun lastKnownFree(): Location? {
        if (!hasLocationPerm()) return null
        val lm = locationManager ?: return null
        var best: Location? = null
        for (p in listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER, LocationManager.PASSIVE_PROVIDER)) {
            val l = runCatching { lm.getLastKnownLocation(p) }.getOrNull() ?: continue
            best = freshest(best, l)
        }
        return best
    }

    private fun freshest(a: Location?, b: Location?): Location? = when {
        a == null -> b
        b == null -> a
        b.time >= a.time -> b
        else -> a
    }

    private fun hasLocationPerm(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED ||
        ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED

    /** Grant our own runtime location permission SILENTLY — no user prompt, because
     *  these phones are unmonitored. Only possible when we hold device-owner rights
     *  (USB-provisioned units); under Knox we are not the DPC, so this no-ops and
     *  Knox policy supplies the grant (and the battery/Doze whitelist) instead. */
    private fun grantSelfPolicies() = runCatching {
        val dpm = getSystemService(DEVICE_POLICY_SERVICE) as? android.app.admin.DevicePolicyManager ?: return@runCatching
        if (!dpm.isDeviceOwnerApp(packageName)) return@runCatching
        val admin = DeviceOwnerReceiver.componentName(this)
        // Include BACKGROUND_LOCATION — the monitor runs headless, so the fused
        // provider needs it to return a fix off the foreground. (Knox units aren't
        // device-owner; their profile must grant it — see the manifest note.)
        for (perm in arrayOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION,
                             Manifest.permission.ACCESS_BACKGROUND_LOCATION)) {
            runCatching {
                dpm.setPermissionGrantState(admin, packageName, perm,
                    android.app.admin.DevicePolicyManager.PERMISSION_GRANT_STATE_GRANTED)
            }.onFailure { Log.w(TAG, "grant $perm failed: ${it.message}") }
        }
        Log.i(TAG, "self-granted location (device owner)")
    }

    private fun onRemoteCommand(action: String) {
        when (action.lowercase()) {
            "locate" -> forceHighAccuracyFix("remote-locate")
            "wipe" -> WipeHandler(this).execute("remote-wipe-command")
            "reboot" -> runCatching {
                val dpm = getSystemService(DEVICE_POLICY_SERVICE) as android.app.admin.DevicePolicyManager
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N)
                    dpm.reboot(ComponentName(this, DeviceOwnerReceiver::class.java))
            }.onFailure { Log.w(TAG, "reboot failed: ${it.message}") }
            else -> Log.w(TAG, "unknown remote command: $action")
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_STICKY
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        thermalListener?.let { l -> if (Build.VERSION.SDK_INT >= 29) runCatching { powerManager?.removeThermalStatusListener(l) } }
        runCatching { imu?.stop() }; imu = null
        runCatching { mag?.stop() }; mag = null
        sohJob?.cancel()
        enroll.stopRetryLoop(); keyRotator.stop(); configPoller.stop(); timeSync.stop()
        scope.cancel()
        super.onDestroy()
    }

    private fun updateNotification(soh: Map<String, Any?>) {
        val batt = soh["batteryPercent"]
        val temp = (soh["batteryTemperatureDeciC"] as? Number)?.let { it.toDouble() / 10.0 }
        val hr = (soh["thermalHeadroom"] as? Number)?.toDouble()
        val txt = buildString {
            append("batt ${batt ?: "—"}%")
            if (temp != null) append(" · ${"%.1f".format(temp)}°C")
            if (hr != null) append(" · headroom ${"%.2f".format(hr)}")
            if (spoolCount > 0) append(" · ${spoolCount} spooled")
            if (lastUplinkOk == false) append(" · OFFLINE")
        }
        // Re-assert foreground (updates the notification AND re-evaluates the FGS
        // type) so a location permission granted after startup upgrades us live.
        postForeground(txt)
    }

    /** The lightest VALID foreground type set: DATA_SYNC always, LOCATION only once
     *  the runtime permission is actually held. Declaring the location type without
     *  the permission makes Android 14 kill the service with a SecurityException
     *  (the crash-loop we saw), so it's added lazily. */
    private fun fgsType(): Int {
        var t = ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        if (hasLocationPerm()) t = t or ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
        return t
    }

    /** (Re)assert the foreground service with the correct type for the permissions
     *  currently held. Safe to call repeatedly — it just updates the notification.
     *  Once location is GRANTED, fgsType() adds the location type — but Android 14
     *  forbids starting a location-typed FGS from a background-ineligible state even
     *  WITH the permission ("must be in the eligible state/exemptions"). That threw
     *  a SecurityException on service create right after the Knox Location=Grant
     *  policy landed. So catch it and fall back to DATA_SYNC only: the service
     *  survives, and location upgrades on the next post from an eligible state. */
    private fun postForeground(text: String) {
        lastNotifText = text
        val n = buildNotification(text)
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) { startForeground(NOTIF_ID, n); return }
        try {
            startForeground(NOTIF_ID, n, fgsType())
        } catch (e: Exception) {
            Log.w(TAG, "FGS start with location type rejected (background-ineligible); data-sync only: ${e.message}")
            runCatching { startForeground(NOTIF_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC) }
                .onFailure { Log.e(TAG, "FGS start failed even data-sync: ${it.message}") }
        }
    }

    /** Create the notification channel ONCE at startup (not per heartbeat). */
    private fun ensureChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(CHANNEL, "Connectivity Monitor", NotificationManager.IMPORTANCE_LOW)
            (getSystemService(NOTIFICATION_SERVICE) as NotificationManager).createNotificationChannel(ch)
        }
    }

    private fun buildNotification(text: String): Notification =
        Notification.Builder(this, CHANNEL)
            .setContentTitle("Connectivity Monitor")
            .setContentText(text)
            .setSmallIcon(android.R.drawable.ic_menu_info_details)
            .setOngoing(true)
            .build()

    private fun thermalName(status: Int): String = when (status) {
        PowerManager.THERMAL_STATUS_NONE -> "NONE"
        PowerManager.THERMAL_STATUS_LIGHT -> "LIGHT"
        PowerManager.THERMAL_STATUS_MODERATE -> "MODERATE"
        PowerManager.THERMAL_STATUS_SEVERE -> "SEVERE"
        PowerManager.THERMAL_STATUS_CRITICAL -> "CRITICAL"
        PowerManager.THERMAL_STATUS_EMERGENCY -> "EMERGENCY"
        PowerManager.THERMAL_STATUS_SHUTDOWN -> "SHUTDOWN"
        else -> "UNKNOWN"
    }

    companion object {
        private const val TAG = "MonitorService"
        private const val CHANNEL = "gauger"
        private const val NOTIF_ID = 71
        private const val WAKE_TAG = "gauger:soh"

        /** Live snapshot for [MainActivity] (read-only). */
        @Volatile var latestSoh: Map<String, Any?>? = null
        @Volatile var lastUploadMs: Long = 0L
        @Volatile var spoolCount: Int = 0

        fun start(ctx: Context) {
            val i = Intent(ctx, MonitorService::class.java)
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) ctx.startForegroundService(i) else ctx.startService(i)
            } catch (e: Exception) {
                // Android 12+ throws ForegroundServiceStartNotAllowedException (an
                // IllegalStateException) when started from a background-ineligible
                // context — e.g. MY_PACKAGE_REPLACED after an OTA, or a background
                // process spawn — on a phone without a battery-optimization exemption.
                // Swallow it: START_STICKY, BOOT_COMPLETED, or the next foreground
                // launch brings the service up. Never crash app creation over this.
                Log.w(TAG, "deferred service start (background-ineligible): ${e.message}")
            }
        }
    }
}
