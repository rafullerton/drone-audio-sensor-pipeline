// Specter template matcher — PLACEHOLDER body (see specter_matcher.h PORT STATUS).
//
// The real port replaces score() with the GANON v6p pipeline: resample->8k,
// STFT, per-template Hz-aligned normalized cross-correlation, peak picking with
// the duration/band gates, then assemble the exact feature vector the exported
// ONNX TP/FP gate expects. Until then this returns a harmonicity-based proxy so
// the app's capture -> detect -> event -> uplink chain is exercisable end to end
// on real hardware. It is deliberately conservative (needs a sustained periodic
// tone) so it won't flood, but it is NOT drone-accurate — do not field it.
#include "specter_matcher.h"
#include <android/log.h>
#include <cmath>
#include <numeric>

#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, "specter", __VA_ARGS__)

namespace specter {

static bool g_loaded = false;

bool load_templates(const uint8_t*, size_t bank_len) {
    // Real port: parse the flattened template bank. Placeholder just notes size.
    g_loaded = true;
    LOGI("template bank loaded (placeholder), %zu bytes", bank_len);
    return true;
}

// Normalized autocorrelation peak in the drone blade-pass band (~50-400 Hz
// fundamental) as a stand-in "how periodic/tonal" score. Real GANON does Hz
// template matching; this only gates on periodicity + level.
MatchResult score(const int16_t* pcm, size_t n, int sample_rate) {
    MatchResult r{false, 0.0f, 0.0f, 0.0f, {}};
    if (n < static_cast<size_t>(sample_rate)) return r;  // need >= 1 s

    // Level gate first (mirror the cloud -50 dBFS floor idea).
    double sumsq = 0.0;
    for (size_t i = 0; i < n; ++i) { double s = pcm[i] / 32768.0; sumsq += s * s; }
    double rms = std::sqrt(sumsq / n);
    double dbfs = 20.0 * std::log10(rms + 1e-12);
    if (dbfs < -50.0) return r;

    // Autocorrelation over blade-pass lags.
    const int lag_lo = sample_rate / 400;   // 400 Hz
    const int lag_hi = sample_rate / 50;    // 50 Hz
    double e0 = sumsq;
    double best = 0.0; int best_lag = 0;
    for (int lag = lag_lo; lag <= lag_hi && (size_t)lag < n; ++lag) {
        double acc = 0.0;
        for (size_t i = 0; i + lag < n; ++i) acc += (pcm[i] / 32768.0) * (pcm[i + lag] / 32768.0);
        double norm = acc / (e0 + 1e-12);
        if (norm > best) { best = norm; best_lag = lag; }
    }
    r.correlation = static_cast<float>(std::max(0.0, std::min(1.0, best)));
    r.freq_band_hz = best_lag > 0 ? static_cast<float>(sample_rate) / best_lag : 0.0f;
    r.peak_duration_s = static_cast<float>(n) / sample_rate;  // placeholder
    r.peak_found = r.correlation >= 0.55f;                    // conservative
    // Minimal feature vector for the placeholder gate: [corr, dbfs, band].
    r.features = { r.correlation, static_cast<float>(dbfs), r.freq_band_hz };
    return r;
}

}  // namespace specter
