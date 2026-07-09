package com.stillhouse.sensor.audio

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat
import com.stillhouse.sensor.StillhouseConfig
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Continuous capture straight into the [RingBuffer].
 *
 * Unlike Bonded's AudioFrameProducer (which emits discrete 5 s bursts for
 * immediate upload), Stillhouse never uploads on cadence — it feeds one
 * uninterrupted PCM stream into the ring and lets the detector decide what's
 * worth sending. Capture at 48 kHz + anti-alias decimate to 16 kHz is carried
 * over verbatim from Bonded (fixes the device-resampler aliasing at 6.5-8 kHz);
 * the UNPROCESSED mic source is kept (no AGC/NS ducking a drone tone).
 */
class RingCapture(
    private val context: Context,
    val ring: RingBuffer,
    private val clock: () -> Long,
) {
    private val sampleRateHz = StillhouseConfig.SAMPLE_RATE_HZ
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var job: Job? = null
    private var record: AudioRecord? = null
    @Volatile var running = false; private set

    @SuppressLint("MissingPermission")
    fun start() {
        if (job?.isActive == true) return
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO)
            != PackageManager.PERMISSION_GRANTED) {
            Log.w(TAG, "RECORD_AUDIO not granted; cannot capture"); return
        }
        var captureRate =
            if (NATIVE % sampleRateHz == 0) NATIVE else sampleRateHz
        var rec = open(captureRate)
        if (rec == null && captureRate != sampleRateHz) {
            captureRate = sampleRateHz; rec = open(captureRate)
        }
        if (rec == null) { Log.e(TAG, "AudioRecord init failed"); return }
        val decim = captureRate / sampleRateHz
        val decimator = if (decim > 1)
            AntiAliasDecimator(captureRate, decim, StillhouseConfig.ANTIALIAS_CUTOFF_HZ) else null
        Log.i(TAG, "capture=${captureRate}Hz /$decim -> ${sampleRateHz}Hz antialias=${decimator != null}")

        record = rec
        rec.startRecording()
        running = true
        ring.reanchor(clock())
        job = scope.launch {
            val nativeChunk = ShortArray(maxOf(captureRate / 4, 1024))
            val readBytes = ByteArray(nativeChunk.size * 2)
            val decBuf = ShortArray(decimator?.maxOutputs(nativeChunk.size) ?: nativeChunk.size)
            try {
                while (isActive) {
                    val bytes = rec.read(readBytes, 0, readBytes.size)
                    if (bytes <= 0) { Log.w(TAG, "read=$bytes; stopping"); break }
                    val n = bytes / 2
                    var i = 0; var b = 0
                    while (i < n) {
                        nativeChunk[i] = ((readBytes[b].toInt() and 0xFF) or (readBytes[b + 1].toInt() shl 8)).toShort()
                        i++; b += 2
                    }
                    val m = if (decimator != null) decimator.process(nativeChunk, n, decBuf, 0)
                            else { System.arraycopy(nativeChunk, 0, decBuf, 0, n); n }
                    ring.append(decBuf, m)
                }
            } catch (t: Throwable) {
                Log.e(TAG, "capture loop error", t)
            } finally { running = false }
        }
    }

    fun stop() {
        job?.cancel(); job = null
        record?.runCatching { if (state == AudioRecord.STATE_INITIALIZED) stop(); release() }
        record = null; running = false
    }

    private fun open(rate: Int): AudioRecord? {
        val minBuf = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val bufBytes = maxOf(minBuf * 2, rate * 2 * 2)
        val sources = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N)
            listOf(MediaRecorder.AudioSource.UNPROCESSED, MediaRecorder.AudioSource.MIC)
        else listOf(MediaRecorder.AudioSource.MIC)
        for (src in sources) {
            try {
                val r = AudioRecord(src, rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, bufBytes)
                if (r.state == AudioRecord.STATE_INITIALIZED) {
                    Log.i(TAG, "mic source=$src rate=${rate}Hz"); return r
                }
                r.release()
            } catch (e: Exception) { Log.w(TAG, "source=$src rate=$rate failed: ${e.message}") }
        }
        return null
    }

    companion object { private const val TAG = "RingCapture"; private const val NATIVE = 48_000 }
}
