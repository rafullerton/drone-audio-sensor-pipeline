// GENERATED COPY of phone/.../location/LocationProvider.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.location

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Log
import androidx.core.content.ContextCompat
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

enum class LocationStatus { CURRENT, LAST_KNOWN, UNAVAILABLE }

/** Plain location reading (replaces the GCP proto DeviceLocation). */
data class GeoPoint(
    val latitude: Double,
    val longitude: Double,
    val altitude: Double?,
    val accuracyM: Float?,
    val provider: String,
    val timestampMs: Long,
    val status: LocationStatus,
)

/**
 * Lightweight location source backed by android.location.LocationManager (no
 * Play Services dependency — matters for dedicated devices without Google
 * services). Exposes the freshest reading as a StateFlow<GeoPoint?>.
 */
class LocationProvider(private val context: Context) {

    private val lm: LocationManager? =
        ContextCompat.getSystemService(context, LocationManager::class.java)

    private val _state = MutableStateFlow<GeoPoint?>(null)
    val state: StateFlow<GeoPoint?> = _state.asStateFlow()

    private var registered = false

    private val listener = object : LocationListener {
        override fun onLocationChanged(location: Location) {
            considerFix(location.toGeoPoint(LocationStatus.CURRENT))
        }

        @Deprecated("not used on API 26+")
        override fun onStatusChanged(provider: String?, status: Int, extras: Bundle?) {}
        override fun onProviderEnabled(provider: String) {}
        override fun onProviderDisabled(provider: String) {}
    }

    /**
     * Accept a new fix only if it's genuinely better than the one we hold. Both
     * GPS and NETWORK are registered, and on a Wi-Fi link the NETWORK provider
     * fires coarse fixes (Wi-Fi/cell positioning geolocated to the ISP — km off)
     * far more often than GPS. Blindly overwriting meant a good ±10 m GPS fix got
     * clobbered by a ±3000 m network fix seconds later. So: freshness wins when the
     * current fix is stale, otherwise a candidate must be no LESS accurate to win.
     */
    private fun considerFix(fix: GeoPoint) {
        if (isBetterFix(fix, _state.value)) _state.value = fix
    }

    private fun isBetterFix(candidate: GeoPoint, current: GeoPoint?): Boolean {
        if (current == null) return true
        val age = candidate.timestampMs - current.timestampMs
        if (age > STALE_FIX_MS) return true      // current went stale -> take the fresh one
        if (age < -STALE_FIX_MS) return false     // candidate is much older -> ignore
        val ca = candidate.accuracyM ?: Float.MAX_VALUE
        val cu = current.accuracyM ?: Float.MAX_VALUE
        return ca <= cu                           // don't let a coarser fix replace a finer one
    }

    fun hasPermission(): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) ==
                PackageManager.PERMISSION_GRANTED ||
                ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_COARSE_LOCATION) ==
                PackageManager.PERMISSION_GRANTED

    @SuppressLint("MissingPermission")
    fun start(minIntervalMs: Long = 30_000, minDistanceM: Float = 25f) {
        val manager = lm ?: return
        if (!hasPermission()) return
        if (registered) return

        bootstrapLastKnown(manager)

        runCatching {
            if (manager.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
                manager.requestLocationUpdates(
                    LocationManager.GPS_PROVIDER, minIntervalMs, minDistanceM, listener,
                )
            }
        }.onFailure { Log.w(TAG, "GPS provider request failed: ${it.message}") }

        runCatching {
            if (manager.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                manager.requestLocationUpdates(
                    LocationManager.NETWORK_PROVIDER, minIntervalMs, minDistanceM, listener,
                )
            }
        }.onFailure { Log.w(TAG, "Network provider request failed: ${it.message}") }

        registered = true
    }

    @SuppressLint("MissingPermission")
    private fun bootstrapLastKnown(manager: LocationManager) {
        val best = sequenceOf(
            LocationManager.GPS_PROVIDER,
            LocationManager.NETWORK_PROVIDER,
            LocationManager.PASSIVE_PROVIDER,
        )
            .mapNotNull { runCatching { manager.getLastKnownLocation(it) }.getOrNull() }
            .maxByOrNull { it.time }

        _state.value = best?.toGeoPoint(LocationStatus.LAST_KNOWN)
    }

    fun stop() {
        if (!registered) return
        lm?.removeUpdates(listener)
        registered = false
    }

    /**
     * Force a single fresh HIGH-ACCURACY GPS fix on demand (the `locate` remote
     * command). Actively powers up the GPS chipset for one satellite fix rather
     * than waiting on the passive update stream — the fix that a Wi-Fi-linked but
     * OUTDOOR sensor otherwise never surfaces because coarse network fixes keep
     * arriving first. The result (or null on timeout / GPS off / no lock) is
     * pushed to [state] immediately and returned via [onDone]. Deep-indoor units
     * with no sky view will time out — that's physics, not a bug.
     */
    @SuppressLint("MissingPermission")
    fun forceHighAccuracyFix(timeoutMs: Long = 60_000, onDone: (GeoPoint?) -> Unit) {
        val manager = lm
        if (manager == null || !hasPermission() ||
            !manager.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
            Log.w(TAG, "forceHighAccuracyFix: GPS unavailable"); onDone(null); return
        }
        val done = java.util.concurrent.atomic.AtomicBoolean(false)
        val handler = Handler(Looper.getMainLooper())
        fun finish(loc: Location?) {
            if (!done.compareAndSet(false, true)) return
            val gp = loc?.toGeoPoint(LocationStatus.CURRENT)
            if (gp != null) _state.value = gp   // a forced fresh GPS fix always wins
            Log.i(TAG, "forceHighAccuracyFix -> ${gp?.let { "${it.latitude},${it.longitude} ±${it.accuracyM}m" } ?: "no fix"}")
            onDone(gp)
        }
        if (Build.VERSION.SDK_INT >= 30) {
            val cancel = android.os.CancellationSignal()
            manager.getCurrentLocation(
                LocationManager.GPS_PROVIDER, cancel,
                ContextCompat.getMainExecutor(context),
            ) { loc -> finish(loc) }
            handler.postDelayed({ if (!done.get()) { runCatching { cancel.cancel() }; finish(null) } }, timeoutMs)
        } else {
            val single = object : LocationListener {
                override fun onLocationChanged(location: Location) { finish(location) }
                @Deprecated("not used on API 26+")
                override fun onStatusChanged(provider: String?, status: Int, extras: Bundle?) {}
                override fun onProviderEnabled(provider: String) {}
                override fun onProviderDisabled(provider: String) {}
            }
            @Suppress("DEPRECATION")
            manager.requestSingleUpdate(LocationManager.GPS_PROVIDER, single, Looper.getMainLooper())
            handler.postDelayed({ if (!done.get()) { runCatching { manager.removeUpdates(single) }; finish(null) } }, timeoutMs)
        }
    }

    companion object {
        private const val TAG = "LocationProvider"
        private const val STALE_FIX_MS = 120_000L  // a fix older than this is "stale"
    }
}

private fun Location.toGeoPoint(status: LocationStatus): GeoPoint = GeoPoint(
    latitude = latitude,
    longitude = longitude,
    altitude = if (hasAltitude()) altitude else null,
    accuracyM = if (hasAccuracy()) accuracy else null,
    provider = provider ?: "unknown",
    timestampMs = time,
    status = status,
)
