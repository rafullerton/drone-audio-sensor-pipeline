package com.stillhouse.sensor

import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith

/**
 * On-device proof that the REAL GANON stack runs on Android: starts the app's
 * embedded CPython (Chaquopy), loads ganon-v4 + the numpy gate via ganon_bridge,
 * and scores two clips — 8 s of silence (must NOT fire) and a bundled Shaw
 * known-positive that scored prob_tp≈0.897 on desktop (must fire). A pass means
 * numpy/scipy/scikit-image loaded on Android AND the matcher+gate reproduce the
 * cloud decision on real hardware.
 */
@RunWith(AndroidJUnit4::class)
class GanonOnDeviceTest {

    @Test
    fun realGanonLoadsAndScoresKnownPositive() {
        val targetCtx = InstrumentationRegistry.getInstrumentation().targetContext
        if (!Python.isStarted()) Python.start(AndroidPlatform(targetCtx))
        val bridge = Python.getInstance().getModule("ganon_bridge")

        val status = bridge.callAttr("init").toString()
        android.util.Log.i(TAG, "ganon_bridge.init -> $status")

        val sr = 8000
        val silence = ByteArray(sr * 2 * 8)            // 8 s of zeros, int16 LE
        val positive = InstrumentationRegistry.getInstrumentation().context
            .assets.open("known_positive.pcm16").use { it.readBytes() }

        val sil = bridge.callAttr("score", silence, sr).asList().map { it.toDouble() }
        val pos = bridge.callAttr("score", positive, sr).asList().map { it.toDouble() }
        android.util.Log.i(TAG, "silence=$sil  positive=$pos  [fired,corr,prob_tp,n]")

        assertTrue("silence must not fire, got $sil", sil[0] < 0.5)
        assertTrue("known positive must fire on-device, got $pos", pos[0] >= 0.5)
        // desktop reference prob_tp≈0.897; allow drift from the older on-device
        // numpy/scipy/skimage but flag it loudly in logcat above.
        assertTrue("prob_tp should be high for a known drone, got ${pos[2]}", pos[2] >= 0.6)
    }

    companion object { private const val TAG = "GanonOnDeviceTest" }
}
