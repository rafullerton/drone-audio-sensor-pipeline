# Android APK signing (Bonded & Gauger) — canonical runbook

How the **Bonded** (phone) and **Gauger** (health-monitor) Android release APKs
are built and signed, using the existing signer lineages held in **Azure
Government Key Vault**. This is the canonical reference; the app READMEs and the
lifecycle/CI docs link here.

Introduced by **PR #335 / commit `6794c5c`** ("Build Android APKs with Azure Key
Vault signing"). That change added `phone/tools/build_apks.sh`,
`gauger/tools/build_apks.sh`, and the shared signing runner
`scripts/run_gradle_with_keyvault_signing.sh`, and moved the keystores into Key
Vault. It **did not** bump versions or publish APKs — see
[Versioning](#versioning-pr-335-changed-no-versions).

---

## TL;DR — canonical commands (run from the repository root)

```bash
# Bonded (phone). GANON_EXPORT_PYTHON points at a Python that has the GANON
# gate-export deps (scikit-learn); it is consumed by phone/tools/stage_ganon.sh,
# which build_apks.sh runs first. Gauger has no GANON stage and needs no such var.
GANON_EXPORT_PYTHON=/path/to/python-with-required-sklearn \
  phone/tools/build_apks.sh 'https://<host>/v1/bursts'

# Gauger (health monitor)
gauger/tools/build_apks.sh 'https://<host>/v1/bursts'
```

Each script takes exactly one argument — the **ingest URL**, which must be
`https://…/v1/bursts`. The URL is baked into the APK and re-verified in the
signed binary after the build. Both scripts drive the same Key Vault signing
runner (`scripts/run_gradle_with_keyvault_signing.sh`), which downloads the
signer, builds through Gradle, verifies the result, and deletes the signing
material.

---

## 1. Azure prerequisites

- **Azure CLI authenticated to `AzureUSGovernment`.** The runner asserts the
  active subscription's `environmentName` is `AzureUSGovernment`, the tenant
  matches, and the subscription is `Enabled`, and refuses to proceed otherwise.
- **Tenant:** `85df99c2-1b7c-4beb-91f4-e883087a4a07`
- **Subscription:** `90801063-ff19-42e4-ac07-e840b1368264`
- **Key Vault:** `drone-audio-apk-kv` (must resolve to a `*.vault.usgovcloudapi.net`
  URI — the runner checks this)
- The operator needs **existing secret-read access** on that vault. This runbook
  does **not** prescribe Entra directory changes or RBAC role assignments — use
  whatever read access you already have.

Overrides (env): `APK_KEY_VAULT` selects a different vault name;
`APK_AZURE_SUBSCRIPTION` selects a different subscription. Defaults are the
values above.

## 2. Key custody & build security

- The existing **JKS keystores were copied into Key Vault as exportable
  secrets** — a base64 keystore plus the store password, key alias, and key
  password. **These are ordinary Key Vault secrets, not HSM-backed Key Vault
  cryptographic keys**; signing happens client-side with the downloaded keystore.
- **Builds run locally or in CI.** Azure-hosted compilation is not required and
  is not used — Key Vault only supplies the signing material.
- The signing runner (`scripts/run_gradle_with_keyvault_signing.sh`) enforces a
  tight handling envelope for every build:
  - Creates a **mode-`0700` temporary directory** (`umask 077`) and writes each
    downloaded secret as a **mode-`0600`** file; core dumps are disabled
    (`ulimit -c 0`).
  - Runs Gradle with the **daemon and configuration cache disabled**
    (`--no-daemon --no-configuration-cache`) so no signing state persists in a
    background process or cache, and **rejects** arguments that would re-enable
    them or bypass the flow (e.g. `-PdebugSign`, a caller-supplied
    `-PsigningBundleDir`, `--daemon`, `--configuration-cache`, init scripts,
    build scans).
  - **Verifies the keystore certificate fingerprint** against the pinned value
    for the selected profile *before* building.
  - **Verifies every produced APK** after the build: it carries an APK Signature
    Scheme v2 signature, its signer set exactly matches the pinned certificate,
    its package / versionCode / versionName are as expected, it is **not
    debuggable**, and the exact ingest URL is present in the compiled dex.
  - **Deletes the temporary signing material** on exit (success or failure).
- **Never record secret values** (keystore bytes, passwords, alias) in
  documentation, logs, tickets, or commits.

## 3. Signing lineages

Two Key Vault profiles map to the two existing certificate lineages. Each
profile downloads four secrets named `android-<profile>-{keystore,store-password,key-alias,key-password}`.

| App / variant | Package (application ID) | Key Vault profile | Certificate SHA-256 |
|---|---|---|---|
| **Bonded — Standard** | `com.dronesensor.app` | **debug** | `f2611c1e922c9a99dc83810eca87246b5fe0c572dc3af7d13bdb9f6f0db854f0` |
| **Bonded — Knox** | `com.dronesensor.agent` | **release** | `467a1075cae155e63cdd44d4333ee1408ebea5cc0589f2b618938b7837dd2ba5` |
| **Bonded — Knox (legacy, optional)** | `com.connectivity.agent` (via `KNOX_APP_ID`) | **release** | `467a1075cae155e63cdd44d4333ee1408ebea5cc0589f2b618938b7837dd2ba5` |
| **Gauger — Standard** | `com.connectivity.monitor` | **release** | `467a1075cae155e63cdd44d4333ee1408ebea5cc0589f2b618938b7837dd2ba5` |
| **Gauger — Knox** | `com.connectivity.monitor` | **release** | `467a1075cae155e63cdd44d4333ee1408ebea5cc0589f2b618938b7837dd2ba5` |

The **optional legacy Bonded Knox** build is selected with
`KNOX_APP_ID=com.connectivity.agent phone/tools/build_apks.sh …`; it produces a
distinctly named legacy APK (see [Outputs](#4-outputs)) for older Knox
deployments that expect the `com.connectivity.agent` package.

> **"debug profile" is a name for Bonded Standard's historical signing
> certificate — not a debug build.** The Bonded Standard APK produced here is a
> **non-debuggable, R8-minified `release` build treated as production**, identical
> in build posture to the Knox and Gauger releases. The only difference is which
> long-standing certificate signs it. **No signer migration occurred** in PR #335:
> each variant keeps the exact certificate it already shipped with, now sourced
> from Key Vault instead of a local keystore.

## 4. Outputs

Default output directory is `<app>/build/release-apks/` (override with
`APK_OUTPUT_DIR`). `<V>` is the app's version name (`4.3` for Bonded, `1.20` for
Gauger) — the scripts derive it from `app/build.gradle.kts`.

**Bonded** (`phone/build/release-apks/`):

| File | Which build |
|---|---|
| `dronesensor-bonded<V>-standard.apk` | Bonded Standard |
| `dronesensor-bonded<V>-knox.apk` | Bonded Knox (default `com.dronesensor.agent`) |
| `dronesensor-bonded<V>-knox-legacy-connectivity-agent.apk` | Legacy Knox, only when `KNOX_APP_ID=com.connectivity.agent` |

**Gauger** (`gauger/build/release-apks/`):

| File | Which build |
|---|---|
| `gauger-gg<V>-standard.apk` | Gauger Standard |
| `connectivity-monitor-gg<V>.apk` | Gauger Knox |

- **Preserve the R8 mapping file** written alongside each APK, under the output's
  `mapping/` subdirectory (e.g. `…/mapping/bonded<V>-standard-mapping.txt`,
  `…/mapping/connectivity-monitor-gg<V>-mapping.txt`). You need it to de-obfuscate
  field crash traces for that exact build.
- **`APK_OUTPUT_DIR`** overrides the destination directory for both the APKs and
  the `mapping/` subdirectory.
- These outputs are **git-ignored**. They are **not** automatically copied into
  the `phone/kit*/` kits and **not** published as OTA — copying/publishing is a
  separate, intentional step.

## 5. Local recovery copies (`.local-secrets/android-signing`)

- `.local-secrets/android-signing` is a **temporary, git-ignored recovery copy**
  of the signing material that exists **only on the original workstation** where
  the keystores were moved into Key Vault.
- The build scripts and the signing runner **do not read, overwrite, or delete
  it** — it is inert with respect to normal builds (which always pull from Key
  Vault).
- **Do not delete `.local-secrets/android-signing`** until **all** of the
  following are true:
  1. another authorized administrator has **independently downloaded** the Key
     Vault material,
  2. **rebuilt both applications** from it,
  3. **verified signer continuity** (the rebuilt APKs carry the same pinned
     certificates as above), and
  4. an **encrypted long-term recovery policy has been approved**.

  It is the only guaranteed local fallback if Key Vault access is lost before
  that policy exists.

---

## Versioning (PR #335 changed no versions)

**PR #335 / `6794c5c` did not bump Bonded 4.3 or Gauger GG 1.20, and did not
publish any replacement APKs.** It changed only *how* the existing versions are
signed (Key Vault instead of local keystores). Rebuilding today reproduces the
same versionCodes (Bonded `40300`, Gauger `20`) with the same certificates.

A future OTA publication requires an **intentional `versionCode` increase** in
the app's `app/build.gradle.kts` (per the standard phone version-bump rule) —
building through the Key Vault flow alone never advances a version.

## Related

- [`../README.md`](../README.md) — repository overview and Build & deploy.
- [`../phone/README.md`](../phone/README.md) — Bonded app.
- [`../phone/kit_rel/README.md`](../phone/kit_rel/README.md) — hardened phone kit.
- [`../gauger/README.md`](../gauger/README.md) — Gauger health-monitor app.
- [`CI.md`](CI.md) — CI (image builds; APK signing is local-or-CI via the runner).
- [`DEVICE_LIFECYCLE.md`](DEVICE_LIFECYCLE.md) — fleet provisioning & updates.
