# Sensor SDK — register a sensor into the pipeline

A small reference kit for onboarding a **new acoustic sensor** into the drone-audio
detection pipeline and streaming to it. It shows exactly how to:

1. **Enroll** — prove you hold a device key and get an assigned device id.
2. **Configure** — read the cloud's signed operational settings.
3. **Stream** — upload **raw audio** plus a **signed metadata manifest**.
4. **Report** — send State-of-Health (SoH) heartbeats.
5. **Rotate** — roll the signing key without re-enrolling.

There are **no passwords or API keys** for a sensor. Identity is a **P-256 key** the
device holds; every request is an **ES256 signature** the cloud verifies *before* it
trusts any field. This kit is the minimal reference for producing those signatures —
its crypto is byte-for-byte compatible with the server and the on-device firmware
(verified by a round-trip test against the pipeline's own verifier).

---

## What's in the kit

| File | Purpose |
|---|---|
| `barrel_proof.py` | The signing spine: ES256 compact JWS, `kid`, JWK, `audio_sha256`. Port this first. |
| `sensor_client.py` | `SensorClient` — enroll / config / stream / SoH / rotate. |
| `examples/enroll_and_stream.py` | Runnable end-to-end: enroll → config → SoH → one burst. |
| `examples/curl_walkthrough.sh` | The raw HTTP wire protocol, by hand, with `curl`. |
| `requirements.txt` | One dependency: `cryptography`. |

```bash
pip install -r requirements.txt
python examples/enroll_and_stream.py --url https://<ingest-host> --key device.pem [--otp <otp>]
```

---

## Prerequisites (from the program office)

- **Ingest base URL** — e.g. `https://drone-audio-ingest.<region>.usgovcloudapi.us`.
- **Azure signing public key** — pin it so you can verify the cloud's responses. Pass
  it as `azure_public_key`; without it responses are decoded but **not verified**
  (acceptable for a first test only).
- **Device-bound OTP** *(optional)* — a one-time code tied to a specific device id.
  With an OTP the sensor **auto-activates**; without one it lands in the operator's
  approval queue.

---

## Lifecycle

```
 generate key ─▶ /v1/enrollment/challenge ─▶ /v1/enrollment/register
                                                  │
                       ┌──────────────────────────┴───────────────┐
                    with OTP                                    no OTP
                  status=active                              status=pending
                  device id issued                  poll /v1/enrollment/status
                       │                             until an operator approves
                       └──────────────┬──────────────────────────┘
                                      ▼
                             /v1/device-config   (capture on/off, cadence, OTA…)
                                      ▼
                    stream:  /v1/bursts (audio)   /v1/soh (health)
                                      ▼
                 periodically /v1/enrollment/rotate  (keys expire ~2 h)
```

```python
from sensor_client import SensorClient

c = SensorClient("https://<ingest-host>", key_path="device.pem")
print("kid:", c.kid)                        # your stable identity

status, device_id = c.enroll(otp="…")       # or c.enroll(); c.wait_until_active()
cfg = c.get_config()                        # {'capture_enabled': True, 'soh_interval_s': 60, …}

c.send_soh({"batteryPercent": 87, "networkType": "wifi", "locationStatus": "ok"})
c.send_burst(flac_bytes, sequence=0, captured_ms=..., boot_id="boot-1", message_id="boot-1-0")
```

Re-use the **same key file** to keep the same identity. A new key is a new `kid`,
which is a brand-new sensor requiring a fresh enrollment.

---

## What data to send

Two kinds of data go to the pipeline: **raw audio** and **metadata**. They travel
together on every burst — the raw audio in the HTTP body, the metadata in a signed
header — and are cryptographically bound so neither can be swapped for the other.

### 1. Raw audio → the HTTP body

- **One 5-second window** of **16 kHz, mono, PCM 16-bit** audio, **FLAC-encoded**.
- Sent as the raw bytes of `POST /v1/bursts` (`Content-Type: application/octet-stream`).
- That is the only thing in the body — no JSON, no multipart. This is what the
  detector consumes.

### 2. Metadata → the signed manifest (`X-Device-JWS` header)

A compact JWS you sign per burst. It identifies the sensor, timestamps the audio,
and binds itself to the exact body via `audio_sha256`:

| Field | Type | Meaning |
|---|---|---|
| `device_id` | string | Your assigned id (from enrollment). Authoritative. |
| `sequence` | int | Monotonic per boot. Lets the cloud drop replays. |
| `captured_ms` | int | Capture time, epoch milliseconds. |
| `sample_rate` | int | `16000`. |
| `duration_ms` | int | `5000`. |
| `codec` | string | `"flac"`. |
| `audio_sha256` | string | **base64url(SHA-256(body))** — binds metadata to this exact audio. |
| `boot_id` | string | Stable for the process/boot; pairs with `sequence` for replay defense. |
| `message_id` | string | Unique per burst; distinguishes a legit retry from a replay. |
| `latitude` / `longitude` / `altitude` | number | Optional GPS fix for this sensor. |

The cloud re-hashes the body and **rejects the burst if `audio_sha256` doesn't
match** — so the manifest always describes the audio actually delivered.

### 3. State-of-Health → `POST /v1/soh`

A signed JSON heartbeat (no audio): whatever telemetry the operator should see —
battery, temperature, network type/quality, firmware version, a GPS fix or a
`locationStatus` code, uptime, etc. `device_id`, `v`, `type`, and `captured_ms` are
added for you. Send it every `soh_interval_s` (default 60 s) from `get_config()`.

The SoH is schema-less — the pipeline stores whatever you hand it — but where a
field means the same thing across sensor types, **use the fleet's existing name** so
one operator view can read every sensor without special-casing yours.

**IMU (optional, if your hardware has one).** Answers "is this fixed sensor still
sitting where and how it was placed?" `pi/pi_soh.py::imu_health()` is a complete
reference implementation (kernel IIO, no third-party library):

| field | meaning |
|---|---|
| `imuStatus` | `ok`, or why not: `no-accel`, `err-timeout`, `err-empty`, `err-sample` |
| `imuSensors` | what was found, e.g. `accel,gyro` (`none` if no IMU) |
| `imuOrientation` | `face-up` / `face-down` / `upright` / `inverted` / `landscape-*` / `tilted` |
| `imuTiltDeg` | angle of the board's +Z axis from gravity (0 = flat, 90 = on edge) |
| `imuAccelMagG` | mean acceleration magnitude in g (≈1.00 at rest) |
| `imuAccelWobbleG` | spread across the sample burst — how much it moved while sampling |
| `imuGyroMagDps` | peak rotation rate in °/s |
| `imuMoving` | is it being handled right now |
| `imuMotionWatch` | `unsupported` when you have no between-heartbeat motion watch |

Resting tilt differs per unit (however the board is mounted), so alarm on **delta
from that sensor's own baseline**, never on an absolute angle. Report `imuStatus`
even when there is no IMU — a missing block is indistinguishable from a broken
sensor, which is exactly the ambiguity an operator cannot afford.

---

## The signing scheme (ES256 compact JWS)

Every message is a three-part `header.payload.signature` string. Reproduce these
rules exactly — the server rejects anything else (`barrel_proof.py` is the reference):

- **Algorithm:** ES256 only — ECDSA on **P-256 (secp256r1)** with SHA-256.
- **Encoding:** base64url, **no padding**, on every segment.
- **Signing input:** `ASCII(header_b64) + "." + ASCII(payload_b64)`.
- **Signature form:** fixed-width JOSE `r ‖ s` (**64 bytes**) — *not* the ASN.1/DER
  form most libraries emit; convert before base64url-encoding.
- **Key id:** `kid = base64url(SHA-256(SubjectPublicKeyInfo DER))`. Same key → same
  `kid` forever; the cloud binds it to your device id at enrollment.
- **Public key (JWK):** `{"kty":"EC","crv":"P-256","x":…,"y":…}` with `x`/`y` the
  32-byte big-endian coordinates, base64url.

Enrollment requests are **self-signed** (they carry `public_key_jwk`, proving you
hold the private key). Bursts, SoH, config polls, and rotations are signed by your
**active** key and resolved by `kid`.

---

## Endpoint reference

| Endpoint | Body | Auth | Returns |
|---|---|---|---|
| `POST /v1/enrollment/challenge` | *(empty)* | none | `{challenge, expires_in}` |
| `POST /v1/enrollment/register` | self-signed JWS `{public_key_jwk, kid, challenge, otp?, model?, app_version?, monitor_type?}` | signature | Azure-signed JWS · **200** active / **202** pending / **403** rejected |
| `POST /v1/enrollment/status` | self-signed JWS `{public_key_jwk, kid, challenge}` | signature | Azure-signed JWS `{status, device_id}` |
| `POST /v1/device-config` | JWS signed by active key `{public_key_jwk, kid, nonce}` | signature | Azure-signed config `{capture_enabled, soh_interval_s, config_version, ota?, …}` |
| `POST /v1/enrollment/rotate` | JWS signed by **current** key `{device_id, new_public_key_jwk, nonce}` | signature (old key) | Azure-signed ACK `{status:"rotated", kid}` |
| `POST /v1/bursts` | **raw audio** body + `X-Device-JWS` manifest | signature | `{id, bytes, verified}` |
| `POST /v1/soh` | signed JWS SoH envelope | signature | `{device_id, stored}` |

All responses from the enrollment family are **Azure-signed** (`typ: azure-config`).
Verify them against the pinned Azure public key before trusting `device_id`,
`capture_enabled`, an OTA descriptor, etc. `SensorClient` does this automatically
when you pass `azure_public_key`.

---

## Enrollment outcomes

- **active** (`200`) — a valid OTP was redeemed; your `device_id` is in the response.
  Start streaming.
- **pending** (`202`) — no/again OTP: the sensor is queued for a human to approve and
  assign a site. Poll `status()` / `wait_until_active()`.
- **rejected** (`403`) — an OTP incident (e.g. reuse). Get a fresh OTP and retry.

The sensor's **site/mission is never returned to the device** — it is
server-authoritative. A sensor only needs its `device_id` and key state.

---

## Keys, rotation, and expiry

- Keys **expire server-side** (default ~2 hours). Call `rotate_key()` well before
  expiry: the request is signed by the current key and carries the next public key;
  on success the client switches over. There's a brief overlap window so in-flight
  bursts on the old key aren't dropped.
- Keep the **private key in hardware** where you can (Android Keystore, a TPM, an
  HSM). The PEM helpers here are for software sensors and testing.

---

## Security checklist

- **Pin the Azure public key** and verify every response (`azure_public_key`).
- **Never send the site** — the cloud assigns it; the device must not know or assert it.
- **Bind audio to metadata** with `audio_sha256` on every burst (the SDK does this).
- **Replay defense:** monotonic `sequence` + stable `boot_id` + unique `message_id`.
- **Transport:** always HTTPS/TLS to the ingest host, in addition to the signature.

---

## Porting to another language

`barrel_proof.py` is ~150 lines and maps directly to any language with a P-256
library. The production firmware implements the identical scheme in Kotlin —
`phone/app/src/main/kotlin/com/dronesensor/app/identity/Es256Jws.kt` — and both pass
the same fixed test vectors as the server's `ingest/src/ingest/signing.py`. Match
those three and your signatures will verify.
