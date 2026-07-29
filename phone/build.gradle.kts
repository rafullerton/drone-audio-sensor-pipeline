plugins {
    id("com.android.application") version "8.5.2" apply false
    id("org.jetbrains.kotlin.android") version "1.9.24" apply false
    // Embeds CPython to run the REAL GANON on-device (edge/both capture modes).
    // 16.1.0 supports AGP 8.1–8.13 → covers this project's AGP 8.5.2.
    id("com.chaquo.python") version "16.1.0" apply false
}
