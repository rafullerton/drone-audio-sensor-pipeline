// GENERATED COPY of phone/.../identity/DeviceJws.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.identity

import org.json.JSONObject
import java.math.BigInteger
import java.security.MessageDigest
import java.security.PublicKey
import java.security.interfaces.ECPublicKey

/**
 * Builders for the signed message payloads the phone sends — the burst manifest
 * and the SoH report — plus the JWS protected header. Pure (org.json + JCA
 * only, no Android), so it is unit-testable and matches the schema the Azure
 * verifier expects (`ingest/src/ingest/signing.py`, vectors in
 * `test-vectors/device_signing_vectors.json`).
 *
 * The signature is produced by [DeviceIdentity.signJws] over
 * `protectedHeader(...)` + the manifest bytes; the manifest binds the audio via
 * `audio_sha256` so the body cannot be swapped under a valid signature.
 */
object DeviceJws {

    const val SCHEMA_BURST = "audio_burst"
    const val SCHEMA_SOH = "soh"

    /** base64url(SHA-256(data)) — used for `audio_sha256` and elsewhere. */
    fun sha256B64Url(data: ByteArray): String =
        Es256Jws.b64UrlEncode(MessageDigest.getInstance("SHA-256").digest(data))

    /** EC P-256 public key as a JWK (for rotate/status request payloads). */
    fun publicKeyJwk(pub: PublicKey): JSONObject {
        val w = (pub as ECPublicKey).w
        return JSONObject()
            .put("kty", "EC").put("crv", "P-256")
            .put("x", Es256Jws.b64UrlEncode(_fixed(w.affineX, 32)))
            .put("y", Es256Jws.b64UrlEncode(_fixed(w.affineY, 32)))
    }

    /** BigInteger -> fixed-length unsigned big-endian (strip sign byte, left-pad). */
    private fun _fixed(v: BigInteger, len: Int): ByteArray {
        var b = v.toByteArray()
        if (b.size > len) b = b.copyOfRange(b.size - len, b.size)   // drop leading sign byte
        if (b.size == len) return b
        val out = ByteArray(len)
        System.arraycopy(b, 0, out, len - b.size, b.size)            // left-pad
        return out
    }

    /** Serialized JWS protected header: alg + schema type + key fingerprint. */
    fun protectedHeader(kid: String, schema: String): String =
        JSONObject()
            .put("alg", "ES256")
            .put("typ", "device-jws")
            .put("kid", kid)
            .put("schema", schema)
            .toString()

    /** The signed burst manifest (audio rides as the HTTP body, bound by hash). */
    @Suppress("LongParameterList")
    fun burstManifest(
        deviceId: String,
        messageId: String,
        bootId: String,
        sequence: Long,
        capturedMs: Long,
        sampleRate: Int,
        durationMs: Int,
        codec: String,
        latitude: Double?,
        longitude: Double?,
        altitude: Double?,
        audioSha256: String,
    ): String = JSONObject()
        .put("v", 1)
        .put("type", "audio_burst")
        .put("device_id", deviceId)
        .put("message_id", messageId)
        .put("boot_id", bootId)
        .put("sequence", sequence)
        .put("captured_ms", capturedMs)
        .put("sample_rate", sampleRate)
        .put("duration_ms", durationMs)
        .put("codec", codec)
        // org.json omits keys set to JSONObject.NULL? No — put(key, null) removes
        // the key, which is what we want for an absent fix.
        .apply {
            if (latitude != null) put("latitude", latitude)
            if (longitude != null) put("longitude", longitude)
            if (altitude != null) put("altitude", altitude)
        }
        .put("audio_sha256", audioSha256)
        .toString()

    /** A signed SoH report: the SoH fields wrapped with identity + timestamp. */
    fun sohManifest(
        deviceId: String,
        capturedMs: Long,
        soh: Map<String, Any?>,
    ): String = JSONObject()
        .put("v", 1)
        .put("type", "soh")
        .put("device_id", deviceId)
        .put("captured_ms", capturedMs)
        .apply { soh.forEach { (k, v) -> if (v != null) put(k, v) } }
        .toString()
}
