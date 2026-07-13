// GENERATED COPY of phone/.../health/CrashReporter.kt — edit the Bonded original + re-run
// gauger/tools/port_shared.sh. Do not hand-edit this file.
package com.connectivity.monitor.health

import android.content.Context
import android.os.Build
import com.connectivity.monitor.BuildConfig
import org.json.JSONObject
import java.io.File

/**
 * Persists uncaught-exception crash reports to local storage and surfaces them
 * in the next SoH upload so the admin sees them without a manual log pull.
 *
 * Call [install] early in Application.onCreate(). Call [take] once per SoH
 * cycle to consume and delete the oldest pending crash (null if none).
 */
object CrashReporter {

    private const val DIR = "crashes"
    private const val MAX_FILES = 10

    fun install(context: Context) {
        val appContext = context.applicationContext
        val prev = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, ex ->
            runCatching { writeCrash(appContext, thread, ex) }
            prev?.uncaughtException(thread, ex)
        }
    }

    /** Read and delete the oldest pending crash file. Returns null if none. */
    fun take(context: Context): JSONObject? {
        val dir = File(context.filesDir, DIR)
        if (!dir.exists()) return null
        val file = dir.listFiles()?.minByOrNull { it.name } ?: return null
        return runCatching {
            JSONObject(file.readText()).also { file.delete() }
        }.getOrNull()
    }

    private fun writeCrash(context: Context, thread: Thread, ex: Throwable) {
        val dir = File(context.filesDir, DIR).also { it.mkdirs() }
        val files = dir.listFiles()?.sortedBy { it.name } ?: emptyList()
        if (files.size >= MAX_FILES) files.first().delete()
        val ts = System.currentTimeMillis()
        val stack = ex.stackTraceToString().lines().take(20).joinToString("\n")
        val payload = JSONObject().apply {
            put("crashedAtMs", ts)
            put("threadName", thread.name)
            put("exception", ex.javaClass.name)
            put("message", ex.message ?: "")
            put("stack", stack)
            put("appVersion", BuildConfig.VERSION_NAME)
            put("appVersionCode", BuildConfig.VERSION_CODE)
            put("androidSdk", Build.VERSION.SDK_INT)
            put("device", "${Build.MANUFACTURER} ${Build.MODEL}".trim())
        }
        File(dir, "$ts.json").writeText(payload.toString())
    }
}
