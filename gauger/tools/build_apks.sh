#!/usr/bin/env bash
# Build Gauger Standard and Knox release APKs with the shared release signer
# retrieved from Azure Key Vault.
set -euo pipefail
set +x

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

[[ $# -eq 1 ]] || {
  printf 'usage: gauger/tools/build_apks.sh https://<host>/v1/bursts\n' >&2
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
version_name="$(sed -nE 's/^[[:space:]]*versionName = "GG ([^"]+)".*/\1/p' \
  "$root/app/build.gradle.kts" | head -1)"
[[ "$version_code" =~ ^[0-9]+$ ]] || die "could not determine Gauger version code"
[[ "$version_name" =~ ^[0-9]+\.[0-9]+([.][0-9]+)?$ ]] ||
  die "could not determine Gauger version"

printf '==> 1/2 Build both Gauger release variants with the release-key lineage\n'
APK_SIGNING_VERIFY_APKS="app/build/outputs/apk/standard/release/app-standard-release.apk:app/build/outputs/apk/knox/release/app-knox-release.apk" \
APK_SIGNING_EXPECTED_PACKAGES="com.connectivity.monitor:com.connectivity.monitor" \
APK_SIGNING_EXPECTED_VERSION_CODES="$version_code:$version_code" \
APK_SIGNING_EXPECTED_VERSION_NAMES="GG $version_name:GG $version_name" \
APK_SIGNING_EXPECTED_INGEST_URL="$ingest_url" \
  "$signing_runner" release "$root" -- \
  :app:clean :app:assembleStandardRelease :app:assembleKnoxRelease \
  "-PingestUrl=$ingest_url"

output_dir="${APK_OUTPUT_DIR:-$root/build/release-apks}"
mkdir -p "$output_dir"
standard_output="$output_dir/gauger-gg${version_name}-standard.apk"
knox_output="$output_dir/connectivity-monitor-gg${version_name}.apk"
install -m 0644 "$root/app/build/outputs/apk/standard/release/app-standard-release.apk" \
  "$standard_output"
install -m 0644 "$root/app/build/outputs/apk/knox/release/app-knox-release.apk" \
  "$knox_output"

mkdir -p "$output_dir/mapping"
install -m 0600 "$root/app/build/outputs/mapping/standardRelease/mapping.txt" \
  "$output_dir/mapping/gauger-gg${version_name}-standard-mapping.txt"
install -m 0600 "$root/app/build/outputs/mapping/knoxRelease/mapping.txt" \
  "$output_dir/mapping/connectivity-monitor-gg${version_name}-mapping.txt"

printf '==> 2/2 Gauger APKs ready\n'
printf '  Standard: %s\n' "$standard_output"
printf '  Knox:     %s\n' "$knox_output"
