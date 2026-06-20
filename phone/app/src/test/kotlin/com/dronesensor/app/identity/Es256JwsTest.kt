package com.dronesensor.app.identity

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.security.KeyFactory
import java.security.PrivateKey
import java.security.PublicKey
import java.security.Signature
import java.security.spec.PKCS8EncodedKeySpec
import java.security.spec.X509EncodedKeySpec
import java.util.Base64

/**
 * Pure-JVM tests for [Es256Jws], sharing the fixed vectors with the Python
 * verifier ([ingest/tests/test_signing.py]) via the same
 * `device_signing_vectors.json`. A JWS the phone produces and what Azure
 * verifies are thereby the same wire format.
 *
 * The Keystore-backed key isn't available off-device, so these tests
 * reconstruct the committed test key from the vector file and drive
 * [Es256Jws.signCompact] with a JCA `Signature` in place of the Keystore signer.
 */
class Es256JwsTest {

    private val vectors: JSONObject by lazy {
        val stream = javaClass.getResourceAsStream("/device_signing_vectors.json")
            ?: error("device_signing_vectors.json not found on test classpath")
        JSONObject(stream.readBytes().decodeToString())
    }

    private fun b64UrlDecode(s: String): ByteArray = Base64.getUrlDecoder().decode(s)

    private fun publicKey(): PublicKey {
        val spki = b64UrlDecode(vectors.getString("public_key_spki_b64url"))
        return KeyFactory.getInstance("EC").generatePublic(X509EncodedKeySpec(spki))
    }

    private fun privateKey(): PrivateKey {
        val pkcs8 = b64UrlDecode(vectors.getString("private_key_pkcs8_b64url"))
        return KeyFactory.getInstance("EC").generatePrivate(PKCS8EncodedKeySpec(pkcs8))
    }

    private fun signDer(key: PrivateKey): (ByteArray) -> ByteArray = { data ->
        Signature.getInstance("SHA256withECDSA").run { initSign(key); update(data); sign() }
    }

    @Test
    fun committedBurstJwsVerifies() {
        val jws = vectors.getJSONObject("cases").getJSONObject("burst").getString("jws_compact")
        val payload = JSONObject(Es256Jws.verify(jws, publicKey()).decodeToString())
        assertEquals("GRANITE-004", payload.getString("device_id"))
        assertEquals(1842, payload.getInt("sequence"))
    }

    @Test
    fun committedSohJwsVerifies() {
        val jws = vectors.getJSONObject("cases").getJSONObject("soh").getString("jws_compact")
        val payload = JSONObject(Es256Jws.verify(jws, publicKey()).decodeToString())
        assertEquals("soh", payload.getString("type"))
        assertEquals(84, payload.getInt("battery_percent"))
    }

    @Test
    fun kidMatchesPythonVector() {
        val spki = b64UrlDecode(vectors.getString("public_key_spki_b64url"))
        assertEquals(vectors.getString("kid"), Es256Jws.kidForSpki(spki))
    }

    @Test
    fun protectedHeaderExposesKidWithoutVerifying() {
        val jws = vectors.getJSONObject("cases").getJSONObject("burst").getString("jws_compact")
        val header = JSONObject(Es256Jws.protectedHeaderBytes(jws).decodeToString())
        assertEquals(vectors.getString("kid"), header.getString("kid"))
        assertEquals("ES256", header.getString("alg"))
    }

    @Test
    fun roundTripSignThenVerify() {
        val kid = vectors.getString("kid")
        val header = """{"alg":"ES256","kid":"$kid","schema":"audio_burst"}"""
        val payload = """{"hello":"world","n":42}""".toByteArray()
        val jws = Es256Jws.signCompact(header, payload, signDer(privateKey()))
        assertTrue(Es256Jws.verify(jws, publicKey()).contentEquals(payload))
    }

    @Test
    fun tamperedPayloadRejected() {
        try {
            Es256Jws.verify(vectors.getString("tampered_jws"), publicKey())
            fail("tampered JWS must not verify")
        } catch (expected: IllegalStateException) {
            // expected: signature does not verify
        }
    }

    @Test
    fun derJoseRoundTrip() {
        // A JCA DER signature -> JOSE -> DER must verify identically.
        val data = "abc".toByteArray()
        val der = signDer(privateKey())(data)
        val jose = Es256Jws.derToJose(der)
        assertEquals(64, jose.size)
        val der2 = Es256Jws.joseToDer(jose)
        val v = Signature.getInstance("SHA256withECDSA").apply {
            initVerify(publicKey()); update(data)
        }
        assertTrue(v.verify(der2))
    }
}
