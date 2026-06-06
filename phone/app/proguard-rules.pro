# Azure IoT SDK + okhttp keep rules.
-dontwarn org.slf4j.**
-dontwarn javax.naming.**
-keep class com.microsoft.azure.sdk.iot.** { *; }
-keep class okhttp3.** { *; }
-dontwarn okhttp3.**
-dontwarn okio.**
