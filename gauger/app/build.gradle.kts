import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val signingBundleDir = (project.findProperty("signingBundleDir") as String?)
    ?.let { rootProject.file(it) }
val signingPropertiesFile = rootProject.file("keystore.properties")
val debugSigningRequested = project.hasProperty("debugSign")
val releaseSigningConfigured = signingBundleDir != null || signingPropertiesFile.exists()

android {
    namespace = "com.connectivity.monitor"
    compileSdk = 34

    defaultConfig {
        // DISTINCT applicationId — Gauger co-exists with Bonded/Stillhouse and
        // never OTAs over them. Own version lineage: "GG <major>.<versionCode>".
        // Deployed by Knox Mobile Enrollment (the applicationId the profile expects).
        applicationId = "com.connectivity.monitor"
        minSdk = 28
        targetSdk = 34
        // 1.21: IMU status in SoH (resting orientation/tilt, handled-right-now, and a
        //       hardware significant-motion count for disturbances BETWEEN heartbeats)
        //       + `monitor_type` on the enrollment handshake so Pending names the app.
        // 1.22: 50 Hz magnetometer — hardware-batched (FIFO-derived window so no
        //       samples are dropped), buffered in RAM, delivered once a minute as one
        //       gzipped int16 frame on /v1/mag. SoH idle cadence 5 min -> 1 min.
        // 1.23: those frames are now FLAC (planar mono int16) instead of gzip —
        //       ~30% smaller, bit-exact, reuses Bonded's proven MediaCodec encoder.
        // 1.24: write the true total_samples into the FLAC STREAMINFO. MediaCodec
        //       leaves it 0 ("unknown"), which makes libsndfile report 2^63-1 frames
        //       and FAIL every read — the archived file must open on its own.
        versionCode = 24
        versionName = "GG 1.24"

        // Provisioning baked at build time (gradle -P), same enrollment contract
        // as Bonded/Stillhouse: only the ingest URL is needed; site + device id
        // are assigned server-side at enrollment.
        // ⚠️ DEPLOYMENT BUILDS MUST PASS -PingestUrl. AppConfig.ingestUrl reads
        // saved prefs ELSE this baked DEFAULT_INGEST_URL — there is NO managed-config
        // path for the URL (Knox pushes only enrollment_otp). So a build WITHOUT
        // -PingestUrl has an EMPTY base URL: a fresh/re-flashed install has nowhere
        // to connect and hangs at "Connecting…" (an update-in-place survives on its
        // saved prefs, hiding the bug — that's exactly what stranded BENCH-002).
        val pIngestUrl   = (project.findProperty("ingestUrl") as String?) ?: ""
        val pIngestToken = (project.findProperty("ingestToken") as String?) ?: ""
        val pOrigin      = (project.findProperty("origin") as String?) ?: "device"
        buildConfigField("String", "DEFAULT_INGEST_URL", "\"$pIngestUrl\"")
        buildConfigField("String", "DEFAULT_INGEST_TOKEN", "\"$pIngestToken\"")
        buildConfigField("String", "DEFAULT_ORIGIN", "\"$pOrigin\"")
        // WHICH software is running — the same value GaugerHealth already puts in
        // every SoH as `monitorType`, now also sent on the enrollment handshake so
        // the Pending queue names the app instead of leaving the operator to infer
        // it from "GG 1.21". Read by the SHARED EnrollmentProvisioner (generated
        // from the Bonded original, which sets "bonded").
        buildConfigField("String", "MONITOR_TYPE", "\"gauger\"")
        // IoT fields kept only because the ported AppConfig references them; Gauger
        // never uses IoT (management is the signed HTTPS plane only).
        buildConfigField("String", "DEFAULT_DPS_ID_SCOPE", "\"\"")
        buildConfigField("String", "DEFAULT_DPS_GLOBAL_ENDPOINT", "\"\"")
        buildConfigField("String", "DEFAULT_DPS_SYMMETRIC_KEY", "\"\"")
        buildConfigField("String", "DEFAULT_IOT_HUB_CONNECTION_STRING", "\"\"")
    }

    buildFeatures { buildConfig = true; viewBinding = true }

    // Two distributions (mirror phone/ + stillhouse/): USB/ADB provisioning vs
    // Knox MDM. Same applicationId either way — Knox just release-signs.
    //   standard -> assembleStandardRelease  (USB kit; release-key lineage)
    //   knox     -> assembleKnoxRelease       (Knox Mobile Enrollment; release key)
    flavorDimensions += "distribution"
    productFlavors {
        create("standard") { dimension = "distribution" }
        create("knox") { dimension = "distribution" }
    }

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

    buildTypes {
        release {
            isDebuggable = false
            isMinifyEnabled = true
            isShrinkResources = true
            // tools/build_apks.sh supplies the release key from Key Vault for both
            // variants. -PdebugSign remains only as a legacy local-build escape
            // hatch and is rejected by the Key Vault runner.
            signingConfig = if (debugSigningRequested)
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

// AGP otherwise permits an unsigned artifact named "release" when no signing
// config exists. Force the final packaging task to execute and fail explicitly.
tasks.configureEach {
    if (name.startsWith("package") && name.endsWith("Release") &&
        !debugSigningRequested && !releaseSigningConfigured) {
        outputs.upToDateWhen { false }
        doFirst {
            throw GradleException(
                "Release APKs require gauger/tools/build_apks.sh or an explicit legacy signing source"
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
    // Keystore-backed encrypted storage for device secrets (signing key material).
    implementation("androidx.security:security-crypto:1.1.0-alpha06")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")
    // Signed management-plane uplink + OTA download (same as the other apps).
    implementation("com.squareup.okhttp3:okhttp:4.12.0")

    // GG 1.19: the FUSED location provider. On a GMS device (Play Services present,
    // Location Accuracy on — e.g. the Knox XCover7 fleet) the current fix lives in
    // the fused cache, NOT the legacy LocationManager GPS/NETWORK caches this app
    // used to read (which are empty for an app that never drives the raw providers).
    // Degrades gracefully: on a non-GMS unit the fused Tasks fail and MonitorService
    // falls back to LocationManager.
    implementation("com.google.android.gms:play-services-location:21.3.0")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
