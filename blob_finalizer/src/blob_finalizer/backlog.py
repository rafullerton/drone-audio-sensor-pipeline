"""Resumable emergency enqueue of retained landing generations.

This is an outage-recovery tool, not the steady-state discovery path.  It
enumerates immutable Blob generations and sends strict ``QueueJob`` envelopes
to the archival queue.  A page cursor is checkpointed only after every
eligible job in that page has been durably accepted by Azure Queue, so a crash
can replay a page but cannot skip one.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from .queue import QueueJob


class BacklogEnqueueError(RuntimeError):
    """The recovery enqueue cannot continue without risking a skipped page."""


@dataclass(frozen=True)
class PageCounts:
    listed: int = 0
    eligible: int = 0
    newer: int = 0
    non_zip: int = 0
    deleted: int = 0


def _utc_ms(value: str) -> int:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("cutoff must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("cutoff must include a timezone")
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000)


def _service_url(value: str, *, account: str, service: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
    ):
        raise BacklogEnqueueError(f"{service} account URL must be credential-free HTTPS")
    expected_host = f"{account}.{service}.core.usgovcloudapi.net".lower()
    if parsed.hostname.lower() != expected_host:
        raise BacklogEnqueueError(
            f"{service} account URL must be the exact Azure Government endpoint"
        )
    return value.rstrip("/")


def _property(value: Any, *names: str) -> Any:
    for name in names:
        if isinstance(value, dict) and name in value:
            return value[name]
        result = getattr(value, name, None)
        if result is not None:
            return result
    return None


def jobs_for_page(
    items: Iterable[Any],
    *,
    account: str,
    container: str,
    source_alias: str,
    cutoff_ms: int,
) -> tuple[list[QueueJob], PageCounts]:
    jobs: list[QueueJob] = []
    seen: set[tuple[str, str]] = set()
    listed = newer = non_zip = deleted = 0
    for item in items:
        listed += 1
        name = _property(item, "name")
        if not isinstance(name, str) or not name.lower().endswith(".zip"):
            non_zip += 1
            continue
        if bool(_property(item, "deleted")):
            raise BacklogEnqueueError(
                f"recoverable deleted generation requires explicit restoration: {name}"
            )
        modified = _property(item, "last_modified", "lastModified")
        if not isinstance(modified, datetime) or modified.tzinfo is None:
            raise BacklogEnqueueError(f"listed source has no UTC timestamp: {name}")
        uploaded_ms = int(modified.astimezone(timezone.utc).timestamp() * 1000)
        if uploaded_ms >= cutoff_ms:
            newer += 1
            continue
        etag = str(_property(item, "etag") or "")
        version_id = str(_property(item, "version_id", "versionId") or "")
        size = _property(item, "size", "content_length")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise BacklogEnqueueError(f"listed source has invalid size: {name}")
        job = QueueJob(
            account=account,
            container=container,
            name=name,
            source_alias=source_alias,
            size_bytes=size,
            etag=etag,
            version_id=version_id,
            uploaded_ms=uploaded_ms,
            archive_only=True,
        )
        identity = (job.name, job.source.generation)
        if identity not in seen:
            seen.add(identity)
            jobs.append(job)
    return jobs, PageCounts(
        listed=listed,
        eligible=len(jobs),
        newer=newer,
        non_zip=non_zip,
        deleted=deleted,
    )


def _checkpoint_identity(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source_account": args.source_account,
        "source_account_url": args.source_account_url.rstrip("/"),
        "source_container": args.source_container,
        "source_alias": args.source_alias,
        "queue_account": args.queue_account,
        "queue_account_url": args.queue_account_url.rstrip("/"),
        "queue_name": args.queue_name,
        "cutoff_ms": args.cutoff_ms,
    }


def _load_checkpoint(path: Path, identity: dict[str, Any]) -> tuple[str | None, bool]:
    if not path.exists():
        return None, False
    try:
        document = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise BacklogEnqueueError("checkpoint is unreadable") from exc
    if not isinstance(document, dict):
        raise BacklogEnqueueError("checkpoint must be a JSON object")
    for key, value in identity.items():
        if document.get(key) != value:
            raise BacklogEnqueueError(f"checkpoint identity changed: {key}")
    cursor = document.get("cursor")
    complete = document.get("complete") is True
    if cursor is not None and not isinstance(cursor, str):
        raise BacklogEnqueueError("checkpoint cursor is invalid")
    return cursor, complete


def _write_checkpoint(
    path: Path,
    identity: dict[str, Any],
    *,
    cursor: str | None,
    complete: bool,
    pages: int,
    enqueued: int,
) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = {
        **identity,
        "cursor": cursor,
        "complete": complete,
        "pages": pages,
        "enqueued": enqueued,
    }
    payload = json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def run(args: argparse.Namespace) -> None:
    from azure.core.credentials import AzureNamedKeyCredential
    from azure.storage.blob import ContainerClient
    from azure.storage.queue import QueueClient

    if not args.apply:
        raise BacklogEnqueueError("refusing to enqueue without explicit --apply")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    minimum_age_ms = (
        args.live_window_seconds + args.safety_margin_seconds
    ) * 1000
    if args.cutoff_ms > now_ms - minimum_age_ms:
        raise BacklogEnqueueError(
            "cutoff is too recent for the live-window safety margin"
        )
    if args.queue_name == args.live_queue_name:
        raise BacklogEnqueueError("outage backlog must not target the live queue")
    source_key = os.environ.get("FINALIZER_BACKLOG_SOURCE_ACCOUNT_KEY", "").strip()
    queue_key = os.environ.get("FINALIZER_BACKLOG_QUEUE_ACCOUNT_KEY", "").strip()
    if not source_key or not queue_key:
        raise BacklogEnqueueError("both account-key environment variables are required")
    source_url = _service_url(
        args.source_account_url, account=args.source_account, service="blob"
    )
    queue_url = _service_url(
        args.queue_account_url, account=args.queue_account, service="queue"
    )
    source = ContainerClient(
        source_url,
        args.source_container,
        AzureNamedKeyCredential(args.source_account, source_key),
    )
    queue = QueueClient(
        queue_url,
        args.queue_name,
        AzureNamedKeyCredential(args.queue_account, queue_key),
    )
    checkpoint = Path(args.checkpoint)
    identity = _checkpoint_identity(args)
    cursor, complete = _load_checkpoint(checkpoint, identity)
    if complete:
        print("backlog enqueue already complete", flush=True)
        return

    pages = enqueued = 0
    while True:
        listing = source.list_blobs(
            include=["versions", "deleted"],
            results_per_page=args.page_size,
        )
        pager = listing.by_page(continuation_token=cursor)
        try:
            page = list(next(pager))
        except StopIteration:
            _write_checkpoint(
                checkpoint, identity, cursor=None, complete=True,
                pages=pages, enqueued=enqueued,
            )
            break
        next_cursor = getattr(pager, "continuation_token", None)
        jobs, counts = jobs_for_page(
            page,
            account=args.source_account,
            container=args.source_container,
            source_alias=args.source_alias,
            cutoff_ms=args.cutoff_ms,
        )

        def send(job: QueueJob) -> None:
            # An outage backlog can legitimately take longer than Queue's
            # seven-day default.  -1 requests a non-expiring message.
            queue.send_message(job.to_json(), time_to_live=-1)

        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            list(executor.map(send, jobs))
        pages += 1
        enqueued += len(jobs)
        finished = next_cursor is None
        _write_checkpoint(
            checkpoint,
            identity,
            cursor=next_cursor,
            complete=finished,
            pages=pages,
            enqueued=enqueued,
        )
        print(
            f"page={pages} listed={counts.listed} enqueued={len(jobs)} "
            f"newer={counts.newer} non_zip={counts.non_zip} "
            f"deleted={counts.deleted} total_enqueued={enqueued}",
            flush=True,
        )
        if finished:
            break

    print(f"backlog enqueue complete pages={pages} enqueued={enqueued}", flush=True)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--source-account", required=True)
    result.add_argument("--source-account-url", required=True)
    result.add_argument("--source-container", required=True)
    result.add_argument("--source-alias", required=True)
    result.add_argument("--queue-account", required=True)
    result.add_argument("--queue-account-url", required=True)
    result.add_argument("--queue-name", required=True)
    result.add_argument("--live-queue-name", default="blob-finalizer-live-jobs")
    result.add_argument("--cutoff", dest="cutoff_ms", type=_utc_ms, required=True)
    result.add_argument("--checkpoint", required=True)
    result.add_argument("--apply", action="store_true")
    result.add_argument("--live-window-seconds", type=int, default=1800)
    result.add_argument("--safety-margin-seconds", type=int, default=300)
    result.add_argument("--page-size", type=int, default=5000, choices=range(1, 5001))
    result.add_argument("--workers", type=int, default=32, choices=range(1, 65))
    return result


def main() -> None:
    run(parser().parse_args())


if __name__ == "__main__":
    main()
