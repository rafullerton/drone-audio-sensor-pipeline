package com.dronesensor.app.identity

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.security.KeyFactory
import java.security.PrivateKey
import java.security.PublicKey
import java.security.Signature
import java.security.spec.PKCS8EncodedKeySpec
import java.security.spec.X509EncodedKeySpec
import java.util.Base64

/** Tests the signed-payload builders + the sign/verify path over a real manifest. */
class DeviceJwsTest {

    private val vectors: JSONObject by lazy {
        JSONObject(
            javaClass.getResourceAsStream("/device_signing_vectors.json")!!
                .readBytes().decodeToString()
        )
    }

    private fun b64UrlDecode(s: String) = Base64.getUrlDecoder().decode(s)

    private fun publicKey(): PublicKey = KeyFactory.getInstance("EC")
        .generatePublic(X509EncodedKeySpec(b64UrlDecode(vectors.getString("public_key_spki_b64url"))))

    private fun privateKey(): PrivateKey = KeyFactory.getInstance("EC")
        .generatePrivate(PKCS8EncodedKeySpec(b64UrlDecode(vectors.getString("private_key_pkcs8_b64url"))))

    private fun sign(): (ByteArray) -> ByteArray = { data ->
        Signature.getInstance("SHA256withECDSA").run { initSign(privateKey()); update(data); sign() }
    }

    @Test
    fun sha256MatchesKnownEmptyHash() {
        // base64url(SHA-256("")) — the same value the Python vector uses.
        assertEquals(
            "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU",
            DeviceJws.sha256B64Url(ByteArray(0)),
        )
    }

    @Test
    fun protectedHeaderHasRequiredClaims() {
        val h = JSONObject(DeviceJws.protectedHeader("KID123", DeviceJws.SCHEMA_BURST))
        assertEquals("ES256", h.getString("alg"))
        assertEquals("KID123", h.getString("kid"))
        assertEquals("audio_burst", h.getString("schema"))
    }

    @Test
    fun burstManifestSignsAndVerifiesAndBindsAudio() {
        val audio = byteArrayOf(1, 2, 3, 4, 5)
        val audioSha = DeviceJws.sha256B64Url(audio)
        val manifest = DeviceJws.burstManifest(
            deviceId = "GRANITE-004",
            messageId = "m-1",
            bootId = "b-1",
            sequence = 7,
            capturedMs = 1781898125123,
            sampleRate = 16000,
            durationMs = 5000,
            codec = "flac",
            latitude = 28.27,
            longitude = -80.73,
            altitude = -16.6,
            audioSha256 = audioSha,
        )
        val header = DeviceJws.protectedHeader("kid", DeviceJws.SCHEMA_BURST)
        val jws = Es256Jws.signCompact(header, manifest.toByteArray(), sign())

        val verified = JSONObject(Es256Jws.verify(jws, publicKey()).decodeToString())
        assertEquals("GRANITE-004", verified.getString("device_id"))
        assertEquals(7, verified.getLong("sequence").toInt())
        // The manifest binds the exact audio bytes.
        assertEquals(DeviceJws.sha256B64Url(audio), verified.getString("audio_sha256"))
    }

    @Test
    fun burstManifestOmitsAbsentLocation() {
        val manifest = JSONObject(
            DeviceJws.burstManifest(
                deviceId = "d", messageId = "m", bootId = "b", sequence = 1,
                capturedMs = 1, sampleRate = 16000, durationMs = 5000, codec = "flac",
                latitude = null, longitude = null, altitude = null, audioSha256 = "x",
            )
        )
        assertFalse(manifest.has("latitude"))
        assertFalse(manifest.has("altitude"))
    }

    @Test
    fun sohManifestWrapsFields() {
        val manifest = JSONObject(
            DeviceJws.sohManifest(
                deviceId = "GRANITE-004",
                capturedMs = 123L,
                soh = mapOf("battery_percent" to 84, "charging" to true, "skipme" to null),
            )
        )
        assertEquals("soh", manifest.getString("type"))
        assertEquals("GRANITE-004", manifest.getString("device_id"))
        assertEquals(84, manifest.getInt("battery_percent"))
        assertTrue(manifest.getBoolean("charging"))
        assertFalse(manifest.has("skipme")) // nulls dropped
    }
}
