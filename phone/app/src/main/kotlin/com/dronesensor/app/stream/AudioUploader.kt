package com.dronesensor.app.stream

import android.content.Context
import android.util.Log
import com.dronesensor.app.audio.AudioFrameProducer
import com.dronesensor.app.audio.CapturedFrame
import com.dronesensor.app.config.AppConfig
import com.dronesensor.app.identity.DeviceIdentity
import com.dronesensor.app.identity.DeviceJws
import com.dronesensor.app.location.GeoPoint
import com.dronesensor.app.location.LocationProvider
import com.dronesensor.app.net.TlsClients
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.Headers.Companion.toHeaders
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.util.UUID

/**
 * Data-plane uplink. Collects 5-second FLAC bursts from the producer and POSTs
 * each to the audio ingest endpoint, which writes it to the Redis stream. This
 * is the production analog of the simulator's direct `XADD` — real phones never
 * touch Redis; they post over HTTPS and the ingest service does the XADD.
 *
 * Metadata rides as request headers; the FLAC bytes are the body. The schema
 * mirrors the Redis stream entry produced by the simulator (device_id, seq,
 * captured_ms, sample_rate, codec, origin, lat/lon, site).
 */
class AudioUploader(
    private val context: Context,
    private val producer: AudioFrameProducer,
    private val locationProvider: LocationProvider? = null,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val config = AppConfig.get(context)
    private val reconnect = ReconnectPolicy()
    private var flacEncoder: FlacEncoder? = null
    private var job: Job? = null

    // New per process start (≈ per boot on a kiosk device that restarts the
    // service on boot). The Azure verifier tracks the replay/sequence window per
    // (device, boot_id), so a fresh boot_id cleanly resets the sequence space.
    private val bootId = UUID.randomUUID().toString()

    // Per-host TLS clients (pinning policy) live in TlsClients so audio + SoH +
    // config + enrollment share one policy; the ingest URL may be repointed to a
    // gateway, so the client is resolved by host per upload.

    private val _state = MutableStateFlow(StreamState.IDLE)
    val state: StateFlow<StreamState> = _state.asStateFlow()

    private val _metrics = MutableStateFlow(StreamMetrics())
    val metrics: StateFlow<StreamMetrics> = _metrics.asStateFlow()

    fun start() {
        if (job?.isActive == true) return
        _state.value = StreamState.CONNECTING
        job = scope.launch {
            producer.frames.collect { burst -> uploadWithRetry(burst) }
        }
    }

    fun stop() {
        job?.cancel()
        job = null
        _state.value = StreamState.IDLE
    }

    private suspend fun uploadWithRetry(burst: CapturedFrame) {
        val url = config.ingestUrl
        if (url.isBlank()) {
            _state.value = StreamState.ERROR
            return
        }
        // Never transmit audio + the bearer token in cleartext. Refuse a non-https
        // ingest URL outright (defence-in-depth alongside the manifest's
        // usesCleartextTraffic=false) so a mis-provisioned http:// URL can't leak
        // the first request before any server-side HTTPS redirect.
        if (!url.startsWith("https://", ignoreCase = true)) {
            Log.e(TAG, "refusing to upload: ingestUrl must be https (cleartext forbidden)")
            _state.value = StreamState.ERROR
            return
        }
        while (scope.isActive) {
            try {
                upload(url, burst)
                reconnect.reset()
                _state.value = StreamState.STREAMING
                _metrics.value = _metrics.value.copy(
                    framesSent = _metrics.value.framesSent + 1,
                    lastAckTimestampMs = System.currentTimeMillis(),
                    lastAckedSequence = burst.sequenceNumber,
                )
                return
            } catch (t: Throwable) {
                Log.w(TAG, "burst ${burst.sequenceNumber} upload failed: ${t.message}")
                _metrics.value = _metrics.value.copy(reconnects = _metrics.value.reconnects + 1)
                _state.value = StreamState.RECONNECTING
                // Bounded effort: after a few attempts, drop this burst (the
                // audio is ephemeral; staying current matters more than
                // delivering every burst).
                if (reconnect.attempts >= MAX_ATTEMPTS) {
                    _metrics.value = _metrics.value.copy(
                        droppedFrames = _metrics.value.droppedFrames + 1
                    )
                    reconnect.reset()
                    return
                }
                delay(reconnect.nextDelayMs())
            }
        }
    }

    private fun upload(url: String, burst: CapturedFrame) {
        val encoder = flacEncoder ?: FlacEncoder(burst.sampleRateHz).also { flacEncoder = it }
        val (payload, codec) = encoder.encode(burst.pcm16Mono)
        val effectiveCodec = if (codec.isBlank()) "pcm16" else codec
        val loc: GeoPoint? = locationProvider?.state?.value
        val identity = DeviceIdentity.get(context)

        // The signed manifest is authoritative: it binds the exact audio bytes
        // (audio_sha256) and the device identity (kid), so the relay/headers can
        // be ignored by the verifier. The legacy x-* headers are kept additively
        // for transition until ingest enforces the signature.
        val manifest = DeviceJws.burstManifest(
            deviceId = identity.deviceId,
            messageId = UUID.randomUUID().toString(),
            bootId = bootId,
            sequence = burst.sequenceNumber,
            capturedMs = burst.captureTimestampMs,
            sampleRate = burst.sampleRateHz,
            durationMs = config.burstDurationMs,
            codec = effectiveCodec,
            latitude = loc?.latitude,
            longitude = loc?.longitude,
            altitude = loc?.altitude,
            audioSha256 = DeviceJws.sha256B64Url(payload),
        )
        val header = DeviceJws.protectedHeader(identity.kid(), DeviceJws.SCHEMA_BURST)
        val jws = identity.signJws(header, manifest.toByteArray(Charsets.UTF_8))

        val headers = buildMap {
            put("X-Device-JWS", jws)
            put("x-device-id", identity.deviceId)
            put("x-seq", burst.sequenceNumber.toString())
            put("x-captured-ms", burst.captureTimestampMs.toString())
            put("x-sample-rate", burst.sampleRateHz.toString())
            put("x-duration-ms", config.burstDurationMs.toString())
            put("x-codec", effectiveCodec)
            // x-origin / x-site intentionally NOT sent: site + origin are server
            // info, assigned by ingest from the device id (a captured phone must
            // not reveal which site/mission it belongs to). See ingest device map.
            loc?.let {
                put("x-lat", it.latitude.toString())
                put("x-lon", it.longitude.toString())
            }
            config.ingestToken.takeIf { it.isNotBlank() }?.let {
                put("Authorization", "Bearer $it")
            }
        }.toHeaders()

        val body = payload.toRequestBody(OCTET_STREAM)
        val request = Request.Builder().url(url).headers(headers).post(body).build()
        TlsClients.forHost(url).newCall(request).execute().use { resp ->
            if (!resp.isSuccessful) error("HTTP ${resp.code}")
        }
    }

    companion object {
        private const val TAG = "AudioUploader"
        private const val MAX_ATTEMPTS = 4
        private val OCTET_STREAM = "application/octet-stream".toMediaType()
    }
}
