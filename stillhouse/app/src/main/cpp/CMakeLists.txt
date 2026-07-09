cmake_minimum_required(VERSION 3.22.1)
project(specter)

# The Specter detector's hot loop (STFT + template cross-correlation) is native
# so it can hold the 8.2 s window / 4.1 s hop budget on the G8's 2017 SoC — a
# pure-Kotlin/JVM port would miss the deadline under thermal throttle (see
# stillhouse/README "G8 feasibility"). The TP/FP gate runs in Kotlin via
# onnxruntime-android; only the matcher is here.
add_library(specter SHARED
    specter_jni.cpp
    specter_matcher.cpp)

find_library(log-lib log)
target_link_libraries(specter ${log-lib})
target_compile_options(specter PRIVATE -O3 -ffast-math)
