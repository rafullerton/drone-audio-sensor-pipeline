package com.dronesensor.app.identity

import android.content.Context
import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import androidx.core.content.edit
import java.security.KeyPairGenerator
import java.security.KeyStore
import java.security.PrivateKey
import java.security.PublicKey
import java.security.Signature
import java.security.spec.ECGenParameterSpec
import java.util.UUID

/**
 * Hardware-backed device identity.
 *
 * On first launch an EC P-256 keypair is generated inside `AndroidKeyStore`
 * (StrongBox when available); the private key never leaves the secure element.
 * A human-readable `device_id` is persisted and is the identifier the rest of
 * the system uses.
 *
 * In the Azure design IoT Hub auth is via a DPS-issued symmetric key (or the
 * cached hub connection string), so the Keystore key isn't on the hot auth
 * path today. It is retained as the device's hardware root: the public-key PEM
 * can be enrolled with DPS for X.509 attestation, and the key can sign
 * artifacts (e.g. an ingest auth challenge) without ever exposing the secret.
 */
class DeviceIdentity private constructor(context: Context) {

    private val prefs = context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    // Not `by lazy`: a twin-pushed codeword (overrideDeviceId) must take effect
    // for the current process immediately (burst headers read deviceId per
    // upload), not only after the next restart.
    @Volatile private var cachedId: String? = null

    val deviceId: String
        get() = cachedId ?: synchronized(this) {
            cachedId ?: (prefs.getString(KEY_DEVICE_ID, null) ?: generateDeviceIdAndPersist())
                .also { cachedId = it }
        }

    init {
        ensureKeyPair()
        if (com.dronesensor.app.BuildConfig.DEBUG) {
            // Debug-only: surface the (non-secret) public key + kid so it can be
            // enrolled in the registry during bring-up. The private key never
            // leaves the secure element. Stripped from release builds.
            runCatching {
                android.util.Log.i(
                    "DeviceEnroll",
                    "kid=${kid()} pem=${publicKeyPem().replace("\n", "\\n")}",
                )
            }
        }
    }

    fun overrideDeviceId(newId: String) {
        prefs.edit { putString(KEY_DEVICE_ID, newId) }
        cachedId = newId
    }

    /** Device public key in PEM (SubjectPublicKeyInfo) format. */
    fun publicKeyPem(): String {
        val encoded = loadPublicKey().encoded
        val b64 = Base64.encodeToString(encoded, Base64.NO_WRAP)
        val wrapped = b64.chunked(64).joinToString("\n")
        return "-----BEGIN PUBLIC KEY-----\n$wrapped\n-----END PUBLIC KEY-----\n"
    }

    /** Sign `data` with the Keystore private key, returning ASN.1 DER bytes. */
    fun signSha256Der(data: ByteArray): ByteArray {
        val sig = Signature.getInstance("SHA256withECDSA")
        sig.initSign(loadPrivateKey())
        sig.update(data)
        return sig.sign()
    }

    /**
     * Key id used in the JWS protected header: base64url(SHA-256(SPKI DER)).
     * Stable for the lifetime of the Keystore key; the registry binds it to a
     * `device_id`. See [Es256Jws.kidForSpki].
     */
    fun kid(): String = Es256Jws.kidForSpki(loadPublicKey().encoded)

    /**
     * Sign [payload] as a compact ES256 JWS with the given serialized protected
     * header. The Keystore private key never leaves the secure element — only its
     * DER signature does, which [Es256Jws] converts to the JOSE form. This is the
     * `X-Device-JWS` the phone attaches to each burst/SoH; Azure verifies it with
     * `ingest/src/ingest/signing.py`.
     */
    fun signJws(protectedHeaderJson: String, payload: ByteArray): String =
        Es256Jws.signCompact(protectedHeaderJson, payload, ::signSha256Der)

    private fun generateDeviceIdAndPersist(): String {
        val id = "DRONE-SENSOR-" + UUID.randomUUID().toString().take(8).uppercase()
        prefs.edit { putString(KEY_DEVICE_ID, id) }
        return id
    }

    private fun ensureKeyPair() {
        val ks = KeyStore.getInstance(KEYSTORE).also { it.load(null) }
        if (ks.containsAlias(KEY_ALIAS)) return

        val kpg = KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, KEYSTORE)
        val builder = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_SIGN or KeyProperties.PURPOSE_VERIFY,
        )
            .setAlgorithmParameterSpec(ECGenParameterSpec("secp256r1"))
            .setDigests(KeyProperties.DIGEST_SHA256)

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            try {
                builder.setIsStrongBoxBacked(true)
                kpg.initialize(builder.build())
                kpg.generateKeyPair()
                return
            } catch (_: Throwable) {
                builder.setIsStrongBoxBacked(false)
            }
        }
        kpg.initialize(builder.build())
        kpg.generateKeyPair()
    }

    private fun loadPrivateKey(): PrivateKey {
        val ks = KeyStore.getInstance(KEYSTORE).also { it.load(null) }
        return ks.getKey(KEY_ALIAS, null) as PrivateKey
    }

    private fun loadPublicKey(): PublicKey {
        val ks = KeyStore.getInstance(KEYSTORE).also { it.load(null) }
        return ks.getCertificate(KEY_ALIAS).publicKey
    }

    companion object {
        private const val PREFS = "drone_sensor_identity"
        private const val KEY_DEVICE_ID = "device_id"
        private const val KEY_ALIAS = "drone_sensor_signing_key_v1"
        private const val KEYSTORE = "AndroidKeyStore"

        @Volatile private var instance: DeviceIdentity? = null

        fun get(context: Context): DeviceIdentity =
            instance ?: synchronized(this) {
                instance ?: DeviceIdentity(context).also { instance = it }
            }
    }
}
