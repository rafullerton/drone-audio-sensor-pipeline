# R8 keep rules for the release (minified + obfuscated) build.
# The Azure IoT SDK and Tink (behind EncryptedSharedPreferences) are
# reflection-heavy — keep them whole. VALIDATE ON A DEVICE before shipping:
# reflective loads R8 can't see only fail at runtime.

# ---- Azure IoT device + DPS provisioning SDK (reflection + embedded Gson/Paho) ----
-keep class com.microsoft.azure.** { *; }
-keep interface com.microsoft.azure.** { *; }
-dontwarn com.microsoft.azure.**
-dontwarn org.slf4j.**
-dontwarn javax.naming.**
-dontwarn java.lang.management.**

# ---- Paho MQTT (the IoT SDK's MQTT transport) ----
-keep class org.eclipse.paho.** { *; }
-dontwarn org.eclipse.paho.**

# ---- Gson (used reflectively by the IoT SDK over model classes) ----
-keep class com.google.gson.** { *; }
-keepattributes Signature, *Annotation*, EnclosingMethod, InnerClasses
-keepclassmembers,allowobfuscation class * { @com.google.gson.annotations.SerializedName <fields>; }

# ---- Google Tink / protobuf (backs androidx.security EncryptedSharedPreferences) ----
-keep class com.google.crypto.tink.** { *; }
-keep class com.google.protobuf.** { *; }
-dontwarn com.google.crypto.tink.**
-dontwarn com.google.protobuf.**
-dontwarn javax.annotation.**

# ---- OkHttp / Okio (ships its own consumer rules; suppress optional TLS providers) ----
-dontwarn okhttp3.**
-dontwarn okio.**
-dontwarn org.conscrypt.**
-dontwarn org.bouncycastle.**
-dontwarn org.openjsse.**

# ---- Kotlin coroutines ----
-keepclassmembers class kotlinx.coroutines.** { volatile <fields>; }
-dontwarn kotlinx.coroutines.**

# ---- App entrypoints referenced from the manifest (defensive; R8 keeps via manifest) ----
-keep class com.dronesensor.app.BootReceiver
-keep class com.dronesensor.app.admin.DeviceOwnerReceiver
-keep class com.dronesensor.app.audio.AudioCaptureService
-keep class com.dronesensor.app.update.OtaInstallReceiver
