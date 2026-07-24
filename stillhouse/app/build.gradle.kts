import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")   // embeds CPython to run the REAL GANON on-device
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
        versionCode = 12
        versionName = "SH 1.12"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"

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

        // arm64 for the fleet (S8/new) + x86_64 for the emulator. These are the
        // ABIs Chaquopy has cp310 wheels for across numpy/scipy/scikit-image.
        ndk { abiFilters += listOf("arm64-v8a", "x86_64") }
        externalNativeBuild { cmake { cppFlags += "-std=c++17"; arguments += "-DANDROID_STL=c++_shared" } }
    }

    externalNativeBuild { cmake { path = file("src/main/cpp/CMakeLists.txt"); version = "3.22.1" } }

    buildFeatures { buildConfig = true; viewBinding = true }

    // Two distributions (mirror phone/): USB/ADB provisioning vs Knox MDM.
    //   standard -> assembleStandardRelease  (USB kit; debug-signable with -PdebugSign)
    //   knox     -> assembleKnoxRelease       (Knox Mobile Enrollment; distinct
    //               applicationId com.stillhouse.agent, label "Stillhouse")
    flavorDimensions += "distribution"
    productFlavors {
        create("standard") { dimension = "distribution" }
        create("knox") {
            dimension = "distribution"
            // Own the com.stillhouse.* namespace (matches the standard flavor).
            // The label is openly "Stillhouse" now, so the old innocuous
            // com.connectivity.agent id bought nothing; no Knox unit was ever
            // enrolled on it (Stillhouse fleet is USB/standard).
            applicationId = "com.stillhouse.agent"
        }
    }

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
    sourceSets {
        getByName("main") { java.srcDirs("src/main/kotlin") }
        getByName("androidTest") { java.srcDirs("src/androidTest/kotlin") }
    }
    packaging { resources { excludes += setOf("META-INF/*.kotlin_module", "META-INF/DEPENDENCIES") } }
}

// ---- Chaquopy: the REAL GANON v6p matcher runs in embedded CPython ----
// The ganon-v4 package is staged into src/main/python by tools/stage_ganon.sh
// (gitignored, proprietary). Only the MATCHER needs Python — numpy/scipy/
// scikit-image (scipy.signal.spectrogram, skimage.feature.match_template). We
// DELIBERATELY do NOT install scikit-learn or joblib: Chaquopy has neither the
// sklearn 1.8.0 the .joblib gate is pickled with (it caps at 1.3.2) nor
// onnxruntime. The gate ships as a pure-numpy RandomForest evaluator
// (ganon_gate_np.py + gate_rf.npz), bit-identical to sklearn end-to-end
// (max |dP(TP)|=0 over the Shaw fixtures).
//
// Python 3.10: the only version Chaquopy has scipy 1.8.1 + scikit-image 0.18.3 +
// numpy for across arm64/x86_64, AND new enough for ganon-v4's `X | None`
// annotations. Versions unpinned so Chaquopy resolves its inter-compatible set
// (scipy 1.8.1 pins numpy<1.25 -> numpy 1.23.3).
// FINAL BUILD-TIME GATE: re-run the fixture matcher parity on this older stack —
// match_template + spectrogram are stable APIs so low risk, but confirm.
chaquopy {
    defaultConfig {
        version = "3.10"
        buildPython("python3.10")
        pip {
            // Pin the mutually-consistent cp310 set Chaquopy has: scipy 1.8.1
            // requires numpy<1.25, so pin numpy 1.23.3 (else the resolver pulls
            // numpy 1.26.2 and warns of an ABI mismatch). scikit-image 0.18.3 is
            // the ceiling and is happy with numpy 1.23.
            install("numpy==1.23.3")
            install("scipy==1.8.1")
            install("scikit-image==0.18.3")
        }
    }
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

    // On-device instrumentation (GanonOnDeviceTest): real GANON on an emulator.
    androidTestImplementation("androidx.test.ext:junit:1.1.5")
    androidTestImplementation("androidx.test:runner:1.5.2")
}
