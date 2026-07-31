#!/usr/bin/env bash
# The wire protocol, by hand. Shows the exact HTTP the pipeline expects. The ES256
# signatures can't be produced in pure bash, so we mint each JWS with a one-line
# call into the SDK's barrel_proof.py; everything else is plain curl.
#
#   ./curl_walkthrough.sh https://drone-audio-ingest.<region>.usgovcloudapi.us [OTP]
set -euo pipefail
URL="${1:?usage: curl_walkthrough.sh <ingest-url> [otp]}"
OTP="${2:-}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"          # sensor-sdk/
KEY="${KEY:-device.pem}"
py() { PYTHONPATH="$HERE" python3 - "$@"; }

# 0) One-time: create a device key (P-256) if we don't have one.
[ -f "$KEY" ] || py <<PY
import barrel_proof as bp
bp.save_private_key(bp.generate_private_key(), "$KEY")
print("created $KEY")
PY
KID="$(py <<PY
import barrel_proof as bp
print(bp.kid_for_public_key(bp.load_private_key("$KEY").public_key()))
PY
)"
echo "kid = $KID"

# 1) CHALLENGE — a single-use server nonce.
echo "== POST /v1/enrollment/challenge =="
CHALLENGE="$(curl -sS -X POST "$URL/v1/enrollment/challenge" | py <<'PY'
import sys, json; print(json.load(sys.stdin)["challenge"])
PY
)"
echo "challenge = ${CHALLENGE:0:16}…"

# 2) REGISTER — a self-signed JWS carrying the public key, kid, challenge (+OTP).
#    200 active | 202 pending | 403 rejected; the body is an Azure-signed JWS.
echo "== POST /v1/enrollment/register =="
REG_JWS="$(py "$KEY" "$KID" "$CHALLENGE" "$OTP" <<'PY'
import sys, barrel_proof as bp
key = bp.load_private_key(sys.argv[1]); kid, ch, otp = sys.argv[2], sys.argv[3], sys.argv[4]
payload = {"public_key_jwk": bp.public_key_to_jwk(key.public_key()), "kid": kid, "challenge": ch,
           "model": "reference-sensor", "app_version": "sdk-1.0"}
if otp: payload["otp"] = otp
print(bp.sign_compact(key, {"alg": "ES256", "typ": "enroll-req", "kid": kid}, payload))
PY
)"
curl -sS -w '\n[HTTP %{http_code}]\n' -X POST "$URL/v1/enrollment/register" \
     -H 'Content-Type: application/jose' --data "$REG_JWS" | tee /tmp/reg.jose

# The device id is inside the Azure-signed response payload:
DEVICE_ID="$(head -1 /tmp/reg.jose | py <<'PY'
import sys, json, barrel_proof as bp
jws = sys.stdin.read().strip()
print(json.loads(bp.b64url_decode(jws.split(".")[1])).get("device_id", ""))
PY
)"
echo "device_id = ${DEVICE_ID:-<pending approval>}"
[ -n "$DEVICE_ID" ] || { echo "Pending — approve in the operator console, then re-run for status."; exit 0; }

# 3) A BURST — RAW audio in the body, signed METADATA in X-Device-JWS.
echo "== POST /v1/bursts =="
: "${AUDIO:=/tmp/burst.flac}"; [ -f "$AUDIO" ] || printf 'FLAC\x00placeholder' > "$AUDIO"
BURST_JWS="$(py "$KEY" "$KID" "$DEVICE_ID" "$AUDIO" <<'PY'
import sys, time, barrel_proof as bp
key = bp.load_private_key(sys.argv[1]); kid, dev, audio_path = sys.argv[2], sys.argv[3], sys.argv[4]
audio = open(audio_path, "rb").read()
manifest = {"device_id": dev, "sequence": 0, "captured_ms": int(time.time()*1000),
            "sample_rate": 16000, "duration_ms": 5000, "codec": "flac",
            "boot_id": "boot-demo", "message_id": "boot-demo-0",
            "audio_sha256": bp.sha256_b64url(audio)}    # binds metadata to THIS body
print(bp.sign_compact(key, {"alg": "ES256", "typ": "burst", "kid": kid}, manifest))
PY
)"
curl -sS -w '\n[HTTP %{http_code}]\n' -X POST "$URL/v1/bursts" \
     -H "X-Device-JWS: $BURST_JWS" -H "X-Device-Id: $DEVICE_ID" \
     -H 'Content-Type: application/octet-stream' --data-binary "@$AUDIO"
echo "done."
