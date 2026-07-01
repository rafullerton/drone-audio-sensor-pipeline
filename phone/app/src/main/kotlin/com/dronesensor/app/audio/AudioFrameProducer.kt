package com.dronesensor.app.audio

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
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Captures fixed-length audio bursts (16 kHz mono PCM16). The burst length is
 * `frameDurationMs` — 5000 ms in the Azure design, so each [CapturedFrame] is a
 * 5-second buffer ready to FLAC-encode and upload.
 */
class AudioFrameProducer(
    private val context: Context,
    private val sampleRateHz: Int,
    private val frameDurationMs: Int,
    queueCapacity: Int,
    // Burst-capture wall clock. Defaults to the device clock; the service injects
    // TimeSync.nowMs() so WiFi-only phones (no cellular NITZ, drifting RTC) get a
    // corrected timestamp.
    private val clock: () -> Long = { System.currentTimeMillis() }
) {

    private val frameSamples: Int = sampleRateHz * frameDurationMs / 1000
    private val frameBytes: Int = frameSamples * BYTES_PER_SAMPLE

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var captureJob: Job? = null
    private var audioRecord: AudioRecord? = null

    private val _frames = MutableSharedFlow<CapturedFrame>(
        replay = 0,
        extraBufferCapacity = queueCapacity,
        onBufferOverflow = BufferOverflow.DROP_OLDEST
    )
    val frames: SharedFlow<CapturedFrame> = _frames.asSharedFlow()

    private val _isActive = MutableStateFlow(false)
    val isActive: StateFlow<Boolean> = _isActive.asStateFlow()

    private val _droppedFrames = MutableStateFlow(0)
    val droppedFrames: StateFlow<Int> = _droppedFrames.asStateFlow()

    @SuppressLint("MissingPermission")
    fun start() {
        if (captureJob?.isActive == true) return
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO)
            != PackageManager.PERMISSION_GRANTED
        ) {
            Log.w(TAG, "RECORD_AUDIO permission not granted; cannot start capture")
            return
        }

        // Capture at the device NATIVE rate (48 kHz) and decimate to sampleRateHz
        // in-app behind a steep anti-alias low-pass, so mic energy above the output
        // Nyquist can't fold back (the device resampler doesn't filter properly —
        // aliasing showed at ~6.5–8 kHz). Fall back to direct capture at the output
        // rate if the native rate won't open or isn't an integer multiple.
        var captureRate = if (NATIVE_RATE_HZ % sampleRateHz == 0) NATIVE_RATE_HZ else sampleRateHz
        var record = openAudioRecord(captureRate, recordBufferBytesFor(captureRate))
        if (record == null && captureRate != sampleRateHz) {
            Log.w(TAG, "native ${captureRate}Hz capture failed; falling back to direct ${sampleRateHz}Hz")
            captureRate = sampleRateHz
            record = openAudioRecord(captureRate, recordBufferBytesFor(captureRate))
        }
        if (record == null) {
            Log.e(TAG, "AudioRecord failed to initialize on any audio source")
            return
        }
        val decim = captureRate / sampleRateHz
        val decimator = if (decim > 1)
            AntiAliasDecimator(captureRate, decim, ANTIALIAS_CUTOFF_HZ) else null
        Log.i(TAG, "capture=${captureRate}Hz decimate/$decim -> ${sampleRateHz}Hz antialias=${decimator != null}")

        audioRecord = record
        record.startRecording()
        _isActive.value = true

        captureJob = scope.launch {
            // Read ~0.25 s of native audio per loop; decimate; accumulate output
            // samples until a full burst (frameSamples) is ready, carrying the
            // remainder so burst boundaries stay sample-accurate.
            val nativeChunk = ShortArray(maxOf(captureRate / 4, 1024))
            val readBytes = ByteArray(nativeChunk.size * BYTES_PER_SAMPLE)
            val decBuf = ShortArray((decimator?.maxOutputs(nativeChunk.size) ?: nativeChunk.size))
            val out = ShortArray(frameSamples + decBuf.size)
            var outLen = 0
            var sequence = 0L
            try {
                while (isActive) {
                    val bytes = record.read(readBytes, 0, readBytes.size)
                    if (bytes <= 0) {
                        Log.w(TAG, "Audio read returned $bytes; stopping")
                        break
                    }
                    val n = bytes / BYTES_PER_SAMPLE
                    bytesToShortsLe(readBytes, n, nativeChunk)
                    val m = if (decimator != null) {
                        decimator.process(nativeChunk, n, decBuf, 0)
                    } else {
                        System.arraycopy(nativeChunk, 0, decBuf, 0, n); n
                    }
                    System.arraycopy(decBuf, 0, out, outLen, m)
                    outLen += m
                    while (outLen >= frameSamples) {
                        val pcm = ByteArray(frameBytes)
                        shortsToBytesLe(out, frameSamples, pcm)
                        if (!_frames.tryEmit(CapturedFrame(sequence++, clock(), sampleRateHz, pcm))) {
                            _droppedFrames.value = _droppedFrames.value + 1
                        }
                        outLen -= frameSamples
                        if (outLen > 0) System.arraycopy(out, frameSamples, out, 0, outLen)
                    }
                }
            } catch (t: Throwable) {
                Log.e(TAG, "Capture loop error", t)
            } finally {
                _isActive.value = false
            }
        }
    }

    private fun recordBufferBytesFor(rate: Int): Int {
        val minBufferBytes = AudioRecord.getMinBufferSize(
            rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
        )
        val oneSecBytes = rate * BYTES_PER_SAMPLE
        return maxOf(minBufferBytes * 2, oneSecBytes * 2)
    }

    private fun bytesToShortsLe(src: ByteArray, n: Int, dst: ShortArray) {
        var b = 0
        for (i in 0 until n) {
            dst[i] = ((src[b].toInt() and 0xFF) or (src[b + 1].toInt() shl 8)).toShort()
            b += 2
        }
    }

    private fun shortsToBytesLe(src: ShortArray, n: Int, dst: ByteArray) {
        var b = 0
        for (i in 0 until n) {
            val s = src[i].toInt()
            dst[b] = (s and 0xFF).toByte()
            dst[b + 1] = ((s shr 8) and 0xFF).toByte()
            b += 2
        }
    }

    fun stop() {
        captureJob?.cancel()
        captureJob = null
        audioRecord?.runCatching {
            if (state == AudioRecord.STATE_INITIALIZED) stop()
            release()
        }
        audioRecord = null
        _isActive.value = false
    }

    /**
     * Open the mic, preferring UNPROCESSED (raw — no AGC/noise-suppression, which
     * on Samsung ducks level and can make a sustained drone tone read as voice),
     * falling back to MIC if the device/source can't initialize it. Logs the
     * source actually used so it's verifiable on-device.
     */
    private fun openAudioRecord(rate: Int, bufferBytes: Int): AudioRecord? {
        val sources = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N)
            listOf(MediaRecorder.AudioSource.UNPROCESSED, MediaRecorder.AudioSource.MIC)
        else
            listOf(MediaRecorder.AudioSource.MIC)
        for (src in sources) {
            try {
                val r = AudioRecord(
                    src, rate, AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT, bufferBytes
                )
                if (r.state == AudioRecord.STATE_INITIALIZED) {
                    val name = if (src == MediaRecorder.AudioSource.UNPROCESSED) "UNPROCESSED" else "MIC"
                    Log.i(TAG, "AudioRecord opened: source=$name rate=${rate}Hz (raw=${src == MediaRecorder.AudioSource.UNPROCESSED})")
                    return r
                }
                r.release()
            } catch (e: Exception) {
                Log.w(TAG, "AudioRecord source=$src rate=${rate}Hz failed: ${e.message}")
            }
        }
        return null
    }

    companion object {
        private const val TAG = "AudioFrameProducer"
        private const val BYTES_PER_SAMPLE = 2
        // Mic native rate to capture at before in-app anti-alias decimation.
        private const val NATIVE_RATE_HZ = 48_000
        // Anti-alias low-pass cutoff (< the 8 kHz output Nyquist, steep transition).
        private const val ANTIALIAS_CUTOFF_HZ = 7_400.0
    }
}
