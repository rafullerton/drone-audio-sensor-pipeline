// Root build file. Plugin versions match phone/ + stillhouse/ so the shared/
// ported Kotlin compiles identically under the same AGP/Kotlin toolchain. Gauger
// deliberately does NOT apply Chaquopy — it runs no Python and embeds no CPython.
plugins {
    id("com.android.application") version "8.2.2" apply false
    id("org.jetbrains.kotlin.android") version "1.9.22" apply false
}
