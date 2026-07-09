// GENERATED COPY of phone/.../identity/Es256Jws.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.identity

import java.security.MessageDigest
import java.security.PublicKey
import java.security.Signature
import java.util.Base64

/**
 * ES256 compact-JWS primitives — the device half of the signing crypto spine
 * (`docs/DEVICE_SIGNING_ARCHITECTURE_PLAN.local.md`).
 *
 * Deliberately free of Android/Keystore dependencies so it is unit-testable on a
 * plain JVM and shares fixed vectors with the Python verifier
 * (`ingest/src/ingest/signing.py`). The Keystore wiring lives in
 * [DeviceIdentity]; this object only does encoding + the DER↔JOSE bridge.
 *
 * Conventions (must match the Python side byte-for-byte):
 *  - base64url **without padding** for every segment;
 *  - signing input is `ASCII(protectedB64) + "." + ASCII(payloadB64)`;
 *  - the JCA `SHA256withECDSA` signature is ASN.1/DER and is converted to the
 *    JOSE fixed-width `r||s` (64 bytes for P-256) before encoding;
 *  - `kid = base64url(SHA-256(SubjectPublicKeyInfo DER))`.
 */
object Es256Jws {

    private const val COORD_BYTES = 32 // P-256 field element width
    private val URL_ENCODER = Base64.getUrlEncoder().withoutPadding()
    private val URL_DECODER = Base64.getUrlDecoder()

    fun b64UrlEncode(data: ByteArray): String = URL_ENCODER.encodeToString(data)

    fun b64UrlDecode(text: String): ByteArray = URL_DECODER.decode(text)

    /** `kid` = base64url(SHA-256(SubjectPublicKeyInfo DER)). */
    fun kidForSpki(spkiDer: ByteArray): String =
        b64UrlEncode(MessageDigest.getInstance("SHA-256").digest(spkiDer))

    /**
     * Build a compact ES256 JWS. [protectedHeaderJson] is the serialized
     * protected header (the caller controls field order); [signDer] signs the
     * ASCII signing input and returns an ASN.1/DER ECDSA signature (exactly what
     * a Keystore `Signature("SHA256withECDSA")` produces).
     */
    fun signCompact(
        protectedHeaderJson: String,
        payload: ByteArray,
        signDer: (ByteArray) -> ByteArray,
    ): String {
        val protectedB64 = b64UrlEncode(protectedHeaderJson.toByteArray(Charsets.UTF_8))
        val payloadB64 = b64UrlEncode(payload)
        val signingInput = "$protectedB64.$payloadB64".toByteArray(Charsets.US_ASCII)
        val jose = derToJose(signDer(signingInput))
        return "$protectedB64.$payloadB64.${b64UrlEncode(jose)}"
    }

    /** Decode the protected header bytes without verifying (to read `kid`). */
    fun protectedHeaderBytes(jws: String): ByteArray {
        val parts = jws.split(".")
        require(parts.size == 3) { "compact JWS must have 3 parts" }
        return b64UrlDecode(parts[0])
    }

    /**
     * Verify a compact ES256 JWS with [publicKey]; returns the raw payload
     * bytes. Throws on a structural or signature failure. (Verification path is
     * primarily for tests/interop — the production verifier is in Azure.)
     */
    fun verify(jws: String, publicKey: PublicKey): ByteArray {
        val parts = jws.split(".")
        require(parts.size == 3) { "compact JWS must have 3 parts" }
        val (protectedB64, payloadB64, sigB64) = parts
        val signingInput = "$protectedB64.$payloadB64".toByteArray(Charsets.US_ASCII)
        val der = joseToDer(b64UrlDecode(sigB64))
        val verifier = Signature.getInstance("SHA256withECDSA").apply {
            initVerify(publicKey)
            update(signingInput)
        }
        check(verifier.verify(der)) { "signature does not verify" }
        return b64UrlDecode(payloadB64)
    }

    // --- DER <-> JOSE signature conversion (P-256) -----------------------------

    /** ASN.1/DER `SEQUENCE { INTEGER r, INTEGER s }` -> JOSE `r||s` (64 bytes). */
    fun derToJose(der: ByteArray): ByteArray {
        var i = 0
        require(der[i++].toInt() and 0xff == 0x30) { "bad DER: no SEQUENCE" }
        readLen(der, i).let { i = it.next }
        require(der[i++].toInt() and 0xff == 0x02) { "bad DER: no r INTEGER" }
        val rLen = readLen(der, i).also { i = it.next }.value
        val r = der.copyOfRange(i, i + rLen); i += rLen
        require(der[i++].toInt() and 0xff == 0x02) { "bad DER: no s INTEGER" }
        val sLen = readLen(der, i).also { i = it.next }.value
        val s = der.copyOfRange(i, i + sLen)
        return toFixed(r) + toFixed(s)
    }

    /** JOSE `r||s` (64 bytes) -> ASN.1/DER `SEQUENCE { INTEGER r, INTEGER s }`. */
    fun joseToDer(jose: ByteArray): ByteArray {
        require(jose.size == 2 * COORD_BYTES) { "ES256 sig must be 64 bytes" }
        val r = asn1Int(jose.copyOfRange(0, COORD_BYTES))
        val s = asn1Int(jose.copyOfRange(COORD_BYTES, 2 * COORD_BYTES))
        val body = r + s
        return byteArrayOf(0x30) + encodeLen(body.size) + body
    }

    private class Len(val value: Int, val next: Int)

    private fun readLen(buf: ByteArray, at: Int): Len {
        val b0 = buf[at].toInt() and 0xff
        if (b0 < 0x80) return Len(b0, at + 1)
        val n = b0 and 0x7f
        var v = 0
        for (k in 1..n) v = (v shl 8) or (buf[at + k].toInt() and 0xff)
        return Len(v, at + 1 + n)
    }

    private fun encodeLen(len: Int): ByteArray {
        if (len < 0x80) return byteArrayOf(len.toByte())
        val bytes = ArrayList<Byte>()
        var v = len
        while (v > 0) { bytes.add(0, (v and 0xff).toByte()); v = v ushr 8 }
        return byteArrayOf((0x80 or bytes.size).toByte()) + bytes.toByteArray()
    }

    /** Strip leading zeros, left-pad to 32 bytes (a JOSE coordinate). */
    private fun toFixed(int: ByteArray): ByteArray {
        var start = 0
        while (start < int.size - 1 && int[start].toInt() == 0) start++
        val trimmed = int.copyOfRange(start, int.size)
        require(trimmed.size <= COORD_BYTES) { "coordinate too large" }
        val out = ByteArray(COORD_BYTES)
        System.arraycopy(trimmed, 0, out, COORD_BYTES - trimmed.size, trimmed.size)
        return out
    }

    /** Encode a fixed-width magnitude as a minimal positive ASN.1 INTEGER TLV. */
    private fun asn1Int(magnitude: ByteArray): ByteArray {
        var start = 0
        while (start < magnitude.size - 1 && magnitude[start].toInt() == 0) start++
        var v = magnitude.copyOfRange(start, magnitude.size)
        if (v[0].toInt() and 0x80 != 0) v = byteArrayOf(0) + v // keep it positive
        return byteArrayOf(0x02) + encodeLen(v.size) + v
    }
}
