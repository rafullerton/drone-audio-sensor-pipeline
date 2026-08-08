#!/usr/bin/env bash
# Run one Android Gradle build with an APK signing lineage downloaded from the
# Azure Government Key Vault. Signing secrets live only in a private temporary
# directory and are removed when Gradle exits.
set -euo pipefail
set +x
umask 077
ulimit -c 0 2>/dev/null || true

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

usage() {
  cat >&2 <<'EOF'
usage: run_gradle_with_keyvault_signing.sh <debug|release> <project-dir> -- <gradle args...>

Required environment:
  APK_SIGNING_VERIFY_APKS  Colon-separated APK paths, relative to project-dir,
                           to verify after Gradle
  APK_SIGNING_EXPECTED_PACKAGES
                           Matching colon-separated application IDs
  APK_SIGNING_EXPECTED_VERSION_CODES
                           Matching colon-separated version codes
  APK_SIGNING_EXPECTED_VERSION_NAMES
                           Matching colon-separated version names
  APK_SIGNING_EXPECTED_INGEST_URL
                           Exact ingest URL which must be baked into every APK

Optional environment:
  APK_KEY_VAULT            Key Vault name (default: drone-audio-apk-kv)
  APK_AZURE_SUBSCRIPTION   Subscription ID override
EOF
  exit 2
}

[[ $# -ge 4 ]] || usage
signing_profile="$1"
project_dir="$2"
shift 2
[[ "${1:-}" == "--" ]] || usage
shift
[[ $# -gt 0 ]] || usage

case "$signing_profile" in
  debug)
    expected_cert="f2611c1e922c9a99dc83810eca87246b5fe0c572dc3af7d13bdb9f6f0db854f0"
    ;;
  release)
    expected_cert="467a1075cae155e63cdd44d4333ee1408ebea5cc0589f2b618938b7837dd2ba5"
    ;;
  *) usage ;;
esac

for arg in "$@"; do
  case "$arg" in
    -PdebugSign|-PdebugSign=*)
      die "-PdebugSign bypasses Key Vault signing and is prohibited here"
      ;;
    -PsigningBundleDir|-PsigningBundleDir=*)
      die "signingBundleDir is managed by this runner"
      ;;
    --daemon|--configuration-cache|--configuration-cache=*|--init-script|--init-script=*|-I|-I*|--debug|--scan|--build-scan)
      die "unsupported Gradle argument in the signing runner: $arg"
      ;;
    -Dorg.gradle.daemon=true|-Dorg.gradle.daemon=true=*|-Dorg.gradle.configuration-cache=true|-Dorg.gradle.configuration-cache=true=*)
      die "Gradle daemon and configuration cache must remain disabled"
      ;;
  esac
done
[[ -z "${ORG_GRADLE_PROJECT_debugSign:-}" ]] ||
  die "ORG_GRADLE_PROJECT_debugSign bypasses Key Vault signing"
[[ -z "${ORG_GRADLE_PROJECT_signingBundleDir:-}" ]] ||
  die "ORG_GRADLE_PROJECT_signingBundleDir is managed by this runner"

command -v az >/dev/null 2>&1 || die "Azure CLI (az) is required"
command -v keytool >/dev/null 2>&1 || die "keytool is required"

project_dir="$(cd "$project_dir" && pwd -P)"
[[ -x "$project_dir/gradlew" ]] || die "Gradle wrapper not found in $project_dir"

subscription="${APK_AZURE_SUBSCRIPTION:-90801063-ff19-42e4-ac07-e840b1368264}"
expected_tenant="85df99c2-1b7c-4beb-91f4-e883087a4a07"
vault="${APK_KEY_VAULT:-drone-audio-apk-kv}"

environment_name="$(az account show --subscription "$subscription" \
  --query environmentName -o tsv --only-show-errors)"
tenant_id="$(az account show --subscription "$subscription" \
  --query tenantId -o tsv --only-show-errors)"
account_state="$(az account show --subscription "$subscription" \
  --query state -o tsv --only-show-errors)"
[[ "$environment_name" == "AzureUSGovernment" ]] ||
  die "Azure CLI must target AzureUSGovernment"
[[ "$tenant_id" == "$expected_tenant" ]] ||
  die "Azure CLI is signed into the wrong tenant"
[[ "$account_state" == "Enabled" ]] || die "Azure subscription is not enabled"

vault_uri="$(az keyvault show --subscription "$subscription" --name "$vault" \
  --query properties.vaultUri -o tsv --only-show-errors)"
[[ "$vault_uri" == https://*.vault.usgovcloudapi.net/ ]] ||
  die "Key Vault is not in Azure Government"

temp_root="${TMPDIR:-/tmp}"
temp_root="${temp_root%/}"
signing_dir="$(mktemp -d "$temp_root/android-signing-${signing_profile}.XXXXXX")"
chmod 700 "$signing_dir"

cleanup() {
  status=$?
  cleanup_failed=0
  trap - EXIT HUP INT TERM
  if [[ -n "${signing_dir:-}" && -d "$signing_dir" ]]; then
    case "$signing_dir" in
      "$temp_root"/android-signing-*)
        if ! find "$signing_dir" -depth -delete; then
          printf 'error: could not completely clean %s\n' "$signing_dir" >&2
          cleanup_failed=1
        fi
        ;;
      *)
        printf 'error: refusing to clean unexpected path: %s\n' "$signing_dir" >&2
        cleanup_failed=1
        ;;
    esac
  fi
  if [[ "$status" -eq 0 && "$cleanup_failed" -ne 0 ]]; then
    status=1
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

secret_version() {
  local secret_name="$1"
  local secret_id
  secret_id="$(az keyvault secret show --subscription "$subscription" \
    --vault-name "$vault" --name "$secret_name" --query id -o tsv --only-show-errors)"
  [[ "$secret_id" == */* ]] || die "could not resolve version for $secret_name"
  printf '%s' "${secret_id##*/}"
}

download_secret() {
  local secret_name="$1"
  local encoding="$2"
  local destination="$3"
  local version
  version="$(secret_version "$secret_name")"
  az keyvault secret download --subscription "$subscription" \
    --vault-name "$vault" --name "$secret_name" --version "$version" \
    --file "$destination" --encoding "$encoding" --only-show-errors -o none
  [[ -f "$destination" && ! -L "$destination" && -s "$destination" && -O "$destination" ]] ||
    die "invalid download for $secret_name"
  chmod 600 "$destination"
}

prefix="android-${signing_profile}"
download_secret "${prefix}-keystore" base64 "$signing_dir/keystore.jks"
download_secret "${prefix}-store-password" utf-8 "$signing_dir/store-password"
download_secret "${prefix}-key-alias" utf-8 "$signing_dir/key-alias"
download_secret "${prefix}-key-password" utf-8 "$signing_dir/key-password"

for text_file in store-password key-alias key-password; do
  [[ "$(wc -l < "$signing_dir/$text_file" | tr -d ' ')" == "0" ]] ||
    die "$text_file must be a nonempty single-line secret without a newline"
done

key_alias="$(<"$signing_dir/key-alias")"
[[ "$key_alias" =~ ^[A-Za-z0-9._-]+$ ]] || die "Key Vault key alias is invalid"

keytool -exportcert \
  -keystore "$signing_dir/keystore.jks" \
  -storepass:file "$signing_dir/store-password" \
  -alias "$key_alias" \
  -file "$signing_dir/certificate.der" >/dev/null 2>&1
chmod 600 "$signing_dir/certificate.der"

if command -v shasum >/dev/null 2>&1; then
  actual_cert="$(shasum -a 256 "$signing_dir/certificate.der" | awk '{print $1}')"
elif command -v sha256sum >/dev/null 2>&1; then
  actual_cert="$(sha256sum "$signing_dir/certificate.der" | awk '{print $1}')"
else
  die "shasum or sha256sum is required"
fi
[[ "$actual_cert" == "$expected_cert" ]] ||
  die "downloaded $signing_profile certificate does not match the pinned fingerprint"

verify_apks="${APK_SIGNING_VERIFY_APKS:-}"
[[ -n "$verify_apks" ]] || die "APK_SIGNING_VERIFY_APKS is required"
IFS=':' read -r -a verify_apk_list <<< "$verify_apks"
[[ ${#verify_apk_list[@]} -gt 0 ]] || die "no APK verification paths were provided"

expected_packages="${APK_SIGNING_EXPECTED_PACKAGES:-}"
expected_version_codes="${APK_SIGNING_EXPECTED_VERSION_CODES:-}"
expected_version_names="${APK_SIGNING_EXPECTED_VERSION_NAMES:-}"
expected_ingest_url="${APK_SIGNING_EXPECTED_INGEST_URL:-}"
[[ -n "$expected_packages" ]] || die "APK_SIGNING_EXPECTED_PACKAGES is required"
[[ -n "$expected_version_codes" ]] || die "APK_SIGNING_EXPECTED_VERSION_CODES is required"
[[ -n "$expected_version_names" ]] || die "APK_SIGNING_EXPECTED_VERSION_NAMES is required"
[[ -n "$expected_ingest_url" ]] || die "APK_SIGNING_EXPECTED_INGEST_URL is required"
IFS=':' read -r -a expected_package_list <<< "$expected_packages"
IFS=':' read -r -a expected_version_code_list <<< "$expected_version_codes"
IFS=':' read -r -a expected_version_name_list <<< "$expected_version_names"
[[ ${#expected_package_list[@]} -eq ${#verify_apk_list[@]} ]] ||
  die "expected package count does not match APK count"
[[ ${#expected_version_code_list[@]} -eq ${#verify_apk_list[@]} ]] ||
  die "expected version-code count does not match APK count"
[[ ${#expected_version_name_list[@]} -eq ${#verify_apk_list[@]} ]] ||
  die "expected version-name count does not match APK count"

for i in "${!verify_apk_list[@]}"; do
  [[ -n "${verify_apk_list[$i]}" ]] || die "empty APK verification path"
  case "${verify_apk_list[$i]}" in
    /*|..|../*|*/..|*/../*)
      die "APK verification paths must stay beneath project-dir"
      ;;
  esac
  [[ -n "${expected_package_list[$i]}" ]] || die "empty expected package"
  [[ "${expected_version_code_list[$i]}" =~ ^[0-9]+$ ]] ||
    die "expected version code must be numeric"
  [[ -n "${expected_version_name_list[$i]}" ]] || die "empty expected version name"
  verify_apk_list[$i]="$project_dir/${verify_apk_list[$i]}"
  if [[ -e "${verify_apk_list[$i]}" || -L "${verify_apk_list[$i]}" ]]; then
    [[ ! -d "${verify_apk_list[$i]}" ]] || die "APK verification path is a directory"
    rm -f -- "${verify_apk_list[$i]}"
  fi
done

printf '==> Key Vault signing profile: %s (%s)\n' "$signing_profile" "$vault"
(
  cd "$project_dir"
  ./gradlew --no-daemon --no-configuration-cache \
    "-PsigningBundleDir=$signing_dir" "$@"
)

apksigner_path="$(command -v apksigner 2>/dev/null || true)"
if [[ -z "$apksigner_path" ]]; then
  sdk_root="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
  if [[ -z "$sdk_root" && -f "$project_dir/local.properties" ]]; then
    sdk_root="$(sed -n 's/^sdk\.dir=//p' "$project_dir/local.properties" | head -1)"
  fi
  if [[ -n "$sdk_root" && -d "$sdk_root/build-tools" ]]; then
    apksigner_path="$(find "$sdk_root/build-tools" -mindepth 2 -maxdepth 2 \
      -type f -name apksigner -print | sort -V | tail -1)"
  fi
fi
[[ -n "$apksigner_path" && -x "$apksigner_path" ]] || die "apksigner not found"

aapt_path="$(command -v aapt 2>/dev/null || true)"
if [[ -z "$aapt_path" && -x "$(dirname "$apksigner_path")/aapt" ]]; then
  aapt_path="$(dirname "$apksigner_path")/aapt"
fi
[[ -n "$aapt_path" && -x "$aapt_path" ]] || die "aapt not found"
command -v unzip >/dev/null 2>&1 || die "unzip is required"
command -v strings >/dev/null 2>&1 || die "strings is required"

for i in "${!verify_apk_list[@]}"; do
  verify_apk="${verify_apk_list[$i]}"
  [[ -s "$verify_apk" ]] || die "expected APK was not produced: $verify_apk"
  verify_output="$("$apksigner_path" verify --verbose --print-certs "$verify_apk")"
  [[ "$verify_output" == *"Verified using v2 scheme (APK Signature Scheme v2): true"* ]] ||
    die "built APK is missing an APK Signature Scheme v2 signature: $verify_apk"
  actual_apk_certs="$(printf '%s\n' "$verify_output" | sed -n \
    's/^.*certificate SHA-256 digest: //p' | tr '[:upper:]' '[:lower:]' | sort -u)"
  [[ "$actual_apk_certs" == "$expected_cert" ]] ||
    die "built APK signer set does not exactly match the pinned $signing_profile certificate: $verify_apk"

  badging="$("$aapt_path" dump badging "$verify_apk")"
  actual_package="$(printf '%s\n' "$badging" | sed -n \
    "s/^package: name='\([^']*\)'.*/\1/p" | head -1)"
  actual_version_code="$(printf '%s\n' "$badging" | sed -n \
    "s/^package: .*versionCode='\([^']*\)'.*/\1/p" | head -1)"
  actual_version_name="$(printf '%s\n' "$badging" | sed -n \
    "s/^package: .*versionName='\([^']*\)'.*/\1/p" | head -1)"
  [[ "$actual_package" == "${expected_package_list[$i]}" ]] ||
    die "built APK has unexpected application ID: $verify_apk"
  [[ "$actual_version_code" == "${expected_version_code_list[$i]}" ]] ||
    die "built APK has unexpected version code: $verify_apk"
  [[ "$actual_version_name" == "${expected_version_name_list[$i]}" ]] ||
    die "built APK has unexpected version name: $verify_apk"
  [[ "$badging" != *"application-debuggable"* ]] ||
    die "built APK is debuggable: $verify_apk"
  if ! unzip -p "$verify_apk" 'classes*.dex' 2>/dev/null | strings | \
      awk -v needle="$expected_ingest_url" \
        'index($0, needle) && substr($0, index($0, needle) + length(needle)) == "" \
          { found = 1 } END { exit(found ? 0 : 1) }'; then
    die "built APK does not contain the expected ingest URL: $verify_apk"
  fi
  printf '==> Verified APK signer: %s (%s)\n' "$expected_cert" "$verify_apk"
done
