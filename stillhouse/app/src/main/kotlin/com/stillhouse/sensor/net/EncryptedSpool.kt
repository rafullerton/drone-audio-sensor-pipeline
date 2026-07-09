package com.stillhouse.sensor.net

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Log
import java.io.File
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * FIFO on-disk spool of opaque byte payloads, each encrypted at rest with a
 * hardware-backed AES-256-GCM key (AndroidKeyStore). This is the low-bandwidth
 * resilience surface: when the uplink can't keep up, event audio is written here
 * and drained oldest-first when the link recovers.
 *
 * This is the ONE place Stillhouse persists audio, and it's deliberately
 * encrypted — a departure from Bonded's "audio is memory-only, never on disk"
 * posture, made because holding event audio through a multi-hour outage is worth
 * more than the never-at-rest guarantee, provided it's encrypted with a key that
 * never leaves the secure element. Files are removed the instant they upload.
 *
 * Ordering: filenames are a zero-padded monotonic sequence, so lexical order ==
 * FIFO order. Cap enforced by drop-oldest.
 */
class EncryptedSpool(dir: File, private val maxBytes: Long) {

    private val root = dir.apply { mkdirs() }
    private val key: SecretKey = loadOrCreateKey()
    private var seq: Long = (root.listFiles()?.mapNotNull { it.nameWithoutExtension.toLongOrNull() }?.maxOrNull() ?: -1L) + 1
    private val lock = Any()

    data class Entry(val id: String, val payload: ByteArray)

    /** Encrypt + append [payload]. Enforces the byte cap by dropping oldest first. */
    fun put(payload: ByteArray) {
        synchronized(lock) {
            val iv = ByteArray(12).also { java.security.SecureRandom().nextBytes(it) }
            val c = Cipher.getInstance(TRANSFORM).apply { init(Cipher.ENCRYPT_MODE, key, GCMParameterSpec(128, iv)) }
            val ct = c.doFinal(payload)
            val f = File(root, "%020d.spool".format(seq++))
            f.outputStream().use { it.write(iv); it.write(ct) }
            enforceCap()
        }
    }

    /** Oldest entry decrypted, or null if empty. Does NOT remove — call [delete] after a successful send. */
    fun peekOldest(): Entry? {
        synchronized(lock) {
            val f = oldestFile() ?: return null
            return try {
                val raw = f.readBytes()
                val iv = raw.copyOfRange(0, 12)
                val ct = raw.copyOfRange(12, raw.size)
                val c = Cipher.getInstance(TRANSFORM).apply { init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, iv)) }
                Entry(f.name, c.doFinal(ct))
            } catch (t: Throwable) {
                // A corrupt/undecryptable file must not wedge the queue — drop it.
                Log.w(TAG, "dropping unreadable spool file ${f.name}: ${t.message}"); f.delete(); peekOldest()
            }
        }
    }

    fun delete(id: String) { synchronized(lock) { File(root, id).delete() } }

    fun isEmpty(): Boolean = synchronized(lock) { (root.listFiles()?.isEmpty() ?: true) }

    fun totalBytes(): Long = synchronized(lock) { root.listFiles()?.sumOf { it.length() } ?: 0L }

    private fun oldestFile(): File? =
        root.listFiles()?.filter { it.extension == "spool" }?.minByOrNull { it.name }

    private fun enforceCap() {
        var total = totalBytes()
        if (total <= maxBytes) return
        val files = root.listFiles()?.filter { it.extension == "spool" }?.sortedBy { it.name } ?: return
        for (f in files) {
            if (total <= maxBytes) break
            total -= f.length()
            f.delete()
            Log.w(TAG, "spool over cap — dropped oldest ${f.name}")
        }
    }

    private fun loadOrCreateKey(): SecretKey {
        val ks = KeyStore.getInstance(KEYSTORE).apply { load(null) }
        (ks.getKey(ALIAS, null) as? SecretKey)?.let { return it }
        val kg = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE)
        val spec = KeyGenParameterSpec.Builder(
            ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        ).setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        kg.init(spec)
        return kg.generateKey()
    }

    companion object {
        private const val TAG = "EncryptedSpool"
        private const val KEYSTORE = "AndroidKeyStore"
        private const val ALIAS = "stillhouse_spool_key"
        private const val TRANSFORM = "AES/GCM/NoPadding"
    }
}
