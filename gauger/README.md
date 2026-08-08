# Gauger — health-monitor Android app

Gauger is the companion Android app that reports **state-of-health** for a
co-located sensor kit (battery, temperature, connectivity, location) over the
same device-signed HTTPS management plane as Bonded ("Barrel Proof"). It ships as
`com.connectivity.monitor` and carries its own version lineage,
`GG <major>.<versionCode>` (currently **GG 1.20**, versionCode `20`).

Gauger has **no GANON edge detection** — it is a monitor, not a detector — so its
build has no Python/GANON staging step.

## Build & sign

Release APKs are built and signed with the shared **release** signer lineage held
in Azure Government Key Vault. Run from the repository root:

```bash
gauger/tools/build_apks.sh 'https://<host>/v1/bursts'
```

This builds both variants (Standard and Knox) through the Key Vault signing
runner, verifies the signatures and the built APKs, and writes:

- `gauger/build/release-apks/gauger-gg<V>-standard.apk`
- `gauger/build/release-apks/connectivity-monitor-gg<V>.apk`
- R8 mapping files under `gauger/build/release-apks/mapping/` — **keep them** to
  de-obfuscate field crash traces. Set `APK_OUTPUT_DIR` to change the destination.

Both variants sign with package `com.connectivity.monitor` and the release
certificate `467a1075…2ba5`. Outputs are git-ignored and are not auto-copied into
kits or published.

**The canonical, fully documented procedure — Azure prerequisites, key custody,
signing lineages, outputs, and recovery copies — is
[`../docs/ANDROID_APK_SIGNING.md`](../docs/ANDROID_APK_SIGNING.md).** Read it
before your first build.

## Versioning

A future OTA publication requires an intentional `versionCode` increase in
`gauger/app/build.gradle.kts`; building through the Key Vault flow alone never
advances a version.
