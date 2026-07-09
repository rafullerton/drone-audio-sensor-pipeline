package com.stillhouse.sensor.detect

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.Context
import java.io.Closeable
import java.nio.FloatBuffer

/**
 * The GANON TP/FP gate (RandomForest / HGB cascade) exported to ONNX and run on
 * the feature vector the native matcher emits. Convert the cloud model with
 * skl2onnx/onnxmltools (with `zipmap=False` so it returns raw probabilities), and
 * bake the .onnx into assets. Returns P(true-positive) for the input features.
 */
class TpFpGate private constructor(
    private val env: OrtEnvironment,
    private val session: OrtSession,
    private val inputName: String,
) : Closeable {

    fun probability(features: FloatArray): Float {
        val tensor = OnnxTensor.createTensor(
            env, FloatBuffer.wrap(features), longArrayOf(1, features.size.toLong())
        )
        tensor.use {
            session.run(mapOf(inputName to it)).use { res ->
                // skl2onnx probability output is the 2nd tensor (label, probabilities).
                val probs = res.get(res.size() - 1).value
                return when (probs) {
                    is Array<*> -> ((probs[0] as FloatArray).let { p -> if (p.size >= 2) p[1] else p[0] })
                    else -> 0f
                }
            }
        }
    }

    override fun close() { session.close() }

    companion object {
        fun fromAsset(context: Context, asset: String): TpFpGate {
            val bytes = context.assets.open(asset).use { it.readBytes() }
            val env = OrtEnvironment.getEnvironment()
            val session = env.createSession(bytes, OrtSession.SessionOptions())
            val inputName = session.inputNames.iterator().next()
            return TpFpGate(env, session, inputName)
        }
    }
}
