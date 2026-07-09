// Stillhouse — edge-detection acoustic sensor (a NEW app, sibling to phone/).
// Standalone Gradle project so it builds independently of the Bonded app and
// can never overwrite it (separate applicationId, separate OTA lineage).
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
rootProject.name = "stillhouse"
include(":app")
