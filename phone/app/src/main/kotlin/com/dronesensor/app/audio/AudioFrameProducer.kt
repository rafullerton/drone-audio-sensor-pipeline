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

        val minBufferBytes = AudioRecord.getMinBufferSize(
            sampleRateHz,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        )
        if (minBufferBytes <= 0) {
            Log.e(TAG, "Invalid AudioRecord min buffer size: $minBufferBytes")
            return
        }

        // Record buffer holds at least ~1 s and 2x a burst so we never overrun.
        val oneSecBytes = sampleRateHz * BYTES_PER_SAMPLE
        val recordBufferBytes = maxOf(minBufferBytes * 2, oneSecBytes * 2)

        val record = openAudioRecord(recordBufferBytes)
        if (record == null) {
            Log.e(TAG, "AudioRecord failed to initialize on any audio source")
            return
        }

        audioRecord = record
        record.startRecording()
        _isActive.value = true

        captureJob = scope.launch {
            val buffer = ByteArray(frameBytes)
            var sequence = 0L
            try {
                while (isActive) {
                    val captured = readExact(record, buffer)
                    if (!captured) {
                        Log.w(TAG, "Audio read returned short or error; stopping")
                        break
                    }
                    val frame = CapturedFrame(
                        sequenceNumber = sequence++,
                        captureTimestampMs = clock(),
                        sampleRateHz = sampleRateHz,
                        pcm16Mono = buffer.copyOf()
                    )
                    val accepted = _frames.tryEmit(frame)
                    if (!accepted) {
                        _droppedFrames.value = _droppedFrames.value + 1
                    }
                }
            } catch (t: Throwable) {
                Log.e(TAG, "Capture loop error", t)
            } finally {
                _isActive.value = false
            }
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
    private fun openAudioRecord(bufferBytes: Int): AudioRecord? {
        val sources = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N)
            listOf(MediaRecorder.AudioSource.UNPROCESSED, MediaRecorder.AudioSource.MIC)
        else
            listOf(MediaRecorder.AudioSource.MIC)
        for (src in sources) {
            try {
                val r = AudioRecord(
                    src, sampleRateHz, AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT, bufferBytes
                )
                if (r.state == AudioRecord.STATE_INITIALIZED) {
                    val name = if (src == MediaRecorder.AudioSource.UNPROCESSED) "UNPROCESSED" else "MIC"
                    Log.i(TAG, "AudioRecord opened: source=$name (raw=${src == MediaRecorder.AudioSource.UNPROCESSED})")
                    return r
                }
                r.release()
            } catch (e: Exception) {
                Log.w(TAG, "AudioRecord source=$src failed: ${e.message}")
            }
        }
        return null
    }

    private fun readExact(record: AudioRecord, buffer: ByteArray): Boolean {
        var offset = 0
        while (offset < buffer.size) {
            val read = record.read(buffer, offset, buffer.size - offset)
            if (read <= 0) return false
            offset += read
        }
        return true
    }

    companion object {
        private const val TAG = "AudioFrameProducer"
        private const val BYTES_PER_SAMPLE = 2
    }
}
