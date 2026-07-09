// Root build file. Plugin versions match phone/ so the shared/ported Kotlin
// compiles identically under the same AGP/Kotlin toolchain.
plugins {
    id("com.android.application") version "8.2.2" apply false
    id("org.jetbrains.kotlin.android") version "1.9.22" apply false
}
