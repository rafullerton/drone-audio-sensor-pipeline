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

## Signing — Azure Key Vault

This APK is a **production release build signed with Bonded Standard's existing
certificate**, retrieved from Azure Government Key Vault (`drone-audio-apk-kv`) at
build time. Build it with the canonical flow, from the repository root:

```bash
GANON_EXPORT_PYTHON=/path/to/python-with-required-sklearn \
  phone/tools/build_apks.sh 'https://<host>/v1/bursts'
```

- Bonded Standard's lineage is the Key Vault **debug** profile — that is the
  **name of its historical signing certificate**
  (`f2611c1e…54f0`), **not** a debug build. Obfuscation and signing are
  independent; the result is the same non-debuggable, R8-minified release binary,
  now signed from Key Vault rather than a local keystore.
- Because it keeps that same certificate, it still updates in place over prior
  installs signed by it — **no signer cutover, no wipe/reinstall**. There is no
  `~/.android/debug.keystore`, `-PdebugSign`, `keystore.properties`, HSM, or CI
  dependency in this path; the signing runner rejects `-PdebugSign`.
- The full runbook (Azure prerequisites, key custody, lineages, outputs, recovery
  copies) is **[`../../docs/ANDROID_APK_SIGNING.md`](../../docs/ANDROID_APK_SIGNING.md)**.

## ⚠️ Verify on a device before field use
R8 renaming can break reflection/serialization paths despite the keep rules in
`app/proguard-rules.pro`. This obfuscated APK **builds** clean but must be
smoke-tested on a real phone — load it, confirm it **files PENDING → approves →
streams** (no crashes, no `AudioUploader … 401`) — before relying on it in the
field. The plain `../kit` build is the fallback if something is over-stripped.

`provision.sh` prints this warning and asks for confirmation before installing;
pass `--yes` (or `ASSUME_YES=1`) to skip the prompt in scripted use.

## Rebuild
Build Standard + Knox together via the Key Vault flow (from the repo root):

```bash
GANON_EXPORT_PYTHON=/path/to/python-with-required-sklearn \
  phone/tools/build_apks.sh 'https://<host>/v1/bursts'
```

Outputs land in `phone/build/release-apks/`
(`dronesensor-bonded<V>-standard.apk`, `dronesensor-bonded<V>-knox.apk`) with R8
mapping files under `mapping/` — **keep them** to read field crash traces. These
outputs are git-ignored and are **not** auto-copied into this kit; copying an APK
into `kit_rel/` (and bumping `versionCode` for an OTA) is a separate, intentional
step.

## Knox build (separate — "Connectivity Agent")
The same `build_apks.sh` run produces the Knox APK (`com.dronesensor.agent`,
Key Vault **release** certificate `467a1075…2ba5`, Knox MDM deployable). For the
optional **legacy** package `com.connectivity.agent`, prefix the command with
`KNOX_APP_ID=com.connectivity.agent` — it emits the distinctly named
`dronesensor-bonded<V>-knox-legacy-connectivity-agent.apk`. See
[`../../docs/ANDROID_APK_SIGNING.md`](../../docs/ANDROID_APK_SIGNING.md).
