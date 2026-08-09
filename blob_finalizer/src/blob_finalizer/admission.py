"""Bounded, retry-idempotent admission of recent Blob intervals to Redis.

Archive publication is independent of this module.  It accepts only intervals
that may still be useful to the live detector plane and returns an explicit
disposition for the durable source ledger.  Redis server time, deterministic
event keys, token accounting, the final eligibility check, and ``XADD`` all
participate in one Lua transaction, so a worker crash cannot create a second
detector event on retry.
"""

from __future__ import annotations

import collections
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Protocol


class AdmissionError(RuntimeError):
    pass


class AdmissionDeferred(AdmissionError):
    """The source remains durable but live delivery needs a later retry."""


class Disposition(str, Enum):
    PUBLISHED = "redis_published"
    DUPLICATE = "redis_duplicate"
    ARCHIVE_ONLY_AGE = "archive_only_age"
    ARCHIVE_ONLY_INVALID_TIME = "archive_only_invalid_time"
    ARCHIVE_ONLY_FUTURE_TIME = "archive_only_future_time"
    EXPIRED_WHILE_WAITING = "expired_while_waiting"
    DEFERRED_HEADROOM = "deferred_headroom"
    DEFERRED_INFLIGHT = "deferred_inflight"


@dataclass(frozen=True)
class LiveEvent:
    """Trusted server-side event ready for detector-ring publication."""

    stream: str
    maxlen: int
    device_id: str
    captured_ms: int | None
    sample_rate: int
    duration_ms: int
    audio: bytes
    event_id: str
    source_id: str
    source_sha256: str
    source_channel: int
    source_offset_samples: int
    site: str = ""
    origin: str = "gov"
    seq: int = 0
    lat: str = ""
    lon: str = ""
    alt: str = ""
    codec: str = "flac"
    extra_fields: Mapping[str, str | bytes | int | float] = field(default_factory=dict)

    @property
    def eligible_until_ms(self) -> int | None:
        return None if self.captured_ms is None else self.captured_ms + 1_800_000

    def fields(self, *, eligible_until_ms: int) -> dict[str, str | bytes]:
        """Return the additive trusted Redis contract.

        Callers cannot override identity or durability fields through
        ``extra_fields``.  Sensors never directly supply this object.
        """
        values: dict[str, str | bytes] = {
            "schema_version": "2",
            "archive_mode": "blob_source",
            "source_id": self.source_id,
            "source_sha256": self.source_sha256,
            "source_channel": str(self.source_channel),
            "source_offset_samples": str(self.source_offset_samples),
            "event_id": self.event_id,
            "message_id": self.event_id,
            "eligible_until_ms": str(eligible_until_ms),
            "device_id": self.device_id,
            "captured_ms": str(self.captured_ms),
            "sample_rate": str(self.sample_rate),
            "duration_ms": str(self.duration_ms),
            "codec": self.codec,
            "audio": self.audio,
            "site": self.site,
            "origin": self.origin,
            "seq": str(self.seq),
            "lat": self.lat,
            "lon": self.lon,
            "alt": self.alt,
            "transport": "blob-finalizer",
        }
        protected = set(values)
        for key, value in self.extra_fields.items():
            if key in protected:
                continue
            values[str(key)] = value if isinstance(value, bytes) else str(value)
        return values


@dataclass(frozen=True)
class AdmissionResult:
    event_id: str
    disposition: Disposition
    stream: str
    redis_id: str = ""
    waited_ms: int = 0
    reason: str = ""

    @property
    def settled(self) -> bool:
        return self.disposition not in {
            Disposition.DEFERRED_HEADROOM,
            Disposition.DEFERRED_INFLIGHT,
        }


class HeadroomProbe(Protocol):
    def __call__(self, stream: str) -> tuple[bool, str]: ...


@dataclass(frozen=True)
class ConsumerGroupHeadroomRule:
    """One required consumer-group health check for an admission stream.

    ``admission_stream`` is the stream the finalizer is about to publish to.
    ``stream`` and ``group`` identify either a consumer on that ring or a
    downstream detector/validator queue that must also have capacity.  The
    ceilings are deliberately strict: reaching either ceiling means there is
    no headroom for another Blob-derived live interval.
    """

    admission_stream: str
    stream: str
    group: str
    max_pending: int
    max_lag_ms: int

    def __post_init__(self) -> None:
        for name in ("admission_stream", "stream", "group"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"consumer headroom {name} must be non-empty")
            if value != value.strip():
                raise ValueError(
                    f"consumer headroom {name} must not have surrounding whitespace"
                )
        for name in ("max_pending", "max_lag_ms"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"consumer headroom {name} must be a positive integer")


def _info_value(row: Mapping[Any, Any], name: str) -> Any:
    if name in row:
        return row[name]
    encoded = name.encode()
    if encoded in row:
        return row[encoded]
    raise KeyError(name)


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="strict")
    return str(value)


def _stream_id_ms(value: Any) -> int:
    text = _text(value)
    first, separator, second = text.partition("-")
    if not separator or not first.isdigit() or not second.isdigit():
        raise ValueError(f"invalid Redis stream id {text!r}")
    return int(first)


class RedisHeadroom:
    """Redis-6-compatible, fail-closed consumer-plane headroom probe.

    Ring length is not backlog: acknowledged stream entries remain until
    ``MAXLEN`` trimming.  For every configured consumer group this probe reads
    Redis 6's ``XINFO GROUPS`` fields, checks the PEL ``pending`` count, and
    compares ``last-delivered-id`` with the stream's latest ID from
    ``XREVRANGE``.  Redis 7's optional ``lag`` field is intentionally not used.

    An admission stream without rules, a missing required group, malformed
    metadata, or any Redis error all fail closed.  The durable source remains
    available for a later retry (or the interval ages into archive-only).
    """

    def __init__(
        self,
        redis_client: Any,
        rules: Iterable[ConsumerGroupHeadroomRule],
    ) -> None:
        self._redis = redis_client
        grouped: dict[str, list[ConsumerGroupHeadroomRule]] = {}
        identities: set[tuple[str, str, str]] = set()
        for rule in rules:
            if not isinstance(rule, ConsumerGroupHeadroomRule):
                raise TypeError("RedisHeadroom rules must be ConsumerGroupHeadroomRule")
            identity = (rule.admission_stream, rule.stream, rule.group)
            if identity in identities:
                raise ValueError(
                    "duplicate consumer headroom rule for "
                    f"{rule.admission_stream}/{rule.stream}/{rule.group}"
                )
            identities.add(identity)
            grouped.setdefault(rule.admission_stream, []).append(rule)
        self._rules = {
            admission_stream: tuple(stream_rules)
            for admission_stream, stream_rules in grouped.items()
        }

    def _group_row(self, rule: ConsumerGroupHeadroomRule) -> Mapping[Any, Any]:
        rows = self._redis.xinfo_groups(rule.stream)
        if not isinstance(rows, (list, tuple)):
            raise ValueError("XINFO GROUPS returned a non-list response")
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("XINFO GROUPS returned a malformed group row")
            if _text(_info_value(row, "name")) == rule.group:
                return row
        raise LookupError(
            f"required consumer group {rule.group!r} is missing on {rule.stream!r}"
        )

    def _probe_rule(
        self, rule: ConsumerGroupHeadroomRule
    ) -> tuple[bool, str]:
        try:
            row = self._group_row(rule)
            pending = int(_info_value(row, "pending"))
            if pending < 0:
                raise ValueError("consumer pending count cannot be negative")
            last_delivered_ms = _stream_id_ms(
                _info_value(row, "last-delivered-id")
            )
            latest = self._redis.xrevrange(
                rule.stream, max="+", min="-", count=1
            )
            if not isinstance(latest, (list, tuple)):
                raise ValueError("XREVRANGE returned a non-list response")
            if latest:
                latest_row = latest[0]
                if not isinstance(latest_row, (list, tuple)) or not latest_row:
                    raise ValueError("XREVRANGE returned a malformed entry")
                latest_ms = _stream_id_ms(latest_row[0])
                lag_ms = max(0, latest_ms - last_delivered_ms)
            elif pending == 0:
                # XGROUP CREATE ... MKSTREAM can leave a valid, empty stream.
                lag_ms = 0
            else:
                raise ValueError("empty stream reports pending consumer entries")
        except Exception as exc:
            return (
                False,
                f"headroom probe failed for {rule.stream}/{rule.group}: {exc}",
            )

        if pending >= rule.max_pending:
            return (
                False,
                f"{rule.stream}/{rule.group} pending at ceiling "
                f"({pending}/{rule.max_pending})",
            )
        if lag_ms >= rule.max_lag_ms:
            return (
                False,
                f"{rule.stream}/{rule.group} delivery lag at ceiling "
                f"({lag_ms}ms/{rule.max_lag_ms}ms)",
            )
        return True, ""

    def __call__(self, stream: str) -> tuple[bool, str]:
        rules = self._rules.get(stream, ())
        if not rules:
            return False, f"no consumer headroom rules configured for {stream}"
        for rule in rules:
            ok, reason = self._probe_rule(rule)
            if not ok:
                return ok, reason
        return True, ""


_ADMIT_LUA = r"""
local tm = redis.call('TIME')
local now_ms = tonumber(tm[1]) * 1000 + math.floor(tonumber(tm[2]) / 1000)
local eligible_until_ms = tonumber(ARGV[1])
if now_ms > eligible_until_ms then
  return {'expired', tostring(now_ms)}
end
if redis.call('EXISTS', KEYS[3]) == 1 then
  return {'duplicate', redis.call('GET', KEYS[3]) or '', tostring(now_ms)}
end

local rate = tonumber(ARGV[2])
local capacity = tonumber(ARGV[3])
local tokens = tonumber(redis.call('HGET', KEYS[2], 'tokens'))
local updated_ms = tonumber(redis.call('HGET', KEYS[2], 'updated_ms'))
if tokens == nil or updated_ms == nil then
  tokens = capacity
else
  tokens = math.min(capacity, tokens + math.max(0, now_ms - updated_ms) * rate / 1000)
end
if tokens < 1 then
  local wait_ms = math.ceil((1 - tokens) * 1000 / rate)
  redis.call('HSET', KEYS[2], 'tokens', tostring(tokens), 'updated_ms', tostring(now_ms))
  redis.call('PEXPIRE', KEYS[2], math.max(60000, math.ceil(capacity * 2000 / rate)))
  return {'wait', tostring(wait_ms), tostring(now_ms)}
end
tokens = tokens - 1

local command = {'XADD', KEYS[1], 'MAXLEN', '~', ARGV[4], '*'}
for i = 6, #ARGV do
  table.insert(command, ARGV[i])
end
local redis_id = redis.call(unpack(command))
redis.call('SET', KEYS[3], redis_id, 'PX', ARGV[5], 'NX')
redis.call('HSET', KEYS[2], 'tokens', tostring(tokens), 'updated_ms', tostring(now_ms))
redis.call('PEXPIRE', KEYS[2], math.max(60000, math.ceil(capacity * 2000 / rate)))
return {'published', redis_id, tostring(now_ms)}
"""


class LiveAdmissionController:
    """Rate-, memory-, time-, and downstream-headroom-bounded publisher."""

    def __init__(
        self,
        redis_client: Any,
        *,
        live_window_ms: int = 1_800_000,
        max_future_skew_ms: int = 300_000,
        rate_per_second: float = 2.0,
        token_capacity: float = 2.0,
        max_inflight: int = 8,
        batch_size: int = 8,
        dedupe_ttl_ms: int = 7_200_000,
        headroom: HeadroomProbe | None = None,
        headroom_poll_ms: int = 250,
        max_wait_ms: int = 30_000,
        token_key: str = "blob-finalizer:live-admission:tokens",
        dedupe_prefix: str = "blob-finalizer:event:",
        clock_ms: Callable[[], int] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if live_window_ms <= 0 or max_future_skew_ms < 0:
            raise ValueError("invalid time-window configuration")
        if rate_per_second <= 0 or token_capacity < 1:
            raise ValueError("rate must be positive and capacity at least one")
        if max_inflight < 1 or batch_size < 1 or dedupe_ttl_ms <= live_window_ms:
            raise ValueError("invalid bounded-admission configuration")
        self._redis = redis_client
        self.live_window_ms = live_window_ms
        self.max_future_skew_ms = max_future_skew_ms
        self.rate_per_second = rate_per_second
        self.token_capacity = token_capacity
        self.batch_size = batch_size
        self.dedupe_ttl_ms = dedupe_ttl_ms
        self.headroom = headroom or (lambda _stream: (True, ""))
        self.headroom_poll_ms = max(1, headroom_poll_ms)
        self.max_wait_ms = max(0, max_wait_ms)
        self.token_key = token_key
        self.dedupe_prefix = dedupe_prefix
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._sleep = sleep or time.sleep
        self._slots = threading.BoundedSemaphore(max_inflight)
        self.counters: collections.Counter[str] = collections.Counter()

    def _now_ms(self) -> int:
        """Prefer Redis time so admission agrees with the atomic final check."""
        try:
            seconds, micros = self._redis.time()
            return int(seconds) * 1000 + int(micros) // 1000
        except Exception:
            return int(self._clock_ms())

    def _precheck(self, event: LiveEvent) -> AdmissionResult | None:
        now = self._now_ms()
        if not isinstance(event.captured_ms, int) or event.captured_ms <= 0:
            return AdmissionResult(
                event.event_id, Disposition.ARCHIVE_ONLY_INVALID_TIME,
                event.stream, reason="missing or malformed capture timestamp",
            )
        if event.captured_ms > now + self.max_future_skew_ms:
            return AdmissionResult(
                event.event_id, Disposition.ARCHIVE_ONLY_FUTURE_TIME,
                event.stream, reason="capture timestamp exceeds future-skew policy",
            )
        if now > event.captured_ms + self.live_window_ms:
            return AdmissionResult(
                event.event_id, Disposition.ARCHIVE_ONLY_AGE, event.stream,
                reason="interval is older than the live window",
            )
        if (
            not event.event_id
            or not event.source_id
            or len(event.source_sha256) != 64
            or event.source_channel < 0
            or event.source_offset_samples < 0
        ):
            raise AdmissionError("trusted immutable source provenance is incomplete")
        return None

    @staticmethod
    def _decode(value: Any) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    def _atomic_attempt(self, event: LiveEvent, eligible_until_ms: int) -> tuple[str, str, int]:
        fields = event.fields(eligible_until_ms=eligible_until_ms)
        flattened: list[str | bytes] = []
        for key, value in fields.items():
            flattened.extend((key, value))
        result = self._redis.eval(
            _ADMIT_LUA,
            3,
            event.stream,
            self.token_key,
            f"{self.dedupe_prefix}{event.event_id}",
            eligible_until_ms,
            self.rate_per_second,
            self.token_capacity,
            event.maxlen,
            self.dedupe_ttl_ms,
            *flattened,
        )
        if not result:
            raise AdmissionError("Redis admission script returned no result")
        status = self._decode(result[0])
        value = self._decode(result[1]) if len(result) > 1 else ""
        server_ms = int(float(self._decode(result[2]))) if len(result) > 2 else self._now_ms()
        return status, value, server_ms

    def admit(self, event: LiveEvent) -> AdmissionResult:
        precheck = self._precheck(event)
        if precheck is not None:
            self.counters[precheck.disposition.value] += 1
            return precheck
        eligible_until = int(event.captured_ms) + self.live_window_ms
        started = self._now_ms()

        # Never queue unbounded work behind local concurrent sources.
        acquire_s = min(
            self.max_wait_ms,
            max(0, eligible_until - started),
        ) / 1000
        if not self._slots.acquire(timeout=acquire_s):
            now = self._now_ms()
            disposition = (
                Disposition.EXPIRED_WHILE_WAITING
                if now > eligible_until else Disposition.DEFERRED_INFLIGHT
            )
            result = AdmissionResult(
                event.event_id, disposition, event.stream,
                waited_ms=max(0, now - started), reason="local in-flight ceiling",
            )
            self.counters[result.disposition.value] += 1
            return result

        try:
            last_reason = ""
            while True:
                now = self._now_ms()
                waited = max(0, now - started)
                if now > eligible_until:
                    result = AdmissionResult(
                        event.event_id,
                        Disposition.EXPIRED_WHILE_WAITING,
                        event.stream,
                        waited_ms=waited,
                        reason=last_reason or "eligibility elapsed before publication",
                    )
                    break
                if waited >= self.max_wait_ms:
                    result = AdmissionResult(
                        event.event_id,
                        Disposition.DEFERRED_HEADROOM,
                        event.stream,
                        waited_ms=waited,
                        reason=last_reason or "bounded admission wait exhausted",
                    )
                    break

                ok, reason = self.headroom(event.stream)
                if not ok:
                    last_reason = reason or "downstream headroom exhausted"
                    delay_ms = min(
                        self.headroom_poll_ms,
                        self.max_wait_ms - waited,
                        max(1, eligible_until - now + 1),
                    )
                    self._sleep(delay_ms / 1000)
                    continue

                status, value, server_ms = self._atomic_attempt(event, eligible_until)
                if status == "published":
                    result = AdmissionResult(
                        event.event_id, Disposition.PUBLISHED, event.stream,
                        redis_id=value, waited_ms=max(0, server_ms - started),
                    )
                    break
                if status == "duplicate":
                    result = AdmissionResult(
                        event.event_id, Disposition.DUPLICATE, event.stream,
                        redis_id=value, waited_ms=max(0, server_ms - started),
                    )
                    break
                if status == "expired":
                    result = AdmissionResult(
                        event.event_id, Disposition.EXPIRED_WHILE_WAITING,
                        event.stream, waited_ms=max(0, server_ms - started),
                        reason="expired in atomic pre-XADD check",
                    )
                    break
                if status != "wait":
                    raise AdmissionError(f"unknown Redis admission status: {status}")
                last_reason = "global publication rate limit"
                wait_ms = max(1, int(float(value)))
                self._sleep(
                    min(wait_ms, self.max_wait_ms - waited,
                        max(1, eligible_until - now + 1)) / 1000
                )
        finally:
            self._slots.release()

        self.counters[result.disposition.value] += 1
        return result

    def admit_ordered(self, events: Iterable[LiveEvent]) -> list[AdmissionResult]:
        """Publish in capture order per source channel, using small batches.

        A deferred result stops that channel's tail: allowing later intervals to
        overtake it would violate capture-order semantics. Other channels may
        continue independently.
        """
        grouped: dict[tuple[str, int], list[LiveEvent]] = collections.defaultdict(list)
        for event in events:
            grouped[(event.source_id, event.source_channel)].append(event)
        results: list[AdmissionResult] = []
        for key in sorted(grouped):
            channel = sorted(
                grouped[key],
                key=lambda e: (
                    e.source_offset_samples,
                    e.captured_ms if e.captured_ms is not None else -1,
                ),
            )
            stop_channel = False
            for offset in range(0, len(channel), self.batch_size):
                if stop_channel:
                    break
                for event in channel[offset:offset + self.batch_size]:
                    result = self.admit(event)
                    results.append(result)
                    if not result.settled:
                        stop_channel = True
                        break
        return results
