package com.connectivity.monitor

import android.content.Context
import android.util.Log
import org.json.JSONObject
import java.io.File

/**
 * Store-and-forward for SoH. When the uplink is down, each report is appended to
 * a small on-disk JSONL spool; when connectivity returns it's drained oldest-first
 * so no health history is lost across an outage. Capped at
 * [MonitorConfig.SPOOL_MAX_LINES] lines (drop-oldest) so a long outage can't fill
 * storage. Deliberately simple + synchronous — this runs on the monitor's single
 * background tick, not a hot path.
 */
class SohSpool(context: Context) {

    private val file = File(context.filesDir, "soh_spool.jsonl")
    private val lock = Any()

    /** Append one report (its original capture time + payload) to the tail. */
    fun add(capturedMs: Long, soh: Map<String, Any?>) = synchronized(lock) {
        runCatching {
            val entry = JSONObject().put("t", capturedMs).put("soh", JSONObject(soh))
            file.appendText(entry.toString() + "\n")
            trim()
        }.onFailure { Log.w(TAG, "spool add failed: ${it.message}") }
        Unit
    }

    fun count(): Int = synchronized(lock) {
        runCatching { if (file.exists()) file.readLines().count { it.isNotBlank() } else 0 }.getOrDefault(0)
    }

    fun bytes(): Long = synchronized(lock) { if (file.exists()) file.length() else 0L }

    /**
     * Drain oldest-first. [post] returns true on a successful upload. Stops at the
     * first failure (link still down) and keeps that entry + everything newer, so
     * ordering holds and nothing is dropped. Returns how many were sent.
     */
    fun drain(post: (capturedMs: Long, soh: Map<String, Any?>) -> Boolean): Int = synchronized(lock) {
        if (!file.exists()) return 0
        val lines = runCatching { file.readLines().filter { it.isNotBlank() } }.getOrDefault(emptyList())
        if (lines.isEmpty()) return 0
        var sent = 0
        var i = 0
        while (i < lines.size) {
            val parsed = parse(lines[i])
            if (parsed == null) { i++; continue }        // drop a corrupt line, keep going
            if (post(parsed.first, parsed.second)) { sent++; i++ } else break  // link down → stop
        }
        // Rewrite whatever's left (the un-sent tail); delete the file if empty.
        val remaining = lines.drop(i)
        runCatching {
            if (remaining.isEmpty()) file.delete()
            else file.writeText(remaining.joinToString("\n") + "\n")
        }
        sent
    }

    private fun parse(line: String): Pair<Long, Map<String, Any?>>? = runCatching {
        val o = JSONObject(line)
        val t = o.optLong("t")
        val sohObj = o.getJSONObject("soh")
        val map = HashMap<String, Any?>(sohObj.length())
        for (k in sohObj.keys()) map[k] = sohObj.get(k)
        t to map
    }.getOrNull()

    private fun trim() {
        val cap = MonitorConfig.SPOOL_MAX_LINES
        val lines = runCatching { file.readLines().filter { it.isNotBlank() } }.getOrDefault(emptyList())
        if (lines.size > cap) {
            val kept = lines.takeLast(cap)
            runCatching { file.writeText(kept.joinToString("\n") + "\n") }
            Log.w(TAG, "spool over cap; dropped ${lines.size - cap} oldest")
        }
    }

    companion object { private const val TAG = "SohSpool" }
}
