// GENERATED COPY of phone/.../identity/DeviceIdentity.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.identity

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
 * Hardware-backed device identity (Bonded).
 *
 * An EC P-256 keypair lives inside `AndroidKeyStore` (StrongBox when available);
 * the private key never leaves the secure element. The key signs each burst/SoH
 * as a Barrel Proof JWS.
 *
 * **Rotation (rolling keys).** The active signing key is named by an alias stored
 * in prefs. To roll, [beginRotation] generates a NEW alias key (the old stays
 * active so in-flight signing keeps working), the caller proves continuity by
 * signing the rotate request with the OLD key, and on the server's ACK
 * [commitRotation] switches the active alias to the new key and deletes the old.
 * On failure [abortRotation] discards the unused new key.
 */
class DeviceIdentity private constructor(context: Context) {

    private val prefs = context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    @Volatile private var cachedId: String? = null

    val deviceId: String
        get() = cachedId ?: synchronized(this) {
            cachedId ?: (prefs.getString(KEY_DEVICE_ID, null) ?: generateDeviceIdAndPersist())
                .also { cachedId = it }
        }

    init {
        ensureKeyPair(activeAlias())
        if (com.connectivity.monitor.BuildConfig.DEBUG) {
            runCatching {
                android.util.Log.i("DeviceEnroll",
                    "kid=${kid()} pem=${publicKeyPem().replace("\n", "\\n")}")
            }
        }
    }

    fun overrideDeviceId(newId: String) {
        prefs.edit { putString(KEY_DEVICE_ID, newId) }
        cachedId = newId
    }

    /** Drop the server-assigned device id, reverting to a fresh random DRONE-SENSOR
     *  id. Used when the server has deprovisioned this device and it must re-enroll. */
    fun clearAssignedDeviceId() {
        prefs.edit { remove(KEY_DEVICE_ID) }
        cachedId = null
    }

    // --- active-key signing (Barrel Proof) ---------------------------------

    private fun activeAlias(): String = prefs.getString(KEY_ACTIVE_ALIAS, KEY_ALIAS_V1)!!

    /** Active-key public key in PEM (SubjectPublicKeyInfo) format. */
    fun publicKeyPem(): String = pemOf(loadPublicKey(activeAlias()))

    /** Sign `data` with the ACTIVE Keystore key, returning ASN.1 DER bytes. */
    fun signSha256Der(data: ByteArray): ByteArray = signWith(activeAlias(), data)

    /** Active-key `kid` = base64url(SHA-256(SPKI DER)). */
    fun kid(): String = Es256Jws.kidForSpki(loadPublicKey(activeAlias()).encoded)

    /** Active-key public key (for rotate/status request JWKs). */
    fun activePublicKey(): PublicKey = loadPublicKey(activeAlias())

    /** Sign [payload] as a compact ES256 JWS with the ACTIVE key. */
    fun signJws(protectedHeaderJson: String, payload: ByteArray): String =
        Es256Jws.signCompact(protectedHeaderJson, payload, ::signSha256Der)

    // --- rotation ----------------------------------------------------------

    /** Generate a new (not-yet-active) rotation key; returns its alias. */
    fun beginRotation(): String {
        val alias = "drone_sensor_signing_key_" + UUID.randomUUID().toString().take(8)
        ensureKeyPair(alias)
        return alias
    }

    fun kidForAlias(alias: String): String = Es256Jws.kidForSpki(loadPublicKey(alias).encoded)

    fun publicKeyOf(alias: String): PublicKey = loadPublicKey(alias)

    /** Sign with a SPECIFIC alias (e.g. the OLD key, to authorize a rotation). */
    fun signWith(alias: String, data: ByteArray): ByteArray {
        val sig = Signature.getInstance("SHA256withECDSA")
        sig.initSign(loadPrivateKey(alias))
        sig.update(data)
        return sig.sign()
    }

    /** Make [newAlias] the active key and delete the previous one. */
    fun commitRotation(newAlias: String) {
        val old = activeAlias()
        prefs.edit { putString(KEY_ACTIVE_ALIAS, newAlias) }
        if (old != newAlias) deleteAlias(old)
    }

    /** Discard an unused rotation key (rotation failed). */
    fun abortRotation(alias: String) {
        if (alias != activeAlias()) deleteAlias(alias)
    }

    // --- internals ---------------------------------------------------------

    private fun pemOf(pub: PublicKey): String {
        val b64 = Base64.encodeToString(pub.encoded, Base64.NO_WRAP)
        return "-----BEGIN PUBLIC KEY-----\n${b64.chunked(64).joinToString("\n")}\n-----END PUBLIC KEY-----\n"
    }

    private fun generateDeviceIdAndPersist(): String {
        val id = "DRONE-SENSOR-" + UUID.randomUUID().toString().take(8).uppercase()
        prefs.edit { putString(KEY_DEVICE_ID, id) }
        return id
    }

    private fun ensureKeyPair(alias: String) {
        val ks = KeyStore.getInstance(KEYSTORE).also { it.load(null) }
        if (ks.containsAlias(alias)) return
        val kpg = KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, KEYSTORE)
        val builder = KeyGenParameterSpec.Builder(
            alias, KeyProperties.PURPOSE_SIGN or KeyProperties.PURPOSE_VERIFY,
        ).setAlgorithmParameterSpec(ECGenParameterSpec("secp256r1"))
            .setDigests(KeyProperties.DIGEST_SHA256)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            try {
                builder.setIsStrongBoxBacked(true)
                kpg.initialize(builder.build()); kpg.generateKeyPair(); return
            } catch (_: Throwable) {
                builder.setIsStrongBoxBacked(false)
            }
        }
        kpg.initialize(builder.build()); kpg.generateKeyPair()
    }

    private fun deleteAlias(alias: String) {
        runCatching { KeyStore.getInstance(KEYSTORE).also { it.load(null) }.deleteEntry(alias) }
    }

    private fun loadPrivateKey(alias: String): PrivateKey {
        val ks = KeyStore.getInstance(KEYSTORE).also { it.load(null) }
        return ks.getKey(alias, null) as PrivateKey
    }

    private fun loadPublicKey(alias: String): PublicKey {
        val ks = KeyStore.getInstance(KEYSTORE).also { it.load(null) }
        return ks.getCertificate(alias).publicKey
    }

    companion object {
        private const val PREFS = "drone_sensor_identity"
        private const val KEY_DEVICE_ID = "device_id"
        private const val KEY_ALIAS_V1 = "drone_sensor_signing_key_v1"
        private const val KEY_ACTIVE_ALIAS = "active_key_alias"
        private const val KEYSTORE = "AndroidKeyStore"

        @Volatile private var instance: DeviceIdentity? = null

        fun get(context: Context): DeviceIdentity =
            instance ?: synchronized(this) {
                instance ?: DeviceIdentity(context).also { instance = it }
            }
    }
}
