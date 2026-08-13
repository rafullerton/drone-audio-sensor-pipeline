"""SensorClient — register a sensor into the drone-audio pipeline and stream to it.

A small, dependency-light reference client for the pipeline's device-signed HTTPS
API. It covers the whole sensor lifecycle:

  ENROLL      request a challenge -> send a self-signed registration -> get an
              assigned device id (auto with an OTP, else after admin approval)
  CONFIG      poll the cloud's Azure-signed operational config
  STREAM      upload raw audio bursts (+ signed metadata) and SoH heartbeats
  ROTATE      roll the signing key without re-enrolling

Every call is authenticated by an ES256 signature over the message (see
`barrel_proof.py`) — there are no bearer tokens or passwords for a signed sensor.

Dependencies: `cryptography` (for ES256) + the Python standard library.

    from sensor_client import SensorClient
    c = SensorClient("https://<ingest-host>", key_path="device.pem")
    print("kid:", c.kid)                       # your stable key id
    status, device_id = c.enroll(otp="…")      # or enroll() then poll_status()
    c.send_burst(flac_bytes, sequence=0, captured_ms=..., boot_id="…", message_id="…")
"""

from __future__ import annotations

import json
import secrets
import time
import urllib.error
import urllib.request
from typing import Any

import barrel_proof as bp
from cryptography.hazmat.primitives.asymmetric import ec

# The program's Azure US-Gov ingest host. Override with SensorClient(base_url=...)
# for a different environment. Endpoints (/v1/enrollment/*, /v1/bursts, /v1/soh)
# hang off this base.
DEFAULT_INGEST_URL = "https://drone-audio-ingest.redground-5214f47f.usgovtexas.azurecontainerapps.us"


class PipelineError(RuntimeError):
    """A non-2xx response (or a response that failed Azure-signature verification)."""


class SensorClient:
    def __init__(
        self,
        base_url: str,
        *,
        key_path: str | None = None,
        private_key: ec.EllipticCurvePrivateKey | None = None,
        azure_public_key: ec.EllipticCurvePublicKey | None = None,
        device_id: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        """`base_url` is the ingest host (e.g. https://drone-audio-ingest.<...>.us).

        Provide the device key one of three ways: an existing PEM (`key_path` that
        exists), `private_key`, or neither — in which case a fresh key is generated
        and, if `key_path` is given, saved there so the SAME identity is reused next
        run (a new key = a new kid = a new enrollment).

        `azure_public_key` is the pipeline's signing public key, handed to you at
        onboarding. Pin it: when set, every Azure-signed response is verified, so a
        tampered config/status is rejected. Leaving it None decodes responses
        WITHOUT verifying — fine for a first integration test, never for production.
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.azure_public_key = azure_public_key
        self.device_id = device_id

        if private_key is not None:
            self._key = private_key
        elif key_path and _exists(key_path):
            self._key = bp.load_private_key(key_path)
        else:
            self._key = bp.generate_private_key()
            if key_path:
                bp.save_private_key(self._key, key_path)

        self._pub = self._key.public_key()
        self.kid = bp.kid_for_public_key(self._pub)
        self.jwk = bp.public_key_to_jwk(self._pub)

    # ---- enrollment --------------------------------------------------------

    def request_challenge(self) -> str:
        """Get a fresh, single-use server nonce. Bind it into a registration so the
        server knows the request is live (anti-replay). Valid for a few minutes."""
        code, body = self._post("/v1/enrollment/challenge", b"", ctype="application/json")
        return json.loads(body)["challenge"]

    def enroll(
        self,
        *,
        otp: str | None = None,
        model: str = "",
        app_version: str = "",
        monitor_type: str = "",
        requested_ttl_s: int | None = None,
    ) -> tuple[str, str]:
        """Register this key with the pipeline.

        With a device-bound `otp` (issued to you for a specific device id) the
        server AUTO-ACCEPTS: status "active" and your device id is returned. Without
        one, status is "pending" — the sensor is queued on the operator's "approve
        sensors" page; call `poll_status()` until it flips to active.

        `model`, `app_version` and `monitor_type` are self-reported identity shown
        on the operator's approval page — WHAT hardware this is, what software it
        runs, and which software family it belongs to (e.g. "pi-kit", "gauger",
        "bonded"). None of them are trusted or verified; they exist so an operator
        can tell one pending key from another before approving. Send them: an
        unlabelled entry in that queue is just an anonymous public key.

        Returns (status, device_id). device_id is "" until active.
        """
        challenge = self.request_challenge()
        payload: dict[str, Any] = {
            "public_key_jwk": self.jwk,
            "kid": self.kid,
            "challenge": challenge,
        }
        if otp:
            payload["otp"] = otp
        if model:
            payload["model"] = model
        if app_version:
            payload["app_version"] = app_version
        if monitor_type:
            payload["monitor_type"] = monitor_type
        if requested_ttl_s:
            payload["requested_ttl_s"] = int(requested_ttl_s)

        jws = bp.sign_compact(self._key, self._header("enroll-req"), payload)
        # 200=active, 202=pending, 403=rejected — all carry an Azure-signed body.
        code, body = self._post("/v1/enrollment/register", jws.encode(),
                                ctype="application/jose", accept=(200, 202, 403))
        resp = self._read_azure_jws(body)
        self.device_id = resp.get("device_id") or self.device_id
        return resp.get("status", "unknown"), self.device_id or ""

    def poll_status(self) -> tuple[str, str]:
        """Check the current enrollment status (active | pending). Returns
        (status, device_id). Poll this after a no-OTP enroll() until active."""
        payload = {"public_key_jwk": self.jwk, "kid": self.kid, "challenge": _nonce()}
        jws = bp.sign_compact(self._key, self._header("status-req"), payload)
        _, body = self._post("/v1/enrollment/status", jws.encode(),
                             ctype="application/jose", accept=(200,))
        resp = self._read_azure_jws(body)
        self.device_id = resp.get("device_id") or self.device_id
        return resp.get("status", "unknown"), self.device_id or ""

    def wait_until_active(self, *, interval_s: float = 15.0, timeout_s: float = 1800.0) -> str:
        """Block until the sensor is approved (or timeout). Returns the device id."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            status, device_id = self.poll_status()
            if status == "active":
                return device_id
            time.sleep(interval_s)
        raise PipelineError("enrollment did not become active before timeout")

    def get_config(self) -> dict:
        """Fetch the sensor's Azure-signed operational config (the cloud's control
        channel): capture_enabled, soh_interval_s, config_version, an optional OTA
        descriptor, etc. Signed by the key you sign requests with; must be active."""
        payload = {"public_key_jwk": self.jwk, "kid": self.kid, "nonce": _nonce()}
        jws = bp.sign_compact(self._key, self._header("config-req"), payload)
        _, body = self._post("/v1/device-config", jws.encode(),
                             ctype="application/jose", accept=(200,))
        return self._read_azure_jws(body)

    def rotate_key(self, new_private_key: ec.EllipticCurvePrivateKey | None = None) -> str:
        """Replace the signing key WITHOUT re-enrolling. The request is signed by the
        CURRENT key (continuity proof) and carries the NEW public key; on success the
        client switches to the new key. Returns the new kid. Do this periodically —
        keys expire server-side (default 2 h) and rotation keeps the sensor live."""
        new_key = new_private_key or bp.generate_private_key()
        new_pub = new_key.public_key()
        payload = {
            "device_id": self.device_id or "",
            "new_public_key_jwk": bp.public_key_to_jwk(new_pub),
            "nonce": _nonce(),
        }
        # Signed by the OLD key; header kid is the OLD kid the server resolves.
        jws = bp.sign_compact(self._key, self._header("rotate-req"), payload)
        _, body = self._post("/v1/enrollment/rotate", jws.encode(),
                             ctype="application/jose", accept=(200,))
        self._read_azure_jws(body)  # ACK (status "rotated") — verify + discard
        self._key, self._pub = new_key, new_pub
        self.kid = bp.kid_for_public_key(new_pub)
        self.jwk = bp.public_key_to_jwk(new_pub)
        return self.kid

    # ---- data plane: raw audio + signed metadata ---------------------------

    def send_burst(
        self,
        audio: bytes,
        *,
        sequence: int,
        captured_ms: int,
        boot_id: str,
        message_id: str,
        sample_rate: int = 16000,
        duration_ms: int = 5000,
        codec: str = "flac",
        latitude: float | None = None,
        longitude: float | None = None,
        altitude: float | None = None,
        session_id: str = "live",
    ) -> dict:
        """Upload one audio burst.

        TWO parts go up together:
          * RAW audio  -> the HTTP body (bytes). One 5-second window of 16 kHz mono
            PCM16, FLAC-encoded. That is what the detector consumes.
          * METADATA   -> a signed manifest in the `X-Device-JWS` header. It carries
            device_id, sequence, captured_ms, sample_rate, duration_ms, codec, the
            optional GPS fix, and `audio_sha256` = base64url(SHA-256(body)). The
            cloud re-hashes the body and rejects the burst if it doesn't match, so
            the metadata is cryptographically bound to the exact audio.

        `sequence` is a per-boot monotonic counter, `boot_id` is stable for the life
        of the process, `message_id` is unique per burst — together they let the
        cloud drop replays without dropping legitimate retries.
        """
        if not self.device_id:
            raise PipelineError("device_id unknown — enroll() and become active first")
        manifest: dict[str, Any] = {
            "device_id": self.device_id,
            "sequence": int(sequence),
            "captured_ms": int(captured_ms),
            "sample_rate": int(sample_rate),
            "duration_ms": int(duration_ms),
            "codec": codec,
            "boot_id": boot_id,
            "message_id": message_id,
            "audio_sha256": bp.sha256_b64url(audio),
        }
        if latitude is not None:
            manifest["latitude"] = latitude
        if longitude is not None:
            manifest["longitude"] = longitude
        if altitude is not None:
            manifest["altitude"] = altitude
        jws = bp.sign_compact(self._key, self._header("burst"), manifest)
        _, body = self._post(
            "/v1/bursts", audio, ctype="application/octet-stream", accept=(202,),
            headers={
                "X-Device-JWS": jws,
                "X-Device-Id": self.device_id,
                "X-Session-Id": session_id,
            },
        )
        return json.loads(body)

    def send_soh(self, fields: dict, *, captured_ms: int | None = None) -> dict:
        """Send a State-of-Health heartbeat: a signed JSON object of whatever
        telemetry you want the operator to see (battery, temps, network, firmware
        version, a GPS fix / location status, ...). No audio. `device_id`, `v`,
        `type` and `captured_ms` are added for you. Cadence: `soh_interval_s` from
        get_config() (default 60 s)."""
        if not self.device_id:
            raise PipelineError("device_id unknown — enroll() and become active first")
        envelope = {
            "v": 1,
            "type": "soh",
            "device_id": self.device_id,
            "captured_ms": int(captured_ms if captured_ms is not None else time.time() * 1000),
            **fields,
        }
        jws = bp.sign_compact(self._key, self._header("soh"), envelope)
        _, body = self._post("/v1/soh", jws.encode(), ctype="application/jose", accept=(202,))
        return json.loads(body)

    # ---- internals ---------------------------------------------------------

    def _header(self, typ: str) -> dict:
        return {"alg": "ES256", "typ": typ, "kid": self.kid}

    def _read_azure_jws(self, body: bytes) -> dict:
        """Decode an Azure-signed response. If an azure_public_key was pinned, VERIFY
        the signature first (rejecting tampering); otherwise decode-only with a
        warning so a first integration still works."""
        jws = body.decode("ascii", "replace").strip()
        if self.azure_public_key is not None:
            return bp.verify_compact(jws, self.azure_public_key)
        # Unverified decode — acceptable ONLY for an initial test.
        import sys
        print("WARNING: azure_public_key not pinned; response NOT verified", file=sys.stderr)
        return json.loads(bp.b64url_decode(jws.split(".")[1]))

    def _post(self, path: str, data: bytes, *, ctype: str,
              accept: tuple[int, ...] = (200, 202), headers: dict | None = None,
              retries: int = 3) -> tuple[int, bytes]:
        # Retry transient failures (TLS/DNS/timeout, connection reset, 5xx) with
        # exponential backoff — a single network blip must not kill enrollment
        # polling or a streaming loop. A 4xx (other than the accepted codes) is
        # fatal and raises immediately.
        last: Exception | None = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(self.base_url + path, data=data, method="POST")
            req.add_header("Content-Type", ctype)
            for k, v in (headers or {}).items():
                req.add_header(k, v)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                body = exc.read()
                if exc.code in accept:  # e.g. 202 pending / 403 rejected carry a body
                    return exc.code, body
                if not (500 <= exc.code < 600 and attempt < retries):
                    raise PipelineError(
                        f"{path} -> HTTP {exc.code}: {body.decode('utf-8', 'replace')}") from exc
                last = exc  # transient 5xx — retry
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt >= retries:
                    raise PipelineError(
                        f"{path} -> network error after {attempt + 1} tries: {exc}") from exc
                last = exc  # transient network error (DNS/TLS/timeout) — retry
            time.sleep(min(8.0, 0.5 * 2 ** attempt))  # 0.5, 1, 2, 4 …
        raise PipelineError(f"{path} -> failed after {retries + 1} tries: {last}")


def _nonce() -> str:
    return secrets.token_urlsafe(24)


def _exists(path: str) -> bool:
    import os
    return os.path.isfile(path)
