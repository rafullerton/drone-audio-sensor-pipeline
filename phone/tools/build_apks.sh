#!/usr/bin/env bash
# Build Bonded Standard and Knox release APKs with their existing signer
# lineages retrieved from Azure Key Vault.
set -euo pipefail
set +x

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

[[ $# -eq 1 ]] || {
  printf 'usage: phone/tools/build_apks.sh https://<host>/v1/bursts\n' >&2
  exit 2
}
ingest_url="$1"
[[ "$ingest_url" == https://* ]] || die "ingest URL must use HTTPS"
url_remainder="${ingest_url#https://}"
url_authority="${url_remainder%%/*}"
url_path="/${url_remainder#*/}"
hostname_pattern='^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*(:[0-9]{1,5})?$'
[[ -n "$url_authority" && "$url_authority" =~ $hostname_pattern ]] ||
  die "ingest URL must contain a valid hostname and optional port"
url_host="${url_authority%%:*}"
[[ ${#url_host} -le 253 ]] || die "ingest URL hostname is too long"
if [[ "$url_authority" == *:* ]]; then
  url_port="${url_authority##*:}"
  (( 10#$url_port >= 1 && 10#$url_port <= 65535 )) ||
    die "ingest URL port must be between 1 and 65535"
fi
[[ "$url_path" == /v1/bursts || "$url_path" == /v1/bursts/ ]] ||
  die "ingest URL must end in /v1/bursts"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
root="$(cd "$here/.." && pwd -P)"
repo_root="$(cd "$root/.." && pwd -P)"
signing_runner="$repo_root/scripts/run_gradle_with_keyvault_signing.sh"
[[ -x "$signing_runner" ]] || die "Key Vault signing runner is missing"

version_code="$(sed -nE 's/^[[:space:]]*versionCode = ([0-9]+).*/\1/p' \
  "$root/app/build.gradle.kts" | head -1)"
version_name="$(sed -nE 's/^[[:space:]]*versionName = "Bonded ([^"]+)".*/\1/p' \
  "$root/app/build.gradle.kts" | head -1)"
[[ "$version_code" =~ ^[0-9]+$ ]] || die "could not determine Bonded version code"
[[ "$version_name" =~ ^[0-9]+\.[0-9]+([.][0-9]+)?$ ]] ||
  die "could not determine Bonded version"

knox_app_id="${KNOX_APP_ID:-com.dronesensor.agent}"
case "$knox_app_id" in
  com.dronesensor.agent)
    knox_output_label="knox"
    ;;
  com.connectivity.agent)
    knox_output_label="knox-legacy-connectivity-agent"
    printf '==> Legacy Knox package requested: %s\n' "$knox_app_id"
    ;;
  *) die "KNOX_APP_ID must be com.dronesensor.agent or com.connectivity.agent" ;;
esac

printf '==> 1/4 Stage the GANON package and models\n'
"$root/tools/stage_ganon.sh"

printf '==> 2/4 Build StandardRelease with the existing debug-key lineage\n'
APK_SIGNING_VERIFY_APKS="app/build/outputs/apk/standard/release/app-standard-release.apk" \
APK_SIGNING_EXPECTED_PACKAGES="com.dronesensor.app" \
APK_SIGNING_EXPECTED_VERSION_CODES="$version_code" \
APK_SIGNING_EXPECTED_VERSION_NAMES="Bonded $version_name" \
APK_SIGNING_EXPECTED_INGEST_URL="$ingest_url" \
  "$signing_runner" debug "$root" -- \
  :app:clean :app:assembleStandardRelease "-PingestUrl=$ingest_url"

printf '==> 3/4 Build KnoxRelease with the release-key lineage\n'
knox_args=(:app:assembleKnoxRelease "-PingestUrl=$ingest_url" "-PknoxAppId=$knox_app_id")
APK_SIGNING_VERIFY_APKS="app/build/outputs/apk/knox/release/app-knox-release.apk" \
APK_SIGNING_EXPECTED_PACKAGES="$knox_app_id" \
APK_SIGNING_EXPECTED_VERSION_CODES="$version_code" \
APK_SIGNING_EXPECTED_VERSION_NAMES="Bonded $version_name" \
APK_SIGNING_EXPECTED_INGEST_URL="$ingest_url" \
  "$signing_runner" release "$root" -- "${knox_args[@]}"

output_dir="${APK_OUTPUT_DIR:-$root/build/release-apks}"
mkdir -p "$output_dir"
standard_output="$output_dir/dronesensor-bonded${version_name}-standard.apk"
knox_output="$output_dir/dronesensor-bonded${version_name}-${knox_output_label}.apk"
install -m 0644 "$root/app/build/outputs/apk/standard/release/app-standard-release.apk" \
  "$standard_output"
install -m 0644 "$root/app/build/outputs/apk/knox/release/app-knox-release.apk" \
  "$knox_output"

mkdir -p "$output_dir/mapping"
install -m 0600 "$root/app/build/outputs/mapping/standardRelease/mapping.txt" \
  "$output_dir/mapping/bonded${version_name}-standard-mapping.txt"
install -m 0600 "$root/app/build/outputs/mapping/knoxRelease/mapping.txt" \
  "$output_dir/mapping/bonded${version_name}-${knox_output_label}-mapping.txt"

printf '==> 4/4 Bonded APKs ready\n'
printf '  Standard: %s\n' "$standard_output"
printf '  Knox:     %s\n' "$knox_output"
