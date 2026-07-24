// GENERATED COPY of phone/.../update/OtaUpdater.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.update

import android.app.PendingIntent
import android.app.admin.DevicePolicyManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat
import com.stillhouse.sensor.BuildConfig
import com.stillhouse.sensor.config.AppConfig
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/**
 * Twin-driven, self-hosted OTA.
 *
 * The cloud pushes an [OtaDescriptor] (target version + Blob APK URL + sha256)
 * via IoT Hub twin desired properties. When the target version is newer than
 * what's installed, this:
 *   1. downloads the APK from Blob storage (no Google/ADU dependency)
 *   2. verifies the sha256
 *   3. installs it — silently via PackageInstaller when the app is Device
 *      Owner (kiosk phones), or with an operator confirmation prompt otherwise
 *   4. reports each phase back to IoT Hub via [reportOta]
 *
 * Progress/result is also mirrored to AppConfig so a reboot mid-update doesn't
 * re-download an already-installed version.
 */
class OtaUpdater(
    private val context: Context,
    private val reportOta: (Map<String, Any?>) -> Unit,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val config = AppConfig.get(context)
    private val mutex = Mutex()
    private val http = OkHttpClient.Builder()
        .callTimeout(10, TimeUnit.MINUTES)
        .build()

    private val dpm: DevicePolicyManager? =
        ContextCompat.getSystemService(context, DevicePolicyManager::class.java)

    private val isDeviceOwner: Boolean
        get() = dpm?.isDeviceOwnerApp(context.packageName) == true

    /** Entry point: called with the full twin desired-properties object. */
    fun onDesired(desired: JSONObject) {
        val descriptor = OtaDescriptor.fromDesired(desired) ?: return
        if (descriptor.versionCode <= BuildConfig.VERSION_CODE) {
            Log.i(TAG, "OTA target ${descriptor.versionCode} <= current ${BuildConfig.VERSION_CODE}; skip")
            return
        }
        if (descriptor.versionCode == config.lastOtaVersionCode) {
            Log.i(TAG, "OTA target ${descriptor.versionCode} already attempted; skip")
            return
        }
        scope.launch { runUpdate(descriptor) }
    }

    private suspend fun runUpdate(d: OtaDescriptor) = mutex.withLock {
        report(OtaStatus(OtaPhase.DOWNLOADING, d.versionCode))
        val apk = try {
            download(d)
        } catch (t: Throwable) {
            // TRANSIENT — a network blip or a reboot mid-download. Do NOT burn the
            // version (the old code set lastOtaVersionCode before downloading, so an
            // interrupted download permanently skipped that version — the bug that
            // stranded a phone on the prior build). Let the next config poll retry.
            Log.e(TAG, "OTA download failed (transient; will retry)", t)
            report(OtaStatus(OtaPhase.FAILED, d.versionCode, "download: ${t.message}"))
            return
        }

        report(OtaStatus(OtaPhase.VERIFYING, d.versionCode))
        val actual = sha256Hex(apk)
        if (d.sha256.isNotBlank() && actual != d.sha256) {
            apk.delete()
            config.lastOtaVersionCode = d.versionCode   // CONFIRMED bad binary — don't loop
            report(OtaStatus(OtaPhase.FAILED, d.versionCode, "sha256 mismatch"))
            return
        }

        report(OtaStatus(OtaPhase.INSTALLING, d.versionCode))
        try {
            install(apk)
            config.lastOtaVersionCode = d.versionCode   // attempted; success confirmed by restart
            // Success is confirmed asynchronously via OtaInstallReceiver / a
            // restart into the new versionCode; mark INSTALLED optimistically.
            report(OtaStatus(OtaPhase.INSTALLED, d.versionCode))
        } catch (t: Throwable) {
            config.lastOtaVersionCode = d.versionCode   // install rejected (e.g. signature) — don't loop
            Log.e(TAG, "OTA install failed", t)
            report(OtaStatus(OtaPhase.FAILED, d.versionCode, "install: ${t.message}"))
        }
    }

    private fun download(d: OtaDescriptor): File {
        val dir = File(context.filesDir, "ota").apply { mkdirs() }
        val out = File(dir, "app-${d.versionCode}.apk")
        val req = Request.Builder().url(d.url).build()
        http.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) error("HTTP ${resp.code}")
            val body = resp.body ?: error("empty body")
            out.outputStream().use { fos -> body.byteStream().copyTo(fos) }
        }
        return out
    }

    private fun install(apk: File) {
        val installer = context.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(
            PackageInstaller.SessionParams.MODE_FULL_INSTALL
        )
        params.setAppPackageName(context.packageName)
        val sessionId = installer.createSession(params)
        installer.openSession(sessionId).use { session ->
            apk.inputStream().use { input ->
                session.openWrite("ota.apk", 0, apk.length()).use { out ->
                    input.copyTo(out)
                    session.fsync(out)
                }
            }
            val intent = Intent(context, OtaInstallReceiver::class.java).apply {
                action = OtaInstallReceiver.ACTION
            }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) PendingIntent.FLAG_MUTABLE else 0
            val pi = PendingIntent.getBroadcast(context, sessionId, intent, flags)
            // Device Owner -> silent commit; otherwise the receiver surfaces a
            // user-confirmation prompt.
            session.commit(pi.intentSender)
        }
        Log.i(TAG, "OTA session committed (deviceOwner=$isDeviceOwner)")
    }

    private fun report(status: OtaStatus) {
        Log.i(TAG, "OTA ${status.phase} v${status.targetVersionCode} ${status.error ?: ""}")
        reportOta(status.toTwin())
    }

    private fun sha256Hex(file: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { ins ->
            val buf = ByteArray(64 * 1024)
            while (true) {
                val n = ins.read(buf); if (n < 0) break
                md.update(buf, 0, n)
            }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    companion object {
        private const val TAG = "OtaUpdater"
    }
}
