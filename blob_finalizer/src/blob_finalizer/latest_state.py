"""Timestamp-CAS updates for Redis's non-durable latest sensor views."""

from __future__ import annotations

import json
import time
from typing import Any, Mapping


_CAS_JSON_LUA = r"""
local existing = redis.call('HGET', KEYS[1], ARGV[1])
if existing then
  local ok, decoded = pcall(cjson.decode, existing)
  if not ok or type(decoded) ~= 'table' then
    return {'malformed', ''}
  end
  local old_ms = decoded[ARGV[4]]
  if old_ms == nil and ARGV[5] ~= '' then old_ms = decoded[ARGV[5]] end
  if old_ms == nil and ARGV[6] ~= '' then old_ms = decoded[ARGV[6]] end
  if old_ms == nil then
    return {'unknown_time', ''}
  end
  old_ms = tonumber(old_ms)
  if old_ms == nil then
    return {'malformed_time', ''}
  end
  if old_ms > tonumber(ARGV[2]) then
    return {'stale', tostring(old_ms)}
  end
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
return {'updated', ARGV[2]}
"""


class RedisLatestState:
    """Update operational latest-value hashes without historical regression.

    Existing values with unknown or malformed timestamps fail closed.  They are
    never overwritten merely because the Blob source is old or its predecessor
    used a shape the Finalizer cannot safely order.
    """

    def __init__(
        self,
        redis_client: Any,
        *,
        soh_key: str = "sensors:soh",
        audio_key: str = "sensors:audio",
        metadata_key: str = "sensors:gov_meta",
        clock_ms=None,
    ) -> None:
        self._redis = redis_client
        self.soh_key = soh_key
        self.audio_key = audio_key
        self.metadata_key = metadata_key
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    @staticmethod
    def _text(value: Any) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    def _cas(
        self,
        key: str,
        device_id: str,
        captured_ms: int,
        value: Mapping[str, Any],
        *timestamp_fields: str,
    ) -> bool:
        if not device_id or not isinstance(captured_ms, int):
            raise ValueError("latest-state CAS requires device_id and captured_ms")
        fields = list(timestamp_fields[:3])
        fields.extend([""] * (3 - len(fields)))
        result = self._redis.eval(
            _CAS_JSON_LUA,
            1,
            key,
            device_id,
            captured_ms,
            json.dumps(value, separators=(",", ":"), sort_keys=True),
            *fields,
        )
        return bool(result) and self._text(result[0]) == "updated"

    def update_soh(self, device_id: str, record: Mapping[str, Any]) -> bool:
        captured_ms = record.get("captured_ms") or record.get("sohReportedAtMs")
        if not isinstance(captured_ms, int):
            raise ValueError("SOH record has no captured timestamp")
        # Redis keeps the current receiver/phone camelCase view. Cosmos and the
        # manifest retain their durable id/device/captured_ms index fields.
        latest = {
            key: value for key, value in record.items()
            if key not in {"id", "device_id", "captured_ms"}
        }
        return self._cas(
            self.soh_key,
            device_id,
            captured_ms,
            latest,
            "sohReportedAtMs",
            "captured_ms",
        )

    def update_audio(
        self,
        device_id: str,
        *,
        captured_ms: int,
        received_ms: int,
        site: str,
        origin: str,
        sample_rate: int,
        ring: str,
        latitude: Any,
        longitude: Any,
        altitude: Any,
    ) -> bool:
        def text(value: Any) -> str:
            return "" if value is None else str(value)

        record = {
            "last_ms": captured_ms,
            "recv_ms": received_ms,
            "site": site,
            "origin": origin,
            "sample_rate": str(sample_rate),
            "lat": text(latitude),
            "lon": text(longitude),
            "alt": text(altitude),
            "ring": ring,
        }
        return self._cas(
            self.audio_key, device_id, captured_ms, record, "last_ms"
        )

    def update_metadata(
        self,
        device_id: str,
        *,
        captured_ms: int,
        metadata: Mapping[str, Any],
    ) -> bool:
        record = {
            "meta": dict(metadata),
            "captured_ms": captured_ms,
            "recv_ms": int(self._clock_ms()),
        }
        return self._cas(
            self.metadata_key,
            device_id,
            captured_ms,
            record,
            "captured_ms",
        )
