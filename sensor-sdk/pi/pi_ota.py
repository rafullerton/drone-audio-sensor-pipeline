"""Over-the-air update for the Pi sensor kit.

Consumes the OTA descriptor that rides in the Azure-signed device-config
(`ingest/src/ingest/enrollment.py`), the same channel the phone fleet uses:

    "ota": {"version_code": <int>, "url": "<https url>", "sha256": "<hex>"}

The device compares the version itself and installs only when the descriptor is
NEWER than what is running.

SECURITY — WHY PINNING IS MANDATORY HERE
----------------------------------------
An OTA descriptor is a remote-code-execution primitive: it names a URL whose
contents this process will unpack and execute as root. The only thing that makes
that safe is that the descriptor arrives inside an **Azure-signed** config that
the device verifies against a **pinned** public key.

`SensorClient` decodes an unverified response when `azure_public_key` is not set
(deliberately, so a first integration can be brought up). That is fine for
reading `capture_enabled`. It is NOT fine for OTA — an unverified descriptor
means anyone who can intercept the response chooses what code runs on the sensor.

So: **OTA refuses to install unless the Azure key is pinned.** It logs loudly and
does nothing. Do not "temporarily" remove that check.

The `sha256` is an integrity check on the payload, not an authenticity one — it
is only as trustworthy as the signed descriptor that carried it. Both are needed.

LAYOUT — WHY CODE LIVES UNDER /var/lib
---------------------------------------
    /opt/drone-sensor/venv                  the interpreter, never updated OTA
    /var/lib/drone-sensor/releases/<vc>/    one directory per version
    /var/lib/drone-sensor/current           symlink -> the active release

systemd runs `…/current/pi_sensor.py` with `ProtectSystem=strict` and
`ReadWritePaths=/var/lib/drone-sensor`, so the service can rewrite its own code
without /opt being writable. Activation is an atomic symlink rename: the sensor
is never running a half-copied tree, and rollback is the same rename backwards.

FAILURE HANDLING
----------------
A new release is PROVISIONAL until it proves itself by delivering one SoH
heartbeat. Until then a marker file records the attempt count. If the daemon
restarts MAX_ATTEMPTS times without ever confirming — a crash loop, a syntax
error, a bad dependency — the next start rolls back to the previous release and
pins itself there. A sensor that bricks itself on a bad push is not recoverable
without a site visit, so this path matters more than the happy one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request

LOG = logging.getLogger("drone-sensor.ota")

MAX_ATTEMPTS = 3          # restarts without confirmation before rolling back
DOWNLOAD_TIMEOUT_S = 300
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
REQUIRED_MEMBER = "pi_sensor.py"


class OtaError(RuntimeError):
    pass


class OtaManager:
    def __init__(self, state_root: str, current_version_code: int) -> None:
        self.root = state_root
        self.releases = os.path.join(state_root, "releases")
        self.current_link = os.path.join(state_root, "current")
        self.marker = os.path.join(state_root, "ota-pending.json")
        self.pin = os.path.join(state_root, "ota-pinned.json")
        self.version_code = current_version_code
        os.makedirs(self.releases, exist_ok=True)

    # -- boot-time reconciliation -----------------------------------------

    def on_start(self) -> None:
        """Called once at daemon start, BEFORE anything can fail.

        Counts this boot against a provisional release. Past the limit we assume
        the new code cannot run and revert.
        """
        marker = self._read_json(self.marker)
        if not marker:
            return
        attempts = int(marker.get("attempts", 0)) + 1
        marker["attempts"] = attempts
        self._write_json(self.marker, marker)
        LOG.warning("running PROVISIONAL release %s (attempt %d/%d) — will confirm "
                    "on the first successful SoH", marker.get("to_version"),
                    attempts, MAX_ATTEMPTS)
        if attempts > MAX_ATTEMPTS:
            LOG.error("release %s failed to confirm after %d attempts — ROLLING BACK "
                      "to %s", marker.get("to_version"), MAX_ATTEMPTS,
                      marker.get("from_release"))
            self.rollback(marker)

    def confirm(self) -> None:
        """Called after the first SoH lands. Promotes the provisional release."""
        marker = self._read_json(self.marker)
        if not marker:
            return
        LOG.info("release %s CONFIRMED (SoH delivered) — keeping it",
                 marker.get("to_version"))
        self._unlink(self.marker)
        old = marker.get("from_release")
        # Keep exactly one previous release for a manual revert; drop the rest.
        if old and os.path.isdir(old):
            for name in sorted(os.listdir(self.releases)):
                path = os.path.join(self.releases, name)
                if path not in (old, os.path.realpath(self.current_link)):
                    shutil.rmtree(path, ignore_errors=True)

    def rollback(self, marker: dict) -> None:
        target = marker.get("from_release")
        if not target or not os.path.isdir(target):
            LOG.error("cannot roll back: previous release %r is gone. Pinning to "
                      "stop the loop; this sensor needs a manual reinstall.", target)
            self._write_json(self.pin, {"reason": "rollback target missing",
                                        "at": int(time.time())})
            self._unlink(self.marker)
            return
        self._activate(target)
        self._unlink(self.marker)
        # Pin so the same bad version is not immediately re-fetched from a config
        # that still advertises it — otherwise the sensor loops install/rollback.
        self._write_json(self.pin, {"rejected_version": marker.get("to_version"),
                                    "at": int(time.time())})
        LOG.error("rolled back to %s and PINNED — remove %s to allow OTA again",
                  target, self.pin)
        self._restart()

    # -- update ------------------------------------------------------------

    def maybe_update(self, descriptor: dict, *, verified: bool) -> bool:
        """Act on an `ota` descriptor. Returns True if an update was staged and a
        restart is imminent."""
        if not isinstance(descriptor, dict):
            return False
        try:
            want = int(descriptor.get("version_code") or 0)
        except (TypeError, ValueError):
            return False
        url, sha = descriptor.get("url"), (descriptor.get("sha256") or "").lower()

        if want <= self.version_code:
            return False
        if not verified:
            LOG.error("OTA to version_code %d OFFERED but the Azure public key is "
                      "NOT pinned — refusing. An unverified descriptor is a remote "
                      "code execution path. Set azure_public_key_pem to enable OTA.",
                      want)
            return False
        if not url or not url.lower().startswith("https://"):
            LOG.error("OTA descriptor has no https url — ignoring")
            return False
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            LOG.error("OTA descriptor sha256 is not a 64-char hex digest — ignoring")
            return False
        pinned = self._read_json(self.pin)
        if pinned:
            LOG.warning("OTA available (v%d) but this sensor is PINNED after a failed "
                        "update (%s). Remove %s to re-enable.", want,
                        pinned.get("rejected_version"), self.pin)
            return False

        LOG.info("OTA: v%d available (running v%d) — downloading",
                 want, self.version_code)
        # This function owns the scratch directory and deletes exactly it. Do not
        # derive the cleanup target from the returned bundle path — if a download
        # ever hands back a path outside its own scratch dir, a dirname-based
        # rmtree would delete whatever contains it (including the state root).
        scratch = tempfile.mkdtemp(prefix="ota-", dir=self.root)
        try:
            bundle = self._download(url, sha, scratch)
            release = self._unpack(bundle, want)
            self._verify_release(release)
        except OtaError as exc:
            LOG.error("OTA v%d failed before activation (nothing changed): %s", want, exc)
            return False
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

        previous = os.path.realpath(self.current_link) if os.path.islink(self.current_link) else ""
        self._write_json(self.marker, {
            "to_version": want, "from_version": self.version_code,
            "from_release": previous, "attempts": 0, "at": int(time.time()),
        })
        self._activate(release)
        LOG.info("OTA v%d activated — restarting into it", want)
        self._restart()
        return True

    # -- steps -------------------------------------------------------------

    def _download(self, url: str, sha256_hex: str, scratch: str) -> str:
        path = os.path.join(scratch, "bundle.tar.gz")
        digest = hashlib.sha256()
        total = 0
        try:
            with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_S) as resp, \
                    open(path, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_BUNDLE_BYTES:
                        raise OtaError(f"bundle exceeds {MAX_BUNDLE_BYTES} bytes")
                    digest.update(chunk)
                    out.write(chunk)
        except OtaError:
            raise
        except Exception as exc:
            raise OtaError(f"download failed: {exc}") from exc
        got = digest.hexdigest()
        if got != sha256_hex:
            raise OtaError(f"sha256 mismatch: descriptor {sha256_hex}, payload {got}")
        LOG.info("OTA: downloaded %.1f kB, sha256 verified", total / 1024)
        return path

    def _unpack(self, bundle: str, version: int) -> str:
        dest = os.path.join(self.releases, str(version))
        shutil.rmtree(dest, ignore_errors=True)
        os.makedirs(dest, exist_ok=True)
        staging = tempfile.mkdtemp(prefix="unpack-", dir=self.root)
        try:
            with tarfile.open(bundle, "r:gz") as tar:
                for member in tar.getmembers():
                    # Refuse absolute paths and ../ escapes — a malicious or simply
                    # malformed archive must not write outside the release dir.
                    name = member.name
                    if name.startswith("/") or ".." in name.split("/"):
                        raise OtaError(f"unsafe path in bundle: {name!r}")
                    if member.issym() or member.islnk():
                        raise OtaError(f"links not allowed in bundle: {name!r}")
                try:
                    # Python 3.12+ wants an explicit filter; 'data' also strips
                    # ownership and special files. Our own member scan above stays
                    # as the guard for older interpreters that lack the argument.
                    tar.extractall(staging, filter="data")
                except TypeError:
                    tar.extractall(staging)
            src = self._bundle_root(staging)
            for name in os.listdir(src):
                s, d = os.path.join(src, name), os.path.join(dest, name)
                shutil.copytree(s, d) if os.path.isdir(s) else shutil.copy2(s, d)
        except OtaError:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(dest, ignore_errors=True)
            raise OtaError(f"unpack failed: {exc}") from exc
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return dest

    @staticmethod
    def _bundle_root(staging: str) -> str:
        """Locate the directory holding the kit inside an extracted bundle.

        Anchors on the presence of pi_sensor.py rather than counting top-level
        entries. Archives are not reliably clean: BSD/macOS tar writes an
        AppleDouble `._name` sibling next to each entry, which made a
        "exactly one top-level directory" test fail and silently produce a
        release directory with no pi_sensor.py in it.
        """
        if os.path.isfile(os.path.join(staging, REQUIRED_MEMBER)):
            return staging
        for name in sorted(os.listdir(staging)):
            cand = os.path.join(staging, name)
            if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, REQUIRED_MEMBER)):
                return cand
        raise OtaError(f"bundle contains no {REQUIRED_MEMBER} at its root or one level down")

    def _verify_release(self, release: str) -> None:
        """Cheap pre-flight so an obviously broken bundle never becomes active.
        Catches a truncated archive or a syntax error — not a logic bug, which is
        what the confirm/rollback cycle is for."""
        entry = os.path.join(release, REQUIRED_MEMBER)
        if not os.path.isfile(entry):
            raise OtaError(f"bundle has no {REQUIRED_MEMBER}")
        proc = subprocess.run(
            [os.sys.executable, "-m", "compileall", "-q", release],
            capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise OtaError(f"bundle fails to compile: {proc.stdout[-300:]}{proc.stderr[-300:]}")

    def _activate(self, release: str) -> None:
        """Atomic symlink swap: create then rename over. os.replace on a symlink is
        atomic, so the daemon can never observe a missing `current`."""
        tmp = self.current_link + ".new"
        self._unlink(tmp)
        os.symlink(release, tmp)
        os.replace(tmp, self.current_link)

    def _restart(self) -> None:
        """Exit and let systemd (Restart=always) bring the new code up. Preferred
        over `systemctl restart` from inside the unit, which asks systemd to stop
        the process that is issuing the request."""
        LOG.info("exiting for restart into the new release")
        os._exit(0)

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _read_json(path: str) -> dict:
        try:
            with open(path) as fh:
                return json.load(fh)
        except Exception:
            return {}

    @staticmethod
    def _write_json(path: str, obj: dict) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(obj, fh)
        os.replace(tmp, path)

    @staticmethod
    def _unlink(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    def soh(self) -> dict:
        marker = self._read_json(self.marker)
        pinned = self._read_json(self.pin)
        out = {
            "appVersionCode": self.version_code,
            "otaProvisional": bool(marker),
            "otaPinned": bool(pinned),
        }
        if marker:
            out["otaPendingVersion"] = marker.get("to_version")
            out["otaAttempts"] = marker.get("attempts")
            out["otaPhase"] = "provisional"
        elif pinned:
            out["otaRejectedVersion"] = pinned.get("rejected_version")
            out["otaPhase"] = "pinned"
            out["otaError"] = pinned.get("reason", "rolled back after failed update")
        else:
            out["otaPhase"] = "idle"
        return out
