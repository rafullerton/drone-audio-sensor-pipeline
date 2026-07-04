# Hardened phone kit (`kit_rel`)

Same as [`../kit`](../kit) but ships the **R8-obfuscated** build. Use this for
field devices; use `../kit` for dev/debugging (faster builds, readable stacks).

```bash
cd phone/kit_rel
./provision.sh                 # install → Device Owner → watch → exit
# then approve in admin → Pending Phones (pick a site → <CODEWORD>-NNN)
```

`provision.sh` is identical to the plain kit's (detect Device Owner, `--wipe`
reload path, bounded enrollment watch) — only the APK differs.

## What "obfuscated" means here
The APK is built from the `release` build type, so R8 **shrinks + obfuscates**
the compiled dex: unused code stripped and classes/methods renamed to opaque
names (e.g. `identity.EnrollmentProvisioner → u0.f`, `identity.DeviceIdentity →
u0.d`, `identity.Es256Jws → u0.g`). Source is untouched and behaviour is
unchanged — only the shipped binary is hard to read. Result: ~5 MB vs ~18 MB for
the plain debug kit. The de-obfuscation map is emitted at
`app/build/outputs/mapping/release/mapping.txt` — **keep it per build** to read
field crash traces. Entry-point components (Activity/Service/Receiver) keep their
names because the manifest references them; that's expected.

## Signing — INTERIM (debug key)
This APK is **debug-signed** (`-PdebugSign`), on purpose:

- Any developer can build and load it with **no release keystore and no HSM** —
  obfuscation and signing are independent, so you get the hardened binary now
  without the key-custody decision.
- Because it's the shared debug key, it can update in place over the plain
  `../kit` build **only if built from the same machine's `~/.android/debug.keystore`**.

**Production signing is a later step:** a release key (held in Azure Key Vault,
HSM-backed, signed via CI) replaces `-PdebugSign`. Note the cutover caveat —
release key ≠ debug key, so moving the fleet to a release-signed build is a
wipe/reinstall (best timed with the Knox rollout). Build the production variant
with `./gradlew :app:assembleStandardRelease` (uses the real key when
`keystore.properties` is present) instead of `-PdebugSign`.

## ⚠️ Verify on a device before field use
R8 renaming can break reflection/serialization paths despite the keep rules in
`app/proguard-rules.pro`. This obfuscated APK **builds** clean but must be
smoke-tested on a real phone — load it, confirm it **files PENDING → approves →
streams** (no crashes, no `AudioUploader … 401`) — before relying on it in the
field. The plain `../kit` build is the fallback if something is over-stripped.

`provision.sh` prints this warning and asks for confirmation before installing;
pass `--yes` (or `ASSUME_YES=1`) to skip the prompt in scripted use.

## Rebuild
```bash
cd phone
./gradlew :app:assembleStandardRelease -PdebugSign \
  -PingestUrl="https://…/v1/bursts"
cp app/build/outputs/apk/standard/release/app-standard-release.apk \
   kit_rel/dronesensor-gen3.<N>-obf-debug.apk
```

## Knox build (separate — "Connectivity Agent")
Release-signed, `applicationId = com.connectivity.agent`, Knox MDM deployable.
```bash
cd phone
./gradlew :app:assembleKnoxRelease \
  -PingestUrl="https://…/v1/bursts"
cp app/build/outputs/apk/knox/release/app-knox-release.apk \
   kit_rel/connectivity-agent-gen3.<N>.apk
```
De-obfuscation map: `app/build/outputs/mapping/knoxRelease/mapping.txt`
