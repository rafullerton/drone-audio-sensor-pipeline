import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")   // embeds CPython to run the REAL GANON on-device (edge/both modes)
}

val signingBundleDir = (project.findProperty("signingBundleDir") as String?)
    ?.let { rootProject.file(it) }
val signingPropertiesFile = rootProject.file("keystore.properties")
val debugSigningRequested = project.hasProperty("debugSign")
val releaseSigningConfigured = signingBundleDir != null || signingPropertiesFile.exists()

android {
    namespace = "com.dronesensor.app"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.dronesensor.app"
        minSdk = 28
        targetSdk = 34
        // Version scheme (from Bonded 4.0 — the unified edge app): versionName
        // carries the human major.minor ("Bonded <maj>.<min>"); versionCode is a
        // monotonic integer encoding it as major*10000 + minor*100 + patch. So
        // 4.0 -> 40000, 4.1 -> 40100, 5.0 -> 50000. Must exceed the old flat line
        // (Gen 3.52 = 52) so in-place OTA still sees this as newer.
        // 4.2: opt-in USB-audio external mic (TYPE_USB_DEVICE via prefer_usb_mic).
        // 4.3: enrollment now self-reports model + app_version (+ MDM label) so a
        //      phone is identifiable in the admin Pending queue before approval.
        // 4.4: IMU status in SoH (resting orientation/tilt, handled-now, and a
        //      hardware significant-motion count for disturbances BETWEEN heartbeats)
        //      + `monitor_type` on the enrollment handshake so Pending names the app.
        // 4.5: IMU + 50 Hz magnetometer, same collection as Gauger but delivered on
        //      the DATA cadence (5 s audio-burst period) instead of the 60 s SoH
        //      heartbeat. IMU moved out of SoH into the mag frame manifest.
        versionCode = 40500
        versionName = "Bonded 4.5"

        // Provisioning defaults, baked at build time. See gradle.properties.
        val pDpsIdScope    = (project.findProperty("dpsIdScope") as String?) ?: ""
        val pDpsGlobal     = (project.findProperty("dpsGlobalEndpoint") as String?) ?: "global.azure-devices-provisioning.us"
        val pDpsKey        = (project.findProperty("dpsSymmetricKey") as String?) ?: ""
        val pHubConn       = (project.findProperty("iotHubConnectionString") as String?) ?: ""
        val pIngestUrl     = (project.findProperty("ingestUrl") as String?) ?: ""
        val pIngestToken   = (project.findProperty("ingestToken") as String?) ?: ""
        val pOrigin        = (project.findProperty("origin") as String?) ?: "device"

        buildConfigField("String", "DEFAULT_DPS_ID_SCOPE", "\"$pDpsIdScope\"")
        buildConfigField("String", "DEFAULT_DPS_GLOBAL_ENDPOINT", "\"$pDpsGlobal\"")
        buildConfigField("String", "DEFAULT_DPS_SYMMETRIC_KEY", "\"$pDpsKey\"")
        buildConfigField("String", "DEFAULT_IOT_HUB_CONNECTION_STRING", "\"$pHubConn\"")
        buildConfigField("String", "DEFAULT_INGEST_URL", "\"$pIngestUrl\"")
        buildConfigField("String", "DEFAULT_INGEST_TOKEN", "\"$pIngestToken\"")
        buildConfigField("String", "DEFAULT_ORIGIN", "\"$pOrigin\"")
        // WHICH software is running, in the same `monitorType` vocabulary the SoH
        // uses. Sent on the enrollment handshake so the admin Pending queue can name
        // the app instead of inferring it from the version string. Per-app constant:
        // identity/EnrollmentProvisioner.kt is shared VERBATIM with Gauger (which
        // sets "gauger") via gauger/tools/port_shared.sh.
        buildConfigField("String", "MONITOR_TYPE", "\"bonded\"")

        // arm64-only for the Samsung fleet (all field phones are arm64-v8a). This
        // is what Chaquopy bundles CPython + numpy/scipy/scikit-image for, and
        // dropping x86_64 roughly halves the fat APK (~164MB -> ~80MB) so the OTA
        // payload stays sane over cellular. Add x86_64 back only if an emulator
        // (connectedAndroidTest) build is needed, or an ABI split if a 32-bit unit
        // ever appears.
        ndk { abiFilters += listOf("arm64-v8a") }
    }

    buildFeatures {
        buildConfig = true
        viewBinding = true
    }

    // Release signing. The Key Vault build scripts pass a private temporary
    // directory containing the JKS and one file per credential; no password is
    // placed on the Gradle command line or in the environment. The old gitignored
    // keystore.properties path remains as a local fallback. If neither source is
    // available, release packaging fails closed while debug builds still work.
    signingConfigs {
        require(!(signingBundleDir != null && debugSigningRequested)) {
            "signingBundleDir and debugSign are mutually exclusive"
        }

        if (signingBundleDir != null) {
            val store = signingBundleDir.resolve("keystore.jks")
            val storePasswordFile = signingBundleDir.resolve("store-password")
            val aliasFile = signingBundleDir.resolve("key-alias")
            val keyPasswordFile = signingBundleDir.resolve("key-password")
            val required = listOf(store, storePasswordFile, aliasFile, keyPasswordFile)
            require(required.all { it.isFile }) {
                "signingBundleDir is missing one or more required signing files"
            }
            create("release") {
                storeFile = store
                storePassword = storePasswordFile.readText()
                keyAlias = aliasFile.readText()
                keyPassword = keyPasswordFile.readText()
            }
        } else if (signingPropertiesFile.exists()) {
            val ks = Properties().apply { signingPropertiesFile.inputStream().use { load(it) } }
            create("release") {
                storeFile = rootProject.file(ks.getProperty("storeFile"))
                storePassword = ks.getProperty("storePassword")
                keyAlias = ks.getProperty("keyAlias")
                keyPassword = ks.getProperty("keyPassword")
            }
        }
    }

    flavorDimensions += "distribution"
    productFlavors {
        // standard: existing USB/ADB provisioning path (debug-key lineage,
        // R8-obfuscated release). Build through tools/build_apks.sh so the key is
        // retrieved from Key Vault.
        create("standard") {
            dimension = "distribution"
        }
        // knox: Knox Mobile Enrollment deployment build — release-signed. Own the
        // com.dronesensor.* namespace (matches the standard flavor); the label is
        // openly "Bonded" now, so the old innocuous com.connectivity.agent id
        // bought nothing and no Knox unit was ever enrolled on it (fleet is
        // USB/standard, com.dronesensor.app).
        // Build through tools/build_apks.sh so the release key comes from Key Vault.
        create("knox") {
            dimension = "distribution"
            // Default id is com.dronesensor.agent. Override with -PknoxAppId= to
            // build for a legacy-package Knox unit (the one XCover7 enrolled on
            // com.connectivity.agent) so an in-place update isn't blocked by a
            // package-name change ("Package to be updated is different").
            applicationId = (project.findProperty("knoxAppId") as String?) ?: "com.dronesensor.agent"
            // Version inherits defaultConfig (single source of truth) so the Knox
            // lane never drifts from the standard/OTA track again. (Previously
            // pinned to a stale 48 while the default advanced 44→45→46.)
        }
    }

    buildTypes {
        release {
            // Hardened production build: not debuggable, R8 obfuscate + shrink,
            // and sign through the selected Key Vault lineage. On-device
            // validation remains necessary because reflection-heavy code can be
            // affected by R8 (see proguard-rules.pro keeps).
            isDebuggable = false
            isMinifyEnabled = true
            isShrinkResources = true
            // tools/build_apks.sh supplies the appropriate Key Vault key through
            // the release signing config. -PdebugSign remains only as a legacy
            // local-build escape hatch and is rejected by the Key Vault runner.
            signingConfig = if (debugSigningRequested)
                signingConfigs.getByName("debug")
            else
                signingConfigs.findByName("release")
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    sourceSets {
        getByName("main") {
            java.srcDirs("src/main/kotlin")
        }
    }

    packaging {
        resources {
            excludes += setOf(
                "META-INF/INDEX.LIST",
                "META-INF/io.netty.versions.properties",
                "META-INF/DEPENDENCIES",
                "META-INF/*.kotlin_module",
            )
        }
    }
}

// ---- Chaquopy: the REAL GANON matcher runs in embedded CPython (edge/both) ----
// The ganon-v4 package is staged into src/main/python/ganon_pkg by
// tools/stage_ganon.sh (gitignored, proprietary). Only the MATCHER needs Python —
// numpy/scipy/scikit-image (scipy.signal.spectrogram, skimage.feature.match_template).
// We DELIBERATELY do NOT install scikit-learn/joblib/onnxruntime: the TP/FP gate
// ships as a pure-numpy RandomForest evaluator (ganon_gate_np.py + gate_rf.npz),
// bit-identical to sklearn end-to-end.
//
// Python 3.10: the only version Chaquopy has scipy 1.8.1 + scikit-image 0.18.3 +
// numpy wheels for across arm64, AND new enough for ganon-v4's `X | None` hints.
// scipy 1.8.1 pins numpy<1.25 -> numpy 1.23.3.
chaquopy {
    defaultConfig {
        version = "3.10"
        buildPython("python3.10")
        pip {
            install("numpy==1.23.3")
            install("scipy==1.8.1")
            install("scikit-image==0.18.3")
        }
    }
}

// AGP otherwise permits an unsigned artifact named "release" when no signing
// config exists. Force the final packaging task to execute and fail explicitly.
tasks.configureEach {
    if (name.startsWith("package") && name.endsWith("Release") &&
        !debugSigningRequested && !releaseSigningConfigured) {
        outputs.upToDateWhen { false }
        doFirst {
            throw GradleException(
                "Release APKs require phone/tools/build_apks.sh or an explicit legacy signing source"
            )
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

    // Keystore-backed encrypted storage for device secrets (token, IoT conn string).
    implementation("androidx.security:security-crypto:1.1.0-alpha06")

    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")

    // Management plane — Azure IoT Hub device + DPS provisioning.
    implementation("com.microsoft.azure.sdk.iot:iot-device-client:2.4.0")
    implementation("com.microsoft.azure.sdk.iot.provisioning:provisioning-device-client:2.1.1")
    implementation("com.microsoft.azure.sdk.iot.provisioning.security:security-provider:2.0.1")

    // Data plane uplink + OTA download.
    implementation("com.squareup.okhttp3:okhttp:4.12.0")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.8.1")
    // Parse the shared device-signing test vectors in plain JVM unit tests
    // (Android's bundled org.json isn't available off-device).
    testImplementation("org.json:json:20240303")
}
