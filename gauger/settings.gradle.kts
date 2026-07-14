// Gauger — passive device-health monitor (a NEW app, sibling to phone/ and
// stillhouse/). Standalone Gradle project so it builds independently and can
// never overwrite the others (separate applicationId, separate OTA lineage).
// Runs LIGHT by design: no microphone, no detection, no embedded Python — it
// only reports rich State-of-Health, so it can never be the cause of overheating.
pluginManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.PREFER_SETTINGS)
    repositories {
        google()
        mavenCentral()
    }
}
rootProject.name = "gauger"
include(":app")
