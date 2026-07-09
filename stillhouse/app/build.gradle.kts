import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.stillhouse.sensor"
    compileSdk = 34

    defaultConfig {
        // DISTINCT applicationId — Stillhouse and Bonded can co-exist / never OTA
        // over each other. Own version lineage: "SH <major>.<versionCode>".
        applicationId = "com.stillhouse.sensor"
        minSdk = 28
        targetSdk = 34
        versionCode = 1
        versionName = "SH 1.0"

        // Provisioning baked at build time (gradle -P). Only the ingest URL is
        // needed; site + device id are assigned server-side at enrollment. See
        // phone/README — same enrollment contract.
        val pIngestUrl   = (project.findProperty("ingestUrl") as String?) ?: ""
        val pIngestToken = (project.findProperty("ingestToken") as String?) ?: ""
        val pOrigin      = (project.findProperty("origin") as String?) ?: "device"
        buildConfigField("String", "DEFAULT_INGEST_URL", "\"$pIngestUrl\"")
        buildConfigField("String", "DEFAULT_INGEST_TOKEN", "\"$pIngestToken\"")
        buildConfigField("String", "DEFAULT_ORIGIN", "\"$pOrigin\"")
        // IoT fields kept only because the ported AppConfig references them; Stillhouse
        // never uses IoT (management is the signed HTTPS plane).
        buildConfigField("String", "DEFAULT_DPS_ID_SCOPE", "\"\"")
        buildConfigField("String", "DEFAULT_DPS_GLOBAL_ENDPOINT", "\"\"")
        buildConfigField("String", "DEFAULT_DPS_SYMMETRIC_KEY", "\"\"")
        buildConfigField("String", "DEFAULT_IOT_HUB_CONNECTION_STRING", "\"\"")

        // Native detector: build for the G8 (arm64/armv7) fleet + x86_64 emulator.
        ndk { abiFilters += listOf("arm64-v8a", "armeabi-v7a", "x86_64") }
        externalNativeBuild { cmake { cppFlags += "-std=c++17"; arguments += "-DANDROID_STL=c++_shared" } }
    }

    externalNativeBuild { cmake { path = file("src/main/cpp/CMakeLists.txt"); version = "3.22.1" } }

    buildFeatures { buildConfig = true; viewBinding = true }

    signingConfigs {
        val propsFile = rootProject.file("keystore.properties")
        if (propsFile.exists()) {
            val ks = Properties().apply { propsFile.inputStream().use { load(it) } }
            create("release") {
                storeFile = rootProject.file(ks.getProperty("storeFile"))
                storePassword = ks.getProperty("storePassword")
                keyAlias = ks.getProperty("keyAlias")
                keyPassword = ks.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            isDebuggable = false
            isMinifyEnabled = true
            isShrinkResources = true
            // Same interim as kit_rel: -PdebugSign signs the R8 build with the
            // shared debug key so any dev can build/load without the release HSM.
            signingConfig = if (project.hasProperty("debugSign"))
                signingConfigs.getByName("debug")
            else
                signingConfigs.findByName("release")
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
    sourceSets { getByName("main") { java.srcDirs("src/main/kotlin") } }
    packaging { resources { excludes += setOf("META-INF/*.kotlin_module", "META-INF/DEPENDENCIES") } }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.constraintlayout:constraintlayout:2.1.4")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.4")
    implementation("androidx.lifecycle:lifecycle-service:2.8.4")
    implementation("com.google.android.material:material:1.12.0")
    // Keystore-backed encrypted storage for device secrets + the encrypted audio spool.
    implementation("androidx.security:security-crypto:1.1.0-alpha06")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")
    // Data plane uplink + OTA download (same as Bonded).
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    // On-device TP/FP gate inference (GANON cascade models exported to ONNX).
    implementation("com.microsoft.onnxruntime:onnxruntime-android:1.17.1")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.8.1")
    testImplementation("org.json:json:20240303")
}
