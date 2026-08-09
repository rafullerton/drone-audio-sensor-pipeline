from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from blob_finalizer.backlog import (
    BacklogEnqueueError,
    _service_url,
    _utc_ms,
    jobs_for_page,
    parser,
)


def item(name, *, modified="2026-08-09T05:00:00+00:00", deleted=False):
    return SimpleNamespace(
        name=name,
        size=123,
        etag='"0xABC"',
        version_id="2026-08-09T05:00:01Z",
        last_modified=datetime.fromisoformat(modified),
        deleted=deleted,
    )


def test_jobs_for_page_routes_only_old_retained_zip_generations():
    cutoff = _utc_ms("2026-08-09T06:00:00Z")
    jobs, counts = jobs_for_page(
        [
            item("old.zip"),
            item("new.zip", modified="2026-08-09T07:00:00+00:00"),
            item("note.txt"),
        ],
        account="sourceacct",
        container="inbound",
        source_alias="gov",
        cutoff_ms=cutoff,
    )
    assert [job.name for job in jobs] == ["old.zip"]
    assert jobs[0].source.generation == "0xABC"
    assert (counts.listed, counts.eligible, counts.newer) == (3, 1, 1)
    assert (counts.non_zip, counts.deleted) == (1, 0)
    assert jobs[0].archive_only is True


def test_deleted_generation_stops_before_page_checkpoint():
    with pytest.raises(BacklogEnqueueError, match="restoration"):
        jobs_for_page(
            [item("deleted.zip", deleted=True)],
            account="sourceacct",
            container="inbound",
            source_alias="gov",
            cutoff_ms=_utc_ms("2026-08-09T06:00:00Z"),
        )


def test_jobs_for_page_deduplicates_same_name_and_generation():
    old = item("same.zip")
    jobs, counts = jobs_for_page(
        [old, old],
        account="sourceacct",
        container="inbound",
        source_alias="gov",
        cutoff_ms=_utc_ms("2026-08-09T06:00:00Z"),
    )
    assert len(jobs) == counts.eligible == 1


def test_cutoff_requires_timezone():
    with pytest.raises(Exception, match="timezone"):
        _utc_ms("2026-08-09T06:00:00")


def test_service_url_rejects_cross_account_or_credentials():
    assert _service_url(
        "https://sourceacct.blob.core.usgovcloudapi.net/",
        account="sourceacct",
        service="blob",
    ).endswith(".net")
    with pytest.raises(BacklogEnqueueError, match="exact Azure Government"):
        _service_url(
            "https://other.blob.core.usgovcloudapi.net/",
            account="sourceacct",
            service="blob",
        )
    with pytest.raises(BacklogEnqueueError, match="credential-free"):
        _service_url(
            "https://user:pass@sourceacct.blob.core.usgovcloudapi.net/",
            account="sourceacct",
            service="blob",
        )
    with pytest.raises(BacklogEnqueueError, match="exact Azure Government"):
        _service_url(
            "https://sourceacct.blob.attacker.example/",
            account="sourceacct",
            service="blob",
        )


def test_apply_requires_explicit_flag():
    args = parser().parse_args([
        "--source-account", "sourceacct",
        "--source-account-url", "https://sourceacct.blob.core.usgovcloudapi.net",
        "--source-container", "inbound",
        "--source-alias", "gov",
        "--queue-account", "queueacct",
        "--queue-account-url", "https://queueacct.queue.core.usgovcloudapi.net",
        "--queue-name", "jobs",
        "--cutoff", "2026-08-09T19:55:00Z",
        "--checkpoint", "/private/tmp/checkpoint.json",
    ])
    assert args.apply is False
