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
import android.os.Bundle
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
            _state.value = location.toGeoPoint(LocationStatus.CURRENT)
        }

        @Deprecated("not used on API 26+")
        override fun onStatusChanged(provider: String?, status: Int, extras: Bundle?) {}
        override fun onProviderEnabled(provider: String) {}
        override fun onProviderDisabled(provider: String) {}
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

    companion object {
        private const val TAG = "LocationProvider"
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
