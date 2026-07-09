// GENERATED COPY of phone/.../stream/FlacEncoder.kt — edit the Bonded original + re-run
// stillhouse/tools/port_shared.sh. Do not hand-edit this file.
package com.stillhouse.sensor.stream

import android.media.MediaCodec
import android.media.MediaFormat
import android.util.Log
import java.nio.ByteBuffer
import kotlin.math.min

/**
 * Lossless PCM16 -> FLAC encoder for a 5-second audio burst.
 *
 * The ingest endpoint (and downstream Redis consumers) accept both raw PCM16
 * (codec="") and FLAC (codec="flac"), so this gracefully degrades to
 * passthrough when MediaCodec's FLAC encoder isn't available:
 *   - encode() on an unsupported device returns the input with codec=""
 *   - encode() on a supported device returns FLAC bytes with codec="flac"
 *
 * The MediaCodec FLAC encoder has shipped in AOSP since API 21 and is present
 * on most OEM firmwares from Android 7 on (including the Samsung Galaxy S8
 * production hardware). Devices that lack it fall through to the safe (pcm16,
 * "") path and stream uncompressed — no bursts are lost.
 */
class FlacEncoder(private val sampleRateHz: Int) {

    val supported: Boolean by lazy {
        try {
            MediaCodec.createEncoderByType(MIME_FLAC).also { it.release() }
            true
        } catch (e: Exception) {
            Log.w(TAG, "FLAC encoder not available on this device: $e")
            false
        }
    }

    /**
     * Encode raw PCM16 little-endian mono bytes to FLAC. Returns (payloadBytes,
     * codecName). Falls back to (pcm16, "") on any error so a burst is never
     * dropped just because compression failed.
     */
    fun encode(pcm16: ByteArray): Pair<ByteArray, String> {
        if (!supported) return pcm16 to ""
        return try {
            encodeViaMediaCodec(pcm16) to CODEC_FLAC
        } catch (e: Exception) {
            Log.w(TAG, "FLAC encode failed; falling back to raw PCM16: $e")
            pcm16 to ""
        }
    }

    private fun encodeViaMediaCodec(pcm16: ByteArray): ByteArray {
        val codec = MediaCodec.createEncoderByType(MIME_FLAC)
        val format = MediaFormat.createAudioFormat(MIME_FLAC, sampleRateHz, 1)
        format.setInteger(MediaFormat.KEY_FLAC_COMPRESSION_LEVEL, 5)
        codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        codec.start()

        val output = java.io.ByteArrayOutputStream(pcm16.size)
        val bufInfo = MediaCodec.BufferInfo()
        var inputOffset = 0
        var sawEndOfInput = false
        var sawEndOfOutput = false

        while (!sawEndOfOutput) {
            if (!sawEndOfInput) {
                val inputIndex = codec.dequeueInputBuffer(DEQUEUE_TIMEOUT_US)
                if (inputIndex >= 0) {
                    val inputBuffer: ByteBuffer = codec.getInputBuffer(inputIndex)!!
                    inputBuffer.clear()
                    val remaining = pcm16.size - inputOffset
                    if (remaining <= 0) {
                        codec.queueInputBuffer(
                            inputIndex, 0, 0,
                            presentationTimestampUs(inputOffset),
                            MediaCodec.BUFFER_FLAG_END_OF_STREAM,
                        )
                        sawEndOfInput = true
                    } else {
                        val chunk = min(remaining, inputBuffer.capacity())
                        inputBuffer.put(pcm16, inputOffset, chunk)
                        codec.queueInputBuffer(
                            inputIndex, 0, chunk,
                            presentationTimestampUs(inputOffset), 0,
                        )
                        inputOffset += chunk
                    }
                }
            }
            val outputIndex = codec.dequeueOutputBuffer(bufInfo, DEQUEUE_TIMEOUT_US)
            if (outputIndex >= 0) {
                val outputBuffer = codec.getOutputBuffer(outputIndex)!!
                outputBuffer.position(bufInfo.offset)
                outputBuffer.limit(bufInfo.offset + bufInfo.size)
                val chunk = ByteArray(bufInfo.size)
                outputBuffer.get(chunk)
                output.write(chunk)
                codec.releaseOutputBuffer(outputIndex, false)
                if (bufInfo.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) {
                    sawEndOfOutput = true
                }
            }
        }
        codec.stop()
        codec.release()
        return output.toByteArray()
    }

    private fun presentationTimestampUs(byteOffset: Int): Long {
        val sampleIndex = byteOffset / 2L // 16-bit mono -> 2 bytes/sample
        return sampleIndex * 1_000_000L / sampleRateHz
    }

    companion object {
        private const val TAG = "FlacEncoder"
        private const val MIME_FLAC = "audio/flac"
        private const val DEQUEUE_TIMEOUT_US = 10_000L
        private const val CODEC_FLAC = "flac"
    }
}
