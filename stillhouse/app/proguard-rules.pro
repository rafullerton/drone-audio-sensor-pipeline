# R8 keep rules. onnxruntime + the JNI detector are reflection/native-boundary
# heavy; keep them intact. Manifest entry-point components keep their names.
-keep class ai.onnxruntime.** { *; }
-keep class com.stillhouse.sensor.detect.SpecterNative { *; }
-keepclasseswithmembernames class * { native <methods>; }
# okhttp / kotlinx are already handled by their consumer rules.
