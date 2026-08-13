"""ota_converge — keep the Patrick Bonded phone fleet on the target APK version.

Runs as a scheduled Container Apps Job (cron). ONE pass per run, then exits — the
cron schedules repetition (same shape as device-registry-sync / tier_sync).

Each pass:
  1. Read the target from Cosmos ``device_config["_ota_target:<site>"]``
     = {version_code, version_name, sha256, blob}. Set it with
     ``scripts/ota_set_target.py`` when a new APK is released ("upload new version").
  2. Mint a FRESH short read SAS for the shared master blob (keeps the download URL
     valid without a long-lived token — the SAS-hygiene lesson from ota_push).
  3. Enumerate the site's Bonded phones (device_keys site==SITE, minus Stillhouse
     units, minus the target/counter docs).
  4. For each phone BELOW target: (re)write ``device_config[dev].ota`` with the
     fresh SAS so it updates on its next config poll. A phone AT/ABOVE target has
     its stale ota descriptor cleared. OFFLINE phones are left with a fresh
     descriptor and otherwise ignored — they converge whenever they reconnect.
  5. FAILURE flag: a phone that is CONNECTED (recent SoH) and has held a valid
     descriptor longer than the grace window but is STILL below target = a real
     failed update. Logged at WARNING and written to ``sensors:ota_status`` for the
     admin. (An offline phone is never a failure — "don't worry until reconnect.")

Auth mirrors tier_sync: Cosmos via managed identity (DefaultAzureCredential +
AZURE_CLIENT_ID = the ingest identity, account-scoped Cosmos Data Contributor);
blob SAS via the storage account key; Redis via URL+key.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time

import redis
from azure.cosmos import CosmosClient
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobSasPermissions, generate_blob_sas

logging.basicConfig(level=getattr(logging, os.environ.get("OTA_LOG_LEVEL", "INFO")),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("azure").setLevel(logging.WARNING)
log = logging.getLogger("ota_converge")

COSMOS_EP = os.environ["OTA_COSMOS_ENDPOINT"]
COSMOS_DB = os.environ.get("OTA_COSMOS_DATABASE", "drone")
REDIS_HOST = os.environ.get("OTA_REDIS_HOST", "drone-audio-redis-mchmr.redis.cache.usgovcloudapi.net")
REDIS_PORT = int(os.environ.get("OTA_REDIS_PORT", "6380"))
REDIS_KEY = os.environ["OTA_REDIS_KEY"]
SOH_HASH = os.environ.get("OTA_SOH_HASH", "sensors:soh")
STATUS_HASH = os.environ.get("OTA_STATUS_HASH", "sensors:ota_status")
STORAGE = os.environ["OTA_STORAGE_ACCOUNT"]
STORAGE_KEY = os.environ["OTA_STORAGE_KEY"]
BLOB_SUFFIX = os.environ.get("OTA_BLOB_SUFFIX", "core.usgovcloudapi.net")
APKS_CONTAINER = os.environ.get("OTA_APKS_CONTAINER", "apks")
SITE = os.environ.get("OTA_SITE", "Patrick")
# Device ids to NEVER target — non-Bonded units at this site (e.g. a Stillhouse S8,
# different app/package). The SoH "SH ..." check below only catches ONLINE ones;
# this covers offline ones too.
EXCLUDE = {x.strip() for x in os.environ.get("OTA_EXCLUDE", "").split(",") if x.strip()}


def _is_bonded(app_version: str) -> bool:
    """True only for the Bonded phone app's own version strings.

    Bonded reports "Bonded <maj>.<min>" (4.x, the unified edge app) or the legacy
    flat "Gen 3.<n>". Everything else at a site — "SH 1.x" (Stillhouse),
    "GG 1.x" (Gauger), "pi-kit-1.x" (the Raspberry Pi kit), or any partner sensor
    built on the SDK — is a DIFFERENT package and must never be handed this APK.
    """
    v = app_version.strip().lower()
    return v.startswith("bonded ") or v.startswith("gen ")
SAS_HOURS = int(os.environ.get("OTA_SAS_HOURS", "24"))
# A phone whose SoH is fresher than this is "connected". Older => offline (ignore).
CONNECTED_S = int(os.environ.get("OTA_CONNECTED_S", "900"))
# Grace after the descriptor is set before a still-below-target CONNECTED phone
# counts as a failed update (covers download + install + restart time).
GRACE_S = int(os.environ.get("OTA_GRACE_S", "1800"))


def _now_ms() -> int:
    return int(time.time() * 1000)


class Converge:
    def __init__(self) -> None:
        cred = DefaultAzureCredential()
        db = CosmosClient(COSMOS_EP, credential=cred).get_database_client(COSMOS_DB)
        self._cfg = db.get_container_client("device_config")   # pk /device_id
        self._keys = db.get_container_client("device_keys")    # pk /kid
        self._r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, password=REDIS_KEY,
                              ssl=True, decode_responses=True, socket_timeout=20)

    # ---- inputs ----
    def _target(self) -> dict | None:
        try:
            t = self._cfg.read_item(f"_ota_target:{SITE}", partition_key=f"_ota_target:{SITE}")
        except Exception:
            return None
        if not t.get("version_code") or not t.get("blob"):
            return None
        return t

    def _fresh_url(self, blob: str) -> str:
        expiry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=SAS_HOURS)
        sas = generate_blob_sas(
            account_name=STORAGE, container_name=APKS_CONTAINER, blob_name=blob,
            account_key=STORAGE_KEY, permission=BlobSasPermissions(read=True), expiry=expiry,
        )
        # Hand-built URL — never %2F-encode the path (ota_push lesson).
        return f"https://{STORAGE}.blob.{BLOB_SUFFIX}/{APKS_CONTAINER}/{blob}?{sas}"

    def _bonded_devices(self) -> list[str]:
        """Site's BONDED phones only — bookkeeping docs, excluded ids and any
        non-Bonded software at this site are dropped.

        This is an ALLOWLIST on the SoH `appVersion` ("Bonded 4.x" / "Gen 3.x"),
        not a denylist. It used to skip only Stillhouse ("SH ..."), which meant any
        NEW kind of sensor enrolled at the site was silently armed with the Android
        APK: the Raspberry Pi kit PATRICK-023 ("pi-kit-1.1.0") was handed an 86 MB
        `com.dronesensor.app` APK as its OTA target, which its updater would have
        downloaded on every config poll and never been able to install. Any sensor
        whose software we cannot positively identify as Bonded is left alone —
        an unknown device gets no OTA rather than the wrong one.

        A device with NO SoH yet is still included: that is a freshly enrolled phone
        which must be armed before it ever reports (the original behaviour).
        """
        rows = self._keys.query_items(
            "SELECT DISTINCT c.device_id, c.site FROM c WHERE c.site=@s",
            parameters=[{"name": "@s", "value": SITE}], enable_cross_partition_query=True)
        soh = self._r.hgetall(SOH_HASH)
        out = []
        for d in rows:
            dev = d.get("device_id") or ""
            if not dev or dev.startswith("_") or dev in EXCLUDE:
                continue
            v = soh.get(dev)
            if v:
                try:
                    av = str(json.loads(v).get("appVersion", "")).strip()
                except Exception:
                    av = ""
                if av and not _is_bonded(av):
                    continue   # Stillhouse / Gauger / pi-kit / anything else — not our package
            out.append(dev)
        return sorted(set(out))

    def _soh(self, dev: str) -> dict:
        v = self._r.hget(SOH_HASH, dev)
        try:
            return json.loads(v) if v else {}
        except Exception:
            return {}

    # ---- pass ----
    def run(self) -> None:
        t = self._target()
        if not t:
            log.info("no _ota_target:%s set (use scripts/ota_set_target.py) — nothing to do", SITE)
            return
        tvc, tname, tsha, blob = int(t["version_code"]), t.get("version_name", ""), t.get("sha256", ""), t["blob"]
        url = self._fresh_url(blob)
        devices = self._bonded_devices()
        log.info("converge %s -> target vc=%d (%s) across %d phones", SITE, tvc, tname, len(devices))

        now = _now_ms()
        set_n = clear_n = uptodate = offline = fail_n = 0
        for dev in devices:
            d = self._soh(dev)
            cur = int(d.get("appVersionCode") or 0)
            soh_age = (now - int(float(d.get("captured_ms", 0)))) / 1000 if d.get("captured_ms") else 1e12
            connected = soh_age < CONNECTED_S
            try:
                doc = self._cfg.read_item(dev, partition_key=dev)
            except Exception:
                doc = {"id": dev, "device_id": dev, "config_version": 0}

            if cur >= tvc:                       # at/above target — clear stale descriptor
                uptodate += 1
                if "ota" in doc:
                    doc.pop("ota", None); doc["config_version"] = int(doc.get("config_version", 0)) + 1
                    self._cfg.upsert_item(doc); clear_n += 1
                self._r.hdel(STATUS_HASH, dev)
                continue

            ota = doc.get("ota") or {}
            had_target = int(ota.get("version_code") or 0) == tvc
            set_ms = int(ota.get("pinned_ms") or 0)
            # (re)write the descriptor with a fresh SAS
            doc["ota"] = {"version_code": tvc, "version_name": tname, "url": url, "sha256": tsha,
                          "pinned_ms": set_ms if had_target else now}
            doc["config_version"] = int(doc.get("config_version", 0)) + 1
            self._cfg.upsert_item(doc); set_n += 1

            if not connected:                    # offline — converge on reconnect, no worry
                offline += 1
                self._r.hset(STATUS_HASH, dev, json.dumps(
                    {"state": "pending-offline", "target": tvc, "current": cur, "soh_age_s": int(soh_age)}))
                continue
            # connected + below target: failed update only after the grace window
            held_s = (now - (set_ms if had_target else now)) / 1000
            if had_target and held_s > GRACE_S:
                fail_n += 1
                log.warning("UPDATE FAILING %s: connected, held vc=%d descriptor %.0fs but still on vc=%d",
                            dev, tvc, held_s, cur)
                self._r.hset(STATUS_HASH, dev, json.dumps(
                    {"state": "FAILED", "target": tvc, "current": cur, "held_s": int(held_s), "at_ms": now}))
            else:
                self._r.hset(STATUS_HASH, dev, json.dumps(
                    {"state": "updating", "target": tvc, "current": cur, "held_s": int(held_s)}))
        log.info("pass done: set=%d cleared=%d uptodate=%d offline=%d FAILING=%d",
                 set_n, clear_n, uptodate, offline, fail_n)


if __name__ == "__main__":
    Converge().run()
