// Specter template matcher — native interface.
//
// This is the on-device port of the GANON v6p correlation stage that the cloud
// Specter validator runs (jwehlen-cell/ganon-v4, staged as validator/ganon_v4_pkg).
// It computes, for an input PCM window, the best template correlation peak and
// the features the TP/FP gate needs. The RandomForest/HGB gate itself runs in
// Kotlin (onnxruntime); this returns the correlation + feature vector for it.
//
// PORT STATUS: specter_matcher.cpp currently ships a PLACEHOLDER (harmonic
// autocorrelation) so the whole app pipeline runs end to end. Replacing the body
// with the real STFT + Hz-aligned template cross-correlation is Phase 1 (the G8
// spike): it must reproduce the frozen fixtures in
// data/examples/shaw_known_positives_2026-06-19 + quiet_room_patrick_2026-06-12
// within tolerance before it ships.
#pragma once
#include <cstdint>
#include <vector>

namespace specter {

struct MatchResult {
    bool   peak_found;      // a correlation peak survived the duration/band gates
    float  correlation;     // best peak correlation [0,1]
    float  freq_band_hz;    // dominant matched harmonic band centre
    float  peak_duration_s; // sustained length of the matched peak
    // Feature vector handed to the ONNX TP/FP gate (order fixed by the export).
    std::vector<float> features;
};

// Load the template bank (.npz converted to a flat float layout at build time,
// baked into assets). Called once. Returns false if the bank can't be parsed.
bool load_templates(const uint8_t* bank_data, size_t bank_len);

// Score one window of PCM16 mono at sample_rate. GANON resamples to 8 kHz
// internally, matching the cloud path, so 16 kHz input is accepted.
MatchResult score(const int16_t* pcm, size_t n, int sample_rate);

}  // namespace specter
