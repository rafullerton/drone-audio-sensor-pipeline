#!/usr/bin/env python3
"""Fail-closed Redis retention guard for the schema-v2 archiver cutover.

While both archivers are stopped, XPENDING cannot see entries that were never
delivered to their consumer group. This guard compares each stream's first
retained id with the archiver group's last-delivered id and enforces a hard
operator-supplied deadline. If the first retained id moves past last-delivered,
unread entries have already been trimmed and the cutover must stop.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import redis


DEFAULT_STREAMS = (
    "audio_bursts",
    "audio_segments",
    "audio_bursts_hold",
    "audio_bursts_owa",
)
_MAX_REDIS_IO_TIMEOUT_SECONDS = 5.0


class CutoverUnsafe(RuntimeError):
    """A deadline, missing group, or trim boundary makes cutover unsafe."""


@dataclass(frozen=True)
class StreamStatus:
    stream: str
    length: int
    first_id: str | None
    last_delivered_id: str
    pending: int
    protected_unread_id: str | None


def _field(mapping: dict[Any, Any], name: str, default=None):
    """Handle redis-py response keys across bytes/string/parser versions."""
    for key in (name, name.replace("-", "_"), name.encode()):
        if key in mapping:
            value = mapping[key]
            return value.decode() if isinstance(value, bytes) else value
    return default


def _stream_id(value: str | bytes) -> tuple[int, int]:
    if isinstance(value, bytes):
        value = value.decode()
    milliseconds, sequence = str(value).split("-", 1)
    return int(milliseconds), int(sequence)


def _entry_id(entry) -> str:
    value = entry[0]
    return value.decode() if isinstance(value, bytes) else str(value)


def inspect_stream(
    client, stream: str, group: str, protected_unread_id: str | None = None,
) -> StreamStatus:
    info = client.xinfo_stream(stream)
    groups = client.xinfo_groups(stream)
    group_info = next(
        (row for row in groups if _field(row, "name") == group),
        None,
    )
    if group_info is None:
        raise CutoverUnsafe(f"{stream}: consumer group {group!r} is missing")

    first_entry = _field(info, "first-entry")
    first_id = None
    if first_entry:
        first_id = first_entry[0]
        if isinstance(first_id, bytes):
            first_id = first_id.decode()
    last_id = str(_field(group_info, "last-delivered-id", "0-0"))
    protected = protected_unread_id
    if protected and _stream_id(last_id) < _stream_id(protected):
        exact = client.xrange(stream, min=protected, max=protected, count=1)
        if not exact or _entry_id(exact[0]) != protected:
            raise CutoverUnsafe(
                f"{stream}: first observed unread id {protected} disappeared "
                f"before archiver last-delivered advanced past {last_id}; unread "
                "entries were trimmed"
            )
    elif protected:
        protected = None  # the restarted archiver delivered that boundary

    if protected is None:
        # Redis 6.0 does not support the exclusive "(id" XRANGE syntax. Request
        # inclusively and select the first id strictly newer than last-delivered.
        rows = client.xrange(stream, min=last_id, max="+", count=2)
        protected = next(
            (_entry_id(row) for row in rows
             if _stream_id(_entry_id(row)) > _stream_id(last_id)),
            None,
        )
    return StreamStatus(
        stream=stream,
        length=int(_field(info, "length", 0)),
        first_id=first_id,
        last_delivered_id=last_id,
        pending=int(_field(group_info, "pending", 0)),
        protected_unread_id=protected,
    )


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-url", required=True)
    parser.add_argument("--deadline-epoch", required=True, type=int)
    parser.add_argument(
        "--state-file", required=True,
        help="local JSON file carrying the first observed unread id across checks",
    )
    parser.add_argument("--group", default="archiver")
    parser.add_argument("streams", nargs="*", default=list(DEFAULT_STREAMS))
    return parser.parse_args(argv)


def _remaining_or_raise(deadline_epoch: int) -> float:
    remaining = deadline_epoch - time.time()
    if remaining <= 0:
        raise CutoverUnsafe("cutover deadline expired; restart a safe writer now")
    return remaining


def main(argv=None) -> int:
    args = parse_args(argv)
    remaining = _remaining_or_raise(args.deadline_epoch)

    state_path = Path(args.state_file)
    raw_state = state_path.read_text().strip() if state_path.exists() else ""
    state = json.loads(raw_state) if raw_state else {"group": args.group, "streams": {}}
    if state.get("group") != args.group:
        raise CutoverUnsafe(
            f"state file belongs to group {state.get('group')!r}, not {args.group!r}"
        )

    # A stalled Redis call must not hold the operator past the retention budget.
    # Use a short ceiling and never exceed the time remaining at check start.
    io_timeout = min(_MAX_REDIS_IO_TIMEOUT_SECONDS, remaining)
    client = redis.Redis.from_url(
        args.redis_url,
        # Stream entries contain binary FLAC. Let the small field helpers decode
        # only ids/names; global response decoding fails before XINFO can return.
        decode_responses=False,
        socket_connect_timeout=io_timeout,
        socket_timeout=io_timeout,
    )
    try:
        statuses = [
            inspect_stream(
                client, stream, args.group,
                (state.get("streams") or {}).get(stream),
            )
            for stream in args.streams
        ]
    finally:
        client.close()
    _remaining_or_raise(args.deadline_epoch)
    state["streams"] = {
        status.stream: status.protected_unread_id for status in statuses
    }
    temporary = Path(f"{state_path}.tmp")
    temporary.write_text(json.dumps(state, sort_keys=True))
    os.replace(temporary, state_path)
    remaining = _remaining_or_raise(args.deadline_epoch)
    for status in statuses:
        print(
            f"{status.stream}: len={status.length} first={status.first_id or '-'} "
            f"last_delivered={status.last_delivered_id} pending={status.pending} "
            f"protected_unread={status.protected_unread_id or '-'}"
        )
    print(f"cutover retention guard: OK ({int(remaining)}s remaining)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (CutoverUnsafe, redis.RedisError, ValueError) as exc:
        raise SystemExit(f"ABORT CUTOVER: {exc}") from exc
