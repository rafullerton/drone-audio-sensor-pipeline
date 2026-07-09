// JNI bridge: com.stillhouse.sensor.detect.SpecterNative <-> specter::score.
#include <jni.h>
#include <vector>
#include "specter_matcher.h"

extern "C" {

JNIEXPORT jboolean JNICALL
Java_com_stillhouse_sensor_detect_SpecterNative_nativeLoadTemplates(
        JNIEnv* env, jobject, jbyteArray bank) {
    jsize len = env->GetArrayLength(bank);
    std::vector<uint8_t> buf(len);
    env->GetByteArrayRegion(bank, 0, len, reinterpret_cast<jbyte*>(buf.data()));
    return specter::load_templates(buf.data(), buf.size()) ? JNI_TRUE : JNI_FALSE;
}

// Returns a float[] : [peakFound(0/1), correlation, freqBandHz, peakDurationS, nFeatures, features...].
JNIEXPORT jfloatArray JNICALL
Java_com_stillhouse_sensor_detect_SpecterNative_nativeScore(
        JNIEnv* env, jobject, jshortArray pcm, jint sampleRate) {
    jsize n = env->GetArrayLength(pcm);
    std::vector<int16_t> buf(n);
    env->GetShortArrayRegion(pcm, 0, n, buf.data());

    specter::MatchResult m = specter::score(buf.data(), buf.size(), sampleRate);

    jsize out_n = 5 + static_cast<jsize>(m.features.size());
    std::vector<float> out(out_n);
    out[0] = m.peak_found ? 1.0f : 0.0f;
    out[1] = m.correlation;
    out[2] = m.freq_band_hz;
    out[3] = m.peak_duration_s;
    out[4] = static_cast<float>(m.features.size());
    for (size_t i = 0; i < m.features.size(); ++i) out[5 + i] = m.features[i];

    jfloatArray result = env->NewFloatArray(out_n);
    env->SetFloatArrayRegion(result, 0, out_n, out.data());
    return result;
}

}  // extern "C"
