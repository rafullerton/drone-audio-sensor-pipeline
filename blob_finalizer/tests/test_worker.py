from __future__ import annotations

import base64
import hashlib
import io
import json
import threading
from types import SimpleNamespace

import pytest

import blob_finalizer.worker as worker_module
from archiver.blobstore import ArchivedRevisionRehydrating
from archiver.packager import SemanticBurstConflict
from blob_finalizer.cleanup import (
    CanonicalCleanupPermanentlyIneligible,
    CanonicalCleanupVerificationError,
)
from blob_finalizer.config import SourceConfig
from blob_finalizer.finalizer import SourceClockInvalid
from blob_finalizer.ledger import LedgerError, canonical_source_key
from blob_finalizer.models import DownloadedSource
from blob_finalizer.queue import QueueJob, QueueJobError
from blob_finalizer.recovery import LandingDeleteResult
from blob_finalizer.runtime import FinalizerConfig, FinalizerMode, WorkerConfig
from blob_finalizer.source import InvalidAudioError
from blob_finalizer.worker import (
    BlobFinalizerWorker,
    RuntimeConfigurationError,
    SourceBinding,
    SourceRoute,
    WorkerOutcome,
    _publisher,
    _queue_client,
    _recovery_store,
    _source_bindings,
    _storage_auth,
    _consumer_headroom_rules,
    parse_worker_job,
)


def route():
    return SourceRoute(
        alias="gov-primary",
        account="govaccount",
        container="landing",
        account_url="https://govaccount.blob.core.windows.net/",
    )


def test_source_route_rejects_unverified_generation_protection():
    with pytest.raises(RuntimeConfigurationError, match="generation_protection"):
        SourceRoute(
            alias="unsafe",
            account="govaccount",
            container="landing",
            account_url="https://govaccount.blob.core.windows.net/",
            generation_protection="unverified",
        )


class LegacyBlobClient:
    def __init__(self, *, etag='"etag-7"', version_id="", size=7):
        self.properties = SimpleNamespace(
            etag=etag, version_id=version_id, size=size
        )

    def get_blob_properties(self):
        return self.properties


class LegacyContainer:
    def __init__(self, client=None):
        self.client = client or LegacyBlobClient()
        self.calls = []

    def get_blob_client(self, name, *, version_id=None):
        self.calls.append((name, version_id))
        return self.client


def event(*, url=None, subject=None, extra=None):
    value = {
        "id": "event-1",
        "eventType": "Microsoft.Storage.BlobCreated",
        "subject": subject
        or "/blobServices/default/containers/landing/blobs/folder/packet.zip",
        "eventTime": "2026-08-08T12:34:56.123Z",
        "data": {
            "api": "PutBlockList",
            "url": url
            or "https://govaccount.blob.core.windows.net/landing/folder/packet.zip",
            "eTag": '"etag-7"',
            "contentLength": 7,
            "versionId": "",
        },
    }
    value.update(extra or {})
    return value


def test_event_grid_raw_or_base64_is_normalized_with_server_route_alias():
    routes = {"gov-primary": route()}
    expected = parse_worker_job(json.dumps(event()), routes)
    encoded = base64.b64encode(json.dumps(event()).encode()).decode()

    assert parse_worker_job(encoded, routes) == expected
    assert parse_worker_job(json.dumps([event()]), routes) == expected
    assert expected.source_alias == "gov-primary"
    assert expected.account == "govaccount"
    assert expected.container == "landing"
    assert expected.name == "folder/packet.zip"
    assert expected.etag == '"etag-7"'
    assert expected.size_bytes == 7
    assert expected.uploaded_ms == 1_786_192_496_123


def test_event_grid_and_version_scan_share_one_canonical_generation():
    event_job = parse_worker_job(
        json.dumps(event()), {"gov-primary": route()}
    )
    scanned_job = QueueJob(
        account=event_job.account,
        container=event_job.container,
        name=event_job.name,
        source_alias=event_job.source_alias,
        size_bytes=event_job.size_bytes,
        etag='W/"etag-7"',
        version_id="2026-08-08T12:34:56.1234567Z",
        uploaded_ms=event_job.uploaded_ms,
    )

    assert event_job.source.generation == "etag-7"
    assert scanned_job.source.generation == event_job.source.generation
    assert scanned_job.source.source_id == event_job.source.source_id
    assert scanned_job.version_id == "2026-08-08T12:34:56.1234567Z"
    assert canonical_source_key(
        event_job.account,
        event_job.container,
        event_job.name,
        event_job.source.generation,
    ) == canonical_source_key(
        scanned_job.account,
        scanned_job.container,
        scanned_job.name,
        scanned_job.source.generation,
    )


def test_legacy_dispatcher_job_is_generation_verified_for_one_trusted_route():
    container = LegacyContainer()
    binding = SourceBinding(route(), container)

    job = parse_worker_job(
        json.dumps({
            "blob": "folder/packet.zip",
            "up_ms": 1_786_192_496_123,
            "etag": '"etag-7"',
            "version_id": "",
        }),
        {"gov-primary": binding},
    )

    assert job == QueueJob(
        account="govaccount",
        container="landing",
        name="folder/packet.zip",
        source_alias="gov-primary",
        size_bytes=7,
        etag='"etag-7"',
        uploaded_ms=1_786_192_496_123,
    )
    assert container.calls == [("folder/packet.zip", None)]


def test_legacy_dispatcher_accepts_equivalent_bare_and_quoted_azure_etags():
    container = LegacyContainer(
        LegacyBlobClient(etag='"0x8DEF61EC896045F"')
    )
    binding = SourceBinding(route(), container)

    job = parse_worker_job(
        json.dumps({
            "blob": "folder/packet.zip",
            "up_ms": 1_786_192_496_123,
            "etag": "0x8DEF61EC896045F",
            "version_id": "",
        }),
        {"gov-primary": binding},
    )

    assert job.etag == "0x8DEF61EC896045F"
    assert job.source.generation == "0x8DEF61EC896045F"


def test_legacy_dispatcher_job_fails_closed_on_ambiguity_or_generation_drift():
    payload = json.dumps({
        "blob": "packet.zip", "up_ms": 1, "etag": '"old"',
        "version_id": "",
    })
    binding = SourceBinding(route(), LegacyContainer())
    with pytest.raises(QueueJobError, match="exactly one"):
        parse_worker_job(payload, {"a": binding, "b": binding})
    with pytest.raises(QueueJobError, match="no longer matches"):
        parse_worker_job(payload, {"gov-primary": binding})


def test_active_consumer_headroom_topology_parses_strict_rules(monkeypatch):
    monkeypatch.setenv(
        "FINALIZER_REDIS_HEADROOM_RULES_JSON",
        json.dumps(
            [
                {
                    "admission_stream": "audio_bursts_owa",
                    "stream": "audio_bursts_owa",
                    "group": "detector",
                    "max_pending": 100,
                    "max_lag_ms": 30_000,
                }
            ]
        ),
    )

    rules = _consumer_headroom_rules()

    assert len(rules) == 1
    assert rules[0].admission_stream == "audio_bursts_owa"
    assert rules[0].group == "detector"


@pytest.mark.parametrize(
    "value,match",
    [
        ([], "at least one"),
        ([{"admission_stream": "audio_bursts"}], "contain exactly"),
        (
            [
                {
                    "admission_stream": "audio_bursts",
                    "stream": "audio_bursts",
                    "group": "ast",
                    "max_pending": True,
                    "max_lag_ms": 30_000,
                }
            ],
            "positive integer",
        ),
    ],
)
def test_active_consumer_headroom_topology_fails_closed(
    monkeypatch, value, match
):
    monkeypatch.setenv(
        "FINALIZER_REDIS_HEADROOM_RULES_JSON", json.dumps(value)
    )

    with pytest.raises(RuntimeConfigurationError, match=match):
        _consumer_headroom_rules()


def test_active_consumer_headroom_topology_rejects_duplicate_group(
    monkeypatch,
):
    rule = {
        "admission_stream": "audio_bursts",
        "stream": "audio_bursts",
        "group": "ast",
        "max_pending": 100,
        "max_lag_ms": 30_000,
    }
    monkeypatch.setenv(
        "FINALIZER_REDIS_HEADROOM_RULES_JSON", json.dumps([rule, rule])
    )

    with pytest.raises(RuntimeConfigurationError, match="duplicate"):
        _consumer_headroom_rules()


def _account_key_connection_string(account: str) -> str:
    return (
        "DefaultEndpointsProtocol=https;"
        f"AccountName={account};"
        "AccountKey=dGVzdC1hY2NvdW50LWtleQ==;"
        "EndpointSuffix=core.windows.net"
    )


def _account_key_runtime_env(monkeypatch) -> dict[str, str]:
    connections = {
        "queue": _account_key_connection_string("queueaccount"),
        "source": _account_key_connection_string("govaccount"),
        "recovery": _account_key_connection_string("recoveryaccount"),
        "archive": _account_key_connection_string("archiveaccount"),
    }
    monkeypatch.setenv("FINALIZER_STORAGE_AUTH_MODE", "account_key")
    monkeypatch.setenv("FINALIZER_QUEUE_CONNECTION_STRING", connections["queue"])
    monkeypatch.setenv(
        "FINALIZER_SOURCE_CONNECTION_STRINGS_JSON",
        json.dumps({"gov-primary": connections["source"]}),
    )
    monkeypatch.setenv(
        "FINALIZER_RECOVERY_CONNECTION_STRING", connections["recovery"]
    )
    monkeypatch.setenv("ARCHIVER_BLOB_CONNECTION_STRING", connections["archive"])
    monkeypatch.setenv("ARCHIVER_BLOB_ACCOUNT_URL", "https://identity.invalid")
    monkeypatch.setenv("FINALIZER_QUEUE_NAME", "finalizer-jobs")
    monkeypatch.setenv("FINALIZER_RECOVERY_CONTAINER", "raw-recovery")
    monkeypatch.setenv("FINALIZER_QUARANTINE_CONTAINER", "raw-quarantine")
    monkeypatch.setenv(
        "FINALIZER_SOURCE_CONFIG_JSON",
        json.dumps(
            {
                "gov-primary": {
                    "account_name": "govaccount",
                    "account_url": "https://govaccount.blob.core.windows.net/",
                    "container": "landing",
                    "generation_protection": "write_once",
                }
            }
        ),
    )
    return connections


def _managed_identity_runtime_env(monkeypatch) -> None:
    _account_key_runtime_env(monkeypatch)
    monkeypatch.setenv("FINALIZER_STORAGE_AUTH_MODE", "managed_identity")
    monkeypatch.delenv("FINALIZER_QUEUE_CONNECTION_STRING")
    monkeypatch.setenv("FINALIZER_SOURCE_CONNECTION_STRINGS_JSON", "{}")
    monkeypatch.delenv("FINALIZER_RECOVERY_CONNECTION_STRING")
    monkeypatch.delenv("ARCHIVER_BLOB_CONNECTION_STRING")
    monkeypatch.setenv(
        "FINALIZER_QUEUE_ACCOUNT_URL",
        "https://queueaccount.queue.core.windows.net/",
    )
    monkeypatch.setenv(
        "FINALIZER_RECOVERY_ACCOUNT_URL",
        "https://recoveryaccount.blob.core.windows.net/",
    )
    monkeypatch.setenv(
        "ARCHIVER_BLOB_ACCOUNT_URL",
        "https://archiveaccount.blob.core.windows.net/",
    )


def _active_config() -> FinalizerConfig:
    return FinalizerConfig(
        mode=FinalizerMode.ACTIVE,
        source_allowlist=("gov-primary",),
        archive_hole_window_seconds=3600,
        archive_non_owa_hole_window_seconds=3600,
    )


def test_live_demotion_is_explicit_and_active_mode_only(monkeypatch):
    assert not _active_config().live_demotion_enabled
    with pytest.raises(ValueError, match="active mode"):
        FinalizerConfig(live_demotion_enabled=True)

    monkeypatch.setenv("FINALIZER_MODE", "active")
    monkeypatch.setenv("FINALIZER_SOURCE_ALLOWLIST_JSON", '["gov-primary"]')
    monkeypatch.setenv("FINALIZER_ARCHIVE_HOLE_WINDOW_SECONDS", "3600")
    monkeypatch.setenv(
        "FINALIZER_ARCHIVE_NON_OWA_HOLE_WINDOW_SECONDS", "3600"
    )
    monkeypatch.setenv("FINALIZER_LIVE_DEMOTION_ENABLED", "true")
    assert FinalizerConfig.from_env().live_demotion_enabled is True


@pytest.mark.parametrize(
    "mode", [None, "default_azure_credential", "connection_string"]
)
def test_enabled_storage_auth_requires_explicit_supported_mode(monkeypatch, mode):
    _account_key_runtime_env(monkeypatch)
    if mode is None:
        monkeypatch.delenv("FINALIZER_STORAGE_AUTH_MODE")
    else:
        monkeypatch.setenv("FINALIZER_STORAGE_AUTH_MODE", mode)

    with pytest.raises(
        RuntimeConfigurationError, match="account_key or managed_identity"
    ):
        _storage_auth(_active_config())


def test_account_key_storage_rejects_sas_without_exposing_secret(monkeypatch, caplog):
    _account_key_runtime_env(monkeypatch)
    secret = "sv=2026-01-01&sig=DO-NOT-EXPOSE"
    monkeypatch.setenv(
        "FINALIZER_QUEUE_CONNECTION_STRING",
        "DefaultEndpointsProtocol=https;AccountName=queueaccount;"
        f"SharedAccessSignature={secret}",
    )

    with pytest.raises(RuntimeConfigurationError) as raised:
        _storage_auth(_active_config())

    assert secret not in str(raised.value)
    assert secret not in repr(raised.value)
    assert secret not in caplog.text


def test_account_key_storage_requires_exact_allowlisted_source_credentials(
    monkeypatch,
):
    connections = _account_key_runtime_env(monkeypatch)
    monkeypatch.setenv(
        "FINALIZER_SOURCE_CONNECTION_STRINGS_JSON",
        json.dumps({"unexpected": connections["source"]}),
    )

    with pytest.raises(RuntimeConfigurationError, match="missing.*gov-primary"):
        _storage_auth(_active_config())

    monkeypatch.setenv(
        "FINALIZER_SOURCE_CONNECTION_STRINGS_JSON",
        json.dumps(
            {
                "gov-primary": connections["source"],
                "unexpected": connections["source"],
            }
        ),
    )
    with pytest.raises(RuntimeConfigurationError, match="non-allowlisted"):
        _storage_auth(_active_config())


def test_account_key_storage_wires_queue_source_recovery_and_archive(
    monkeypatch,
):
    connections = _account_key_runtime_env(monkeypatch)
    monkeypatch.setenv("FINALIZER_DELETE_HOLD_CONTAINER", "raw-delete-hold")
    config = _active_config()

    class FakeQueueClient:
        calls = []

        @classmethod
        def from_connection_string(cls, connection_string, *, queue_name):
            cls.calls.append((connection_string, queue_name))
            return ("queue", queue_name)

    class FakeBlobServiceClient:
        calls = []

        def __init__(self, connection_string):
            self.connection_string = connection_string

        @classmethod
        def from_connection_string(cls, connection_string):
            cls.calls.append(connection_string)
            return cls(connection_string)

        def get_container_client(self, name):
            return (self.connection_string, name)

    captured = {}

    class FakeBlobStore:
        def __init__(self, archive_config):
            captured["archive_connection_string"] = (
                archive_config.blob.connection_string
            )
            captured["archive_account_url"] = archive_config.blob.account_url

        def connect(self):
            captured["blob_connected"] = True

    class FakeCatalog:
        def __init__(self, _archive_config):
            pass

        def connect(self):
            captured["catalog_connected"] = True

    class FakePublisher:
        def __init__(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr("azure.storage.queue.QueueClient", FakeQueueClient)
    monkeypatch.setattr("azure.storage.blob.BlobServiceClient", FakeBlobServiceClient)
    monkeypatch.setattr(worker_module, "BlobStore", FakeBlobStore)
    monkeypatch.setattr(worker_module, "AudioCatalog", FakeCatalog)
    monkeypatch.setattr(worker_module, "ArchivePublisher", FakePublisher)

    storage = _storage_auth(config)
    queue = _queue_client(storage, None)
    sources = _source_bindings(config, storage, None)
    recovery = _recovery_store(
        storage, None, delete_landing_enabled=True
    )
    publisher, catalog = _publisher(config.mode, SourceConfig(), storage)

    assert repr(storage) == "_StorageAuth(mode='account_key')"
    assert queue == ("queue", "finalizer-jobs")
    assert FakeQueueClient.calls == [
        (connections["queue"], "finalizer-jobs")
    ]
    assert FakeBlobServiceClient.calls == [
        connections["source"],
        connections["recovery"],
    ]
    assert sources["gov-primary"].container_client == (
        connections["source"],
        "landing",
    )
    assert recovery._recovery == (connections["recovery"], "raw-recovery")
    assert recovery._quarantine == (
        connections["recovery"],
        "raw-quarantine",
    )
    assert recovery._delete_hold == (
        connections["recovery"],
        "raw-delete-hold",
    )
    assert captured == {
        "archive_connection_string": connections["archive"],
        "archive_account_url": "",
        "blob_connected": True,
        "catalog_connected": True,
    }
    assert isinstance(publisher, FakePublisher)
    assert isinstance(catalog, FakeCatalog)


def test_default_disabled_builder_never_constructs_credentials_or_clients(
    monkeypatch,
):
    monkeypatch.setenv("FINALIZER_MODE", "disabled")
    monkeypatch.setenv("FINALIZER_DELETE_LANDING_ENABLED", "false")
    monkeypatch.setenv("FINALIZER_TIER_RECOVERY_ENABLED", "false")

    def forbidden(_config):
        raise AssertionError("disabled worker must not construct storage auth")

    monkeypatch.setattr(worker_module, "_storage_auth", forbidden)

    worker = worker_module.build_worker_from_env()

    assert worker.run_once() is WorkerOutcome.DISABLED


@pytest.mark.parametrize("reserved", ["raw-recovery", "raw-quarantine"])
def test_cleanup_runtime_requires_a_distinct_delete_hold_container(
    monkeypatch, reserved
):
    _account_key_runtime_env(monkeypatch)
    monkeypatch.setenv("FINALIZER_DELETE_HOLD_CONTAINER", reserved)
    storage = _storage_auth(_active_config())

    with pytest.raises(RuntimeConfigurationError, match="must be distinct"):
        _recovery_store(storage, None, delete_landing_enabled=True)


def test_managed_identity_storage_rejects_injected_account_keys_without_leak(
    monkeypatch, caplog
):
    _managed_identity_runtime_env(monkeypatch)
    secret = _account_key_connection_string("unexpectedkey")
    monkeypatch.setenv("ARCHIVER_BLOB_CONNECTION_STRING", secret)

    with pytest.raises(RuntimeConfigurationError) as raised:
        _storage_auth(_active_config())

    assert "forbids account-key settings" in str(raised.value)
    assert secret not in str(raised.value)
    assert secret not in repr(raised.value)
    assert secret not in caplog.text


def test_explicit_managed_identity_storage_wires_only_credentialed_urls(
    monkeypatch,
):
    _managed_identity_runtime_env(monkeypatch)
    config = _active_config()
    credential = object()
    captured = {"blob_calls": []}

    class FakeQueueClient:
        def __init__(self, *, account_url, queue_name, credential):
            captured["queue"] = (account_url, queue_name, credential)

        @classmethod
        def from_connection_string(cls, *_args, **_kwargs):
            raise AssertionError("managed identity must not use a connection string")

    class FakeBlobServiceClient:
        def __init__(self, *, account_url, credential):
            captured["blob_calls"].append((account_url, credential))
            self.account_url = account_url

        @classmethod
        def from_connection_string(cls, *_args, **_kwargs):
            raise AssertionError("managed identity must not use a connection string")

        def get_container_client(self, name):
            return (self.account_url, name)

    class FakeBlobStore:
        def __init__(self, archive_config):
            captured["archive"] = (
                archive_config.blob.connection_string,
                archive_config.blob.account_url,
            )

        def connect(self):
            pass

    class FakeCatalog:
        def __init__(self, _archive_config):
            pass

        def connect(self):
            pass

    class FakePublisher:
        def __init__(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr("azure.storage.queue.QueueClient", FakeQueueClient)
    monkeypatch.setattr("azure.storage.blob.BlobServiceClient", FakeBlobServiceClient)
    monkeypatch.setattr(worker_module, "BlobStore", FakeBlobStore)
    monkeypatch.setattr(worker_module, "AudioCatalog", FakeCatalog)
    monkeypatch.setattr(worker_module, "ArchivePublisher", FakePublisher)

    storage = _storage_auth(config)
    _queue_client(storage, credential)
    sources = _source_bindings(config, storage, credential)
    recovery = _recovery_store(storage, credential)
    _publisher(config.mode, SourceConfig(), storage)

    assert repr(storage) == "_StorageAuth(mode='managed_identity')"
    assert captured["queue"] == (
        "https://queueaccount.queue.core.windows.net/",
        "finalizer-jobs",
        credential,
    )
    assert captured["blob_calls"] == [
        ("https://govaccount.blob.core.windows.net/", credential),
        ("https://recoveryaccount.blob.core.windows.net/", credential),
    ]
    assert sources["gov-primary"].container_client == (
        "https://govaccount.blob.core.windows.net/",
        "landing",
    )
    assert recovery._recovery == (
        "https://recoveryaccount.blob.core.windows.net/",
        "raw-recovery",
    )
    assert captured["archive"] == (
        "",
        "https://archiveaccount.blob.core.windows.net/",
    )


def test_worker_config_loads_explicit_source_reconciliation_bounds(monkeypatch):
    monkeypatch.setenv("FINALIZER_RECONCILE_ENABLED", "true")
    monkeypatch.setenv("FINALIZER_RECONCILE_INTERVAL_S", "30")
    monkeypatch.setenv("FINALIZER_RECONCILE_LIST_PAGE_SIZE", "25")
    monkeypatch.setenv("FINALIZER_RECONCILE_MAX_BLOBS_PER_PASS", "200")
    monkeypatch.setenv("FINALIZER_RECONCILE_MAX_JOBS_PER_PASS", "50")
    monkeypatch.setenv("FINALIZER_RECONCILE_CLAIM_TTL_S", "120")
    monkeypatch.setenv("FINALIZER_RECONCILE_RETRY_AFTER_S", "7200")

    config = WorkerConfig.from_env()

    assert config.reconcile_enabled is True
    assert config.reconcile_interval_seconds == 30
    assert config.reconcile_list_page_size == 25
    assert config.reconcile_max_blobs_per_pass == 200
    assert config.reconcile_max_jobs_per_pass == 50
    assert config.reconcile_claim_ttl_seconds == 120
    assert config.reconcile_retry_after_seconds == 7200


def test_worker_config_rejects_reconciliation_job_bound_above_blob_bound():
    with pytest.raises(ValueError, match="job bound"):
        WorkerConfig(
            reconcile_max_blobs_per_pass=5,
            reconcile_max_jobs_per_pass=6,
        )


@pytest.mark.parametrize(
    "payload,match",
    [
        (
            event(url="https://govaccount.blob.core.windows.net/landing/packet.zip?sig=x"),
            "trusted source",
        ),
        (
            event(subject="/blobServices/default/containers/other/blobs/folder/packet.zip"),
            "disagree",
        ),
        (event(extra={"source_alias": "attacker"}), "caller-supplied"),
        (
            event(url="https://other.blob.core.windows.net/landing/folder/packet.zip"),
            "trusted source",
        ),
    ],
)
def test_event_grid_rejects_credentials_mismatch_unknown_source_and_alias(payload, match):
    with pytest.raises(ValueError, match=match):
        parse_worker_job(json.dumps(payload), {"gov-primary": route()})


class FakeQueue:
    def __init__(self, content: str | None) -> None:
        self.receive_calls = 0
        self.deleted = []
        self.sent = []
        self.send_failure = None
        self.delete_failure = None
        self.receipt = "receipt-1"
        self.message = None if content is None else SimpleNamespace(
            id="message-1",
            pop_receipt=self.receipt,
            content=content,
            dequeue_count=1,
        )

    def receive_messages(self, **kwargs):
        self.receive_calls += 1
        assert kwargs["messages_per_page"] == 1
        return iter([] if self.message is None else [self.message])

    def update_message(self, message_id, *, pop_receipt, visibility_timeout):
        assert message_id == "message-1"
        assert pop_receipt == self.receipt
        self.receipt = "receipt-2"
        return {"pop_receipt": self.receipt}

    def delete_message(self, message_id, *, pop_receipt):
        assert pop_receipt == self.receipt
        self.deleted.append((message_id, pop_receipt))
        if self.delete_failure is not None:
            raise self.delete_failure

    def send_message(self, content):
        if self.send_failure is not None:
            raise self.send_failure
        self.sent.append(content)


class FakeLedger:
    def __init__(self) -> None:
        self.summaries = {}
        self.quarantine_calls = []
        self.transitions = []
        self.cleanup_calls = []
        self.hold_calls = []

    def receive(self, **kwargs):
        summary = self.summaries.setdefault(
            kwargs["source_key"],
            {
                "state": "received",
                "source_sha256": kwargs["source_sha256"],
                "source_size_bytes": kwargs["source_size_bytes"],
            },
        )
        return summary

    def require(self, source_key):
        try:
            return self.summaries[source_key]
        except KeyError as exc:
            raise LedgerError("unknown source") from exc

    def ack_allowed(self, source_key):
        summary = self.require(source_key)
        return summary["state"] in {"raw_archived", "raw_deleted"} or (
            summary["state"] == "quarantined"
            and summary.get("quarantine_verified") is True
        )

    def acquire(self, source_key, owner, ttl_ms):
        return SimpleNamespace(source_key=source_key, owner=owner, ttl_ms=ttl_ms)

    def transition(self, lease, state):
        self.summaries[lease.source_key]["state"] = state
        self.transitions.append(state)

    def reconciliation(self, source_key):
        summary = self.require(source_key)
        return {
            "hours": summary.get("hours", [{"disposition": "committed"}]),
        }

    def record_cleanup_ineligible(self, lease, *, reason):
        self.summaries[lease.source_key].update(
            cleanup_status="ineligible", cleanup_reason=reason
        )

    def record_cleanup_verification(self, lease, **kwargs):
        self.cleanup_calls.append(kwargs)
        self.summaries[lease.source_key].update(
            cleanup_status="verified",
            cleanup_verified=True,
            cleanup_proof_id="cleanup:proof",
            cleanup_document={
                "id": "cleanup:proof",
                "current_hours": kwargs["current_hours"],
                "soh_record_ids": list(kwargs["soh_record_ids"]),
                "soh_documents_sha256": kwargs["soh_documents_sha256"],
            },
        )
        return self.summaries[lease.source_key]

    def record_delete_hold(self, lease, **kwargs):
        self.hold_calls.append(kwargs)
        self.summaries[lease.source_key].update(
            delete_hold_verified=True,
            delete_hold_proof_id="delete-hold:proof",
        )
        return self.summaries[lease.source_key]

    def record_source_deleted(self, lease, *, deleted, already_absent):
        assert deleted != already_absent
        self.summaries[lease.source_key].update(
            state="raw_deleted",
            deleted=deleted,
            already_absent=already_absent,
        )

    def current_recovery(self, source_key):
        return self.require(source_key).get("recovery_document")

    def current_cleanup(self, source_key):
        return self.require(source_key).get("cleanup_document")

    def current_delete_hold(self, source_key):
        return self.require(source_key).get("delete_hold_document")

    def record_verified_quarantine(self, lease, **kwargs):
        summary = self.summaries[lease.source_key]
        summary.update(
            state="quarantined",
            quarantine_verified=True,
            quarantine_blob=kwargs["blob"],
        )
        self.quarantine_calls.append(kwargs)


class FakeFinalizer:
    def __init__(
        self,
        ledger,
        *,
        failure=None,
        authoritative=True,
        soh_written=True,
        hour_disposition="committed",
    ):
        self.ledger = ledger
        self.failure = failure
        self.authoritative = authoritative
        self.soh_written = soh_written
        self.hour_disposition = hour_disposition
        self.calls = []

    def process(self, source, *, owner, source_alias, allow_live=True):
        self.calls.append((source.ref, owner, source_alias, allow_live))
        if self.failure:
            raise self.failure
        key = "source-key"
        self.ledger.summaries[key] = {
            "state": "raw_archived" if self.authoritative else "complete",
            "recovery_verified": self.authoritative,
            "source_sha256": source.sha256,
            "source_size_bytes": source.size_bytes,
            "soh_disposition": "written" if self.soh_written else "not_present",
            "soh_history_record_ids": ["DEV-1:1"] if self.soh_written else [],
            "hours": [{"disposition": self.hour_disposition}],
        }
        proof = SimpleNamespace(
            container="raw",
            blob=f"sha256/{source.sha256}.zip",
            etag='"raw"',
            sha256=source.sha256,
            bytes_verified=source.size_bytes,
            purpose="recovery",
        )
        return SimpleNamespace(
            source_key=key,
            state="raw_archived" if self.authoritative else "complete",
            authoritative=self.authoritative,
            queue_ack_allowed=True,
            recovery_proof=proof if self.authoritative else None,
        )


class FakeRecovery:
    def __init__(self, *, quarantine_failure=None):
        self.quarantine_failure = quarantine_failure
        self.quarantined = 0
        self.deleted = 0
        self.preserved = 0
        self.delete_result = LandingDeleteResult(deleted=True)
        self.before_completion = None

    @staticmethod
    def _proof(source, purpose):
        return SimpleNamespace(
            container=(
                "quarantine" if purpose == "quarantine"
                else "raw-delete-hold" if purpose == "delete_hold"
                else "raw"
            ),
            blob=f"sha256/{source.sha256}.zip",
            etag='"proof"',
            sha256=source.sha256,
            bytes_verified=source.size_bytes,
            purpose=purpose,
        )

    def preserve(self, source):
        self.preserved += 1
        return self._proof(source, "recovery")

    def quarantine(self, source):
        self.quarantined += 1
        if self.quarantine_failure:
            raise self.quarantine_failure
        return self._proof(source, "quarantine")

    def preserve_delete_hold(self, source):
        return self._proof(source, "delete_hold")

    def delete_landing(self, _container, _ref, **kwargs):
        if self.before_completion is not None:
            self.before_completion()
        assert kwargs["completion_allowed"]()
        assert kwargs["recovery_proof"].purpose == "recovery"
        assert kwargs["delete_hold_proof"].purpose == "delete_hold"
        self.deleted += 1
        return self.delete_result


class FakeCleanupVerifier:
    def __init__(self):
        self.calls = []
        self.refence_calls = []
        self.refence_failure = None

    def verify(self, source, source_key):
        self.calls.append((source, source_key))
        hour = SimpleNamespace(
            device_id="DEV-1",
            origin="gov",
            hour_key="2026/08/08/12",
            manifest_path="manifests/prod/DEV-1/2026/08/08/12.manifest.json",
            catalog_id_path="audio/prod/DEV-1/2026/08/08/12.flac",
            transaction_id="1" * 64,
            audio_sha256="2" * 64,
            manifest_sha256="3" * 64,
            archive_pcm_sha256="4" * 64,
            catalog_etag='"catalog"',
            catalog_document_sha256="7" * 64,
            soh_record_count=1,
            retained_intervals=1,
            retained_samples=7,
            retained_identities_sha256="8" * 64,
            voice_omitted_intervals=0,
            voice_omitted_samples=0,
            voice_omitted_identities_sha256="9" * 64,
        )
        return SimpleNamespace(
            evidence_sha256="5" * 64,
            coverage_sha256="6" * 64,
            source_intervals=1,
            retained_intervals=1,
            soh_record_ids=("DEV-1:1",),
            soh_documents_sha256="a" * 64,
            hours=(hour,),
        )

    def refence(self, proof):
        self.refence_calls.append(proof)
        if self.refence_failure is not None:
            raise self.refence_failure
        return True


def downloaded(ref, size=7):
    raw = b"payload"[:size]
    return DownloadedSource(
        ref=ref,
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        file=io.BytesIO(raw),
    )


def build_worker(
    *,
    mode=FinalizerMode.ACTIVE,
    delete=False,
    failure=None,
    quarantine_failure=None,
    queue_content=None,
    reconcile_enabled=True,
    reconciler=None,
    monotonic=None,
    clock_ms=None,
    live_demotion_enabled=False,
    empty_queue=False,
    download_failure=None,
    soh_written=True,
    hour_disposition="committed",
    cleanup_verifier=None,
):
    queue = FakeQueue(queue_content or json.dumps(event()))
    if empty_queue:
        queue.message = None
    ledger = FakeLedger()
    recovery = FakeRecovery(quarantine_failure=quarantine_failure)
    finalizer = FakeFinalizer(
        ledger,
        failure=failure,
        authoritative=mode is FinalizerMode.ACTIVE,
        soh_written=soh_written,
        hour_disposition=hour_disposition,
    )
    seen = []

    def download(container, ref, config):
        seen.append((container, ref, config))
        if download_failure is not None:
            raise download_failure
        return downloaded(ref)

    if reconcile_enabled and reconciler is None:
        class NoopReconciler:
            @staticmethod
            def scan_once():
                return SimpleNamespace(
                    blobs_scanned=0,
                    jobs_enqueued=0,
                    terminal_skipped=0,
                    retry_suppressed=0,
                    non_zip_skipped=0,
                    aliases_scanned=1,
                )

        reconciler = NoopReconciler()

    cfg = FinalizerConfig(
        mode=mode,
        source_allowlist=("gov-primary",) if mode is not FinalizerMode.DISABLED else (),
        delete_landing_enabled=delete,
        delete_source_allowlist=("*",) if delete else (),
        live_demotion_enabled=live_demotion_enabled,
        archive_hole_window_seconds=(
            0 if mode is FinalizerMode.DISABLED else 3600
        ),
        archive_non_owa_hole_window_seconds=(
            0 if mode is FinalizerMode.DISABLED else 3600
        ),
    )
    worker = BlobFinalizerWorker(
        cfg,
        WorkerConfig(
            queue_visibility_seconds=120,
            queue_renew_seconds=10,
            reconcile_enabled=reconcile_enabled,
        ),
        SourceConfig(),
        queue_client=queue,
        finalizer=finalizer,
        ledger=ledger,
        recovery=recovery,
        sources={
            "gov-primary": SourceBinding(route(), "landing-container-client")
        },
        owner="worker-1",
        download=download,
        reconciler=reconciler,
        monotonic=monotonic,
        clock_ms=clock_ms,
        cleanup_verifier=(
            cleanup_verifier
            if cleanup_verifier is not None
            else FakeCleanupVerifier() if delete else None
        ),
    )
    return worker, queue, ledger, recovery, finalizer, seen


def test_disabled_mode_never_receives_a_queue_message():
    worker, queue, *_ = build_worker(mode=FinalizerMode.DISABLED)
    assert worker.run_once() is WorkerOutcome.DISABLED
    assert queue.receive_calls == 0


def test_non_disabled_mode_requires_version_aware_reconciliation():
    with pytest.raises(RuntimeConfigurationError, match="reconciliation"):
        build_worker(reconcile_enabled=False)


def test_active_success_conditionally_downloads_deletes_then_acks():
    worker, queue, ledger, recovery, finalizer, seen = build_worker(delete=True)

    assert worker.run_once() is WorkerOutcome.ACKED
    assert len(seen) == 1
    _, ref, _ = seen[0]
    assert ref.etag == '"etag-7"'
    assert ref.name == "folder/packet.zip"
    assert finalizer.calls[0][2] == "gov-primary"
    assert recovery.deleted == 1
    assert ledger.transitions == []
    assert ledger.summaries["source-key"]["state"] == "raw_deleted"
    assert len(ledger.cleanup_calls) == 1
    assert len(ledger.hold_calls) == 1
    assert queue.deleted == [("message-1", "receipt-1")]


def test_archive_only_queue_job_disables_live_delivery_at_worker_boundary():
    job = QueueJob(
        account="govaccount",
        container="landing",
        name="folder/packet.zip",
        source_alias="gov-primary",
        size_bytes=7,
        etag='"etag-7"',
        uploaded_ms=1_786_192_496_123,
        archive_only=True,
    )
    worker, queue, _ledger, _recovery, finalizer, _seen = build_worker(
        queue_content=job.to_json()
    )

    assert worker.run_once() is WorkerOutcome.ACKED
    assert finalizer.calls[0][3] is False
    assert queue.deleted == [("message-1", "receipt-1")]


def test_post_verification_canonical_drift_blocks_delete_and_ack():
    verifier = FakeCleanupVerifier()
    worker, queue, ledger, recovery, *_ = build_worker(
        delete=True, cleanup_verifier=verifier
    )

    def drift_after_restricted_copy_reads():
        verifier.refence_failure = CanonicalCleanupVerificationError(
            "canonical manifest was superseded"
        )

    recovery.before_completion = drift_after_restricted_copy_reads

    assert worker.run_once() is WorkerOutcome.RETRY
    assert recovery.deleted == 0
    assert queue.deleted == []
    assert ledger.summaries["source-key"]["state"] == "raw_archived"
    assert len(verifier.refence_calls) == 1


@pytest.mark.parametrize(
    "pointer",
    ["cleanup_proof_id", "delete_hold_proof_id"],
)
def test_cleanup_receipt_pointer_race_blocks_delete_and_ack(pointer):
    worker, queue, ledger, recovery, *_ = build_worker(delete=True)

    def replace_proof_pointer():
        ledger.summaries["source-key"][pointer] = f"{pointer}:replacement"

    recovery.before_completion = replace_proof_pointer

    assert worker.run_once() is WorkerOutcome.RETRY
    assert recovery.deleted == 0
    assert queue.deleted == []
    assert ledger.summaries["source-key"]["state"] == "raw_archived"


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"soh_written": False}, "SOH"),
        ({"hour_disposition": "policy_omitted"}, "policy_omitted"),
    ],
)
def test_cleanup_ineligible_source_is_retained_and_queue_is_settled(kwargs, reason):
    worker, queue, ledger, recovery, *_ = build_worker(delete=True, **kwargs)

    assert worker.run_once() is WorkerOutcome.ACKED
    summary = ledger.summaries["source-key"]
    assert summary["state"] == "raw_archived"
    assert summary["cleanup_status"] == "ineligible"
    assert reason in summary["cleanup_reason"]
    assert recovery.deleted == 0
    assert queue.deleted == [("message-1", "receipt-1")]


def test_verifier_permanent_ineligibility_is_settled_without_deletion():
    worker, queue, ledger, recovery, *_ = build_worker(delete=True)

    class IneligibleVerifier:
        @staticmethod
        def verify(_source, _source_key):
            raise CanonicalCleanupPermanentlyIneligible(
                "immutable cleanup exclusion"
            )

    worker.cleanup_verifier = IneligibleVerifier()

    assert worker.run_once() is WorkerOutcome.ACKED
    summary = ledger.summaries["source-key"]
    assert summary["state"] == "raw_archived"
    assert summary["cleanup_status"] == "ineligible"
    assert summary["cleanup_reason"] == "immutable cleanup exclusion"
    assert recovery.deleted == 0
    assert queue.deleted == [("message-1", "receipt-1")]


def test_live_queue_preempts_reconciliation_backlog():
    worker, backlog, _ledger, _recovery, finalizer, seen = build_worker()
    live_event = event(
        url="https://govaccount.blob.core.windows.net/landing/live.zip",
        subject="/blobServices/default/containers/landing/blobs/live.zip",
    )
    live = FakeQueue(json.dumps(live_event))
    worker.live_queue = live

    assert worker.run_once() is WorkerOutcome.ACKED
    assert backlog.receive_calls == 0
    assert live.receive_calls == 1
    assert live.deleted == [("message-1", "receipt-1")]
    assert seen[0][1].name == "live.zip"
    assert finalizer.calls[0][0].name == "live.zip"


def _immutable_job_at(uploaded_ms):
    return QueueJob(
        account="govaccount",
        container="landing",
        name="folder/packet.zip",
        source_alias="gov-primary",
        size_bytes=7,
        etag='"etag-7"',
        uploaded_ms=uploaded_ms,
    )


def test_expired_live_job_is_handed_off_exactly_without_download():
    job = _immutable_job_at(1_000)
    worker, backlog, _ledger, _recovery, finalizer, seen = build_worker(
        live_demotion_enabled=True,
        clock_ms=lambda: 1_801_001,
    )
    live = FakeQueue(job.to_json())
    worker.live_queue = live

    assert worker.run_once() is WorkerOutcome.HANDED_OFF
    assert backlog.sent == [job.to_json()]
    assert live.deleted == [("message-1", "receipt-1")]
    assert seen == []
    assert finalizer.calls == []


def test_expired_live_handoff_send_failure_never_acks_or_downloads():
    job = _immutable_job_at(1_000)
    worker, backlog, _ledger, _recovery, _finalizer, seen = build_worker(
        live_demotion_enabled=True,
        clock_ms=lambda: 1_801_001,
    )
    backlog.send_failure = RuntimeError("backlog unavailable")
    live = FakeQueue(job.to_json())
    worker.live_queue = live

    assert worker.run_once() is WorkerOutcome.RETRY
    assert backlog.sent == []
    assert live.deleted == []
    assert seen == []


def test_expired_live_handoff_ack_failure_leaves_safe_backlog_duplicate():
    job = _immutable_job_at(1_000)
    worker, backlog, _ledger, _recovery, _finalizer, seen = build_worker(
        live_demotion_enabled=True,
        clock_ms=lambda: 1_801_001,
    )
    live = FakeQueue(job.to_json())
    live.delete_failure = RuntimeError("live ACK unavailable")
    worker.live_queue = live

    assert worker.run_once() is WorkerOutcome.RETRY
    assert backlog.sent == [job.to_json()]
    assert live.deleted == [("message-1", "receipt-1")]
    assert seen == []


@pytest.mark.parametrize(
    ("uploaded_ms", "now_ms"),
    [
        (0, 9_000_000),
        (1_000, 1_801_000),
        (1_000, 1_800_999),
        (9_000_000, 1_000),
    ],
)
def test_nonexpired_or_unknown_live_timestamp_uses_normal_path(
    uploaded_ms, now_ms
):
    job = _immutable_job_at(uploaded_ms)
    worker, backlog, _ledger, _recovery, finalizer, seen = build_worker(
        live_demotion_enabled=True,
        clock_ms=lambda: now_ms,
    )
    live = FakeQueue(job.to_json())
    worker.live_queue = live

    assert worker.run_once() is WorkerOutcome.ACKED
    assert backlog.sent == []
    assert live.deleted == [("message-1", "receipt-1")]
    assert len(seen) == 1
    assert len(finalizer.calls) == 1


def test_expired_backlog_job_is_never_handed_back_to_itself():
    job = _immutable_job_at(1_000)
    worker, backlog, _ledger, _recovery, finalizer, seen = build_worker(
        queue_content=job.to_json(),
        live_demotion_enabled=True,
        clock_ms=lambda: 1_801_001,
    )

    assert worker.run_once() is WorkerOutcome.ACKED
    assert backlog.sent == []
    assert backlog.deleted == [("message-1", "receipt-1")]
    assert len(seen) == 1
    assert len(finalizer.calls) == 1


def test_empty_live_queue_falls_back_to_reconciliation_backlog():
    worker, backlog, *_ = build_worker()
    live = FakeQueue(None)
    worker.live_queue = live

    assert worker.run_once() is WorkerOutcome.ACKED
    assert live.receive_calls == 1
    assert backlog.receive_calls == 1
    assert backlog.deleted == [("message-1", "receipt-1")]


def test_live_queue_receive_failure_does_not_consume_backlog():
    class FailedLiveQueue:
        @staticmethod
        def receive_messages(**_kwargs):
            raise RuntimeError("live queue unavailable")

    worker, backlog, *_ = build_worker()
    worker.live_queue = FailedLiveQueue()

    assert worker.run_once() is WorkerOutcome.RETRY
    assert backlog.receive_calls == 0


def test_terminal_ledger_redelivery_acks_without_redownloading_deleted_landing():
    worker, queue, ledger, recovery, _finalizer, seen = build_worker(delete=True)
    job = parse_worker_job(json.dumps(event()), {"gov-primary": route()})
    key = canonical_source_key(
        job.account, job.container, job.name, job.source.generation
    )
    ledger.summaries[key] = {
        "state": "raw_deleted",
        "account": job.account,
        "container": job.container,
        "blob_name": job.name,
        "immutable_version": job.source.generation,
        "source_size_bytes": job.size_bytes,
        "recovery_verified": True,
    }

    assert worker.run_once() is WorkerOutcome.ACKED
    assert seen == []
    assert recovery.deleted == 0
    assert queue.deleted == [("message-1", "receipt-1")]


class MissingLanding(Exception):
    status_code = 404


def _seed_absent_cleanup(ledger, job):
    key = canonical_source_key(
        job.account, job.container, job.name, job.source.generation
    )
    source_sha = hashlib.sha256(b"payload").hexdigest()
    ledger.summaries[key] = {
        "state": "raw_archived",
        "account": job.account,
        "container": job.container,
        "blob_name": job.name,
        "immutable_version": job.source.generation,
        "source_size_bytes": job.size_bytes,
        "source_sha256": source_sha,
        "recovery_verified": True,
        "cleanup_status": "verified",
        "cleanup_verified": True,
        "cleanup_proof_id": "cleanup:proof",
        "cleanup_document": {
            "id": "cleanup:proof",
            "current_hours": [],
            "soh_record_ids": ["DEV-1:1"],
            "soh_documents_sha256": "a" * 64,
        },
        "delete_hold_verified": True,
        "delete_hold_proof_id": "delete-hold:proof",
        "recovery_document": {
            "container": "raw",
            "blob": f"sha256/{source_sha}.zip",
            "etag": '"recovery"',
            "sha256": source_sha,
            "bytes_verified": job.size_bytes,
        },
        "delete_hold_document": {
            "id": "delete-hold:proof",
            "container": "raw-delete-hold",
            "blob": f"source/hold/{source_sha}.zip",
            "etag": '"hold"',
            "sha256": source_sha,
            "bytes_verified": job.size_bytes,
        },
    }
    return key


def test_404_after_physical_delete_repairs_receipt_from_persisted_proofs():
    worker, queue, ledger, recovery, finalizer, seen = build_worker(
        delete=True,
        download_failure=MissingLanding("source is absent"),
    )
    recovery.delete_result = LandingDeleteResult(
        deleted=False, already_absent=True
    )
    job = parse_worker_job(json.dumps(event()), {"gov-primary": route()})
    key = _seed_absent_cleanup(ledger, job)

    assert worker.run_once() is WorkerOutcome.ACKED
    assert len(seen) == 1
    assert finalizer.calls == []
    assert ledger.summaries[key]["state"] == "raw_deleted"
    assert ledger.summaries[key]["already_absent"] is True
    assert recovery.deleted == 1
    assert queue.deleted == [("message-1", "receipt-1")]


def test_404_repair_never_authorizes_a_different_cleanup_child_after_aba():
    worker, queue, ledger, recovery, finalizer, seen = build_worker(
        delete=True,
        download_failure=MissingLanding("source is absent"),
    )
    recovery.delete_result = LandingDeleteResult(
        deleted=False, already_absent=True
    )
    job = parse_worker_job(json.dumps(event()), {"gov-primary": route()})
    key = _seed_absent_cleanup(ledger, job)
    original_require = ledger.require
    original_current_cleanup = ledger.current_cleanup
    original_current_delete_hold = ledger.current_delete_hold

    # Model separate Cosmos reads: the cleanup pointer advances to B while its
    # child is read, then returns to A before the final authorization callback.
    # The callback must compare against child B, not the stale initial summary A.
    def snapshot_require(source_key):
        return json.loads(json.dumps(original_require(source_key)))

    def current_cleanup_after_advance(source_key):
        summary = ledger.summaries[source_key]
        summary["cleanup_proof_id"] = "cleanup:proof-b"
        summary["cleanup_document"]["id"] = "cleanup:proof-b"
        return original_current_cleanup(source_key)

    def current_hold_after_cleanup_aba(source_key):
        ledger.summaries[source_key]["cleanup_proof_id"] = "cleanup:proof"
        return original_current_delete_hold(source_key)

    ledger.require = snapshot_require
    ledger.current_cleanup = current_cleanup_after_advance
    ledger.current_delete_hold = current_hold_after_cleanup_aba

    assert worker.run_once() is WorkerOutcome.RETRY
    assert len(seen) == 1
    assert finalizer.calls == []
    assert ledger.summaries[key]["state"] == "raw_archived"
    assert recovery.deleted == 0
    assert queue.deleted == []


def test_transient_publication_failure_never_deletes_or_acks():
    worker, queue, _ledger, recovery, *_ = build_worker(
        failure=RuntimeError("catalog unavailable"), delete=True
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert recovery.deleted == 0
    assert recovery.quarantined == 0
    assert queue.deleted == []


def test_archive_rehydration_is_transient_and_never_deletes_or_acks():
    worker, queue, _ledger, recovery, *_ = build_worker(
        failure=ArchivedRevisionRehydrating(
            "committed revision is rehydrate-pending-to-cool"
        ),
        delete=True,
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert recovery.deleted == 0
    assert recovery.quarantined == 0
    assert queue.deleted == []


def test_clock_invalid_acks_only_after_verified_quarantine_ledger_proof():
    worker, queue, ledger, recovery, *_ = build_worker(
        failure=SourceClockInvalid("capture timestamp is in the future")
    )

    assert worker.run_once() is WorkerOutcome.QUARANTINED
    assert recovery.quarantined == 1
    assert len(ledger.quarantine_calls) == 1
    assert ledger.quarantine_calls[0]["sha256"]
    assert queue.deleted == [("message-1", "receipt-1")]


def test_semantic_conflict_acks_only_after_verified_quarantine_ledger_proof():
    worker, queue, ledger, recovery, *_ = build_worker(
        failure=SemanticBurstConflict("range overlap conflict")
    )

    assert worker.run_once() is WorkerOutcome.QUARANTINED
    assert recovery.quarantined == 1
    assert len(ledger.quarantine_calls) == 1
    proof = ledger.quarantine_calls[0]
    assert proof["sha256"]
    assert proof["reason"] == "SemanticBurstConflict: range overlap conflict"
    assert queue.deleted == [("message-1", "receipt-1")]


def test_archive_working_set_violation_acks_only_after_verified_quarantine():
    worker, queue, ledger, recovery, *_ = build_worker(
        failure=InvalidAudioError("hour working-set limit exceeded")
    )

    assert worker.run_once() is WorkerOutcome.QUARANTINED
    assert recovery.quarantined == 1
    assert len(ledger.quarantine_calls) == 1
    assert ledger.quarantine_calls[0]["bytes_verified"] > 0
    assert queue.deleted == [("message-1", "receipt-1")]


def test_failed_quarantine_verification_leaves_poison_message_for_retry():
    worker, queue, ledger, recovery, *_ = build_worker(
        failure=SourceClockInvalid("bad clock"),
        quarantine_failure=RuntimeError("checksum mismatch"),
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert recovery.quarantined == 1
    assert ledger.quarantine_calls == []
    assert queue.deleted == []


def test_invalid_event_grid_job_is_not_downloaded_or_acked():
    payload = event(extra={"source_alias": "caller-value"})
    worker, queue, _ledger, _recovery, _finalizer, seen = build_worker(
        queue_content=json.dumps(payload)
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert seen == []
    assert queue.deleted == []


def test_worker_runs_bounded_reconciliation_on_start_and_configured_interval():
    class Reconciler:
        def __init__(self):
            self.calls = 0

        def scan_once(self):
            self.calls += 1
            return SimpleNamespace(
                blobs_scanned=1,
                jobs_enqueued=1,
                terminal_skipped=0,
                retry_suppressed=0,
                non_zip_skipped=0,
                aliases_scanned=1,
            )

    clock = SimpleNamespace(value=10.0)
    reconciler = Reconciler()
    worker, *_ = build_worker(
        reconcile_enabled=True,
        reconciler=reconciler,
        monotonic=lambda: clock.value,
        empty_queue=True,
    )

    assert worker.run_once() is WorkerOutcome.IDLE
    assert worker.run_once() is WorkerOutcome.IDLE
    assert reconciler.calls == 1

    clock.value += 60
    assert worker.run_once() is WorkerOutcome.IDLE
    assert reconciler.calls == 2


def test_worker_rate_limits_reconciliation_failure_and_keeps_queue_polling():
    class Reconciler:
        def __init__(self):
            self.calls = 0

        def scan_once(self):
            self.calls += 1
            raise RuntimeError("listing unavailable")

    clock = SimpleNamespace(value=10.0)
    reconciler = Reconciler()
    worker, queue, *_ = build_worker(
        reconcile_enabled=True,
        reconciler=reconciler,
        monotonic=lambda: clock.value,
        empty_queue=True,
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert queue.receive_calls == 1
    assert worker.run_once() is WorkerOutcome.IDLE
    assert queue.receive_calls == 2
    assert reconciler.calls == 1


# --- worker lane concurrency ------------------------------------------------
# Throughput was capped by one serial job per replica: receive_messages(
# messages_per_page=1) then the full download/decode/encode/verify pipeline,
# ~4.8s wall each at ~9% CPU. Scaling replicas cost 1.5 vCPU apiece to sit idle.
# Lanes run several independent Workers per process instead.

def test_worker_lanes_defaults_to_production_value(monkeypatch):
    """The default must track what production actually runs (8)."""
    monkeypatch.delenv("FINALIZER_WORKER_CONCURRENCY", raising=False)
    assert worker_module._worker_lanes() == 8


def test_worker_lanes_reads_env(monkeypatch):
    monkeypatch.setenv("FINALIZER_WORKER_CONCURRENCY", "8")
    assert worker_module._worker_lanes() == 8


@pytest.mark.parametrize("bad", ["0", "33", "-1", "eight", "1.5"])
def test_worker_lanes_rejects_out_of_range_or_garbage(monkeypatch, bad):
    monkeypatch.setenv("FINALIZER_WORKER_CONCURRENCY", bad)
    with pytest.raises(RuntimeConfigurationError):
        worker_module._worker_lanes()


def test_lane_failure_stops_the_whole_process():
    """A dead lane must not leave the container healthy but degraded."""
    stop = threading.Event()

    class Boom:
        def run_forever(self, **_kw):
            raise RuntimeError("lane died")

    worker_module._run_lane(Boom(), 3, stop, 0.01)
    assert stop.is_set()


def test_only_lane_zero_keeps_a_reconciler(monkeypatch):
    """N reconcilers would re-scan the same lexicographic prefix N times."""
    built = []

    class FakeWorker:
        def __init__(self):
            self.reconciler = object()
            self.ran = False

        def run_forever(self, *, stop=None, idle_seconds=None):
            self.ran = True
            if stop is not None:
                stop.set()

    def build():
        w = FakeWorker()
        built.append(w)
        return w

    monkeypatch.setenv("FINALIZER_WORKER_CONCURRENCY", "4")
    monkeypatch.setenv("FINALIZER_IDLE_POLL_S", "0.01")
    monkeypatch.setattr(worker_module, "build_worker_from_env", build)
    monkeypatch.setattr(worker_module.signal, "signal", lambda *_a, **_k: None)
    worker_module.main()

    assert len(built) == 4
    assert built[0].reconciler is not None
    assert all(w.reconciler is None for w in built[1:])
    assert all(w.ran for w in built)


def test_live_lanes_defaults_to_production_value(monkeypatch):
    """Two live lanes per replica, matching the deployed configuration."""
    monkeypatch.delenv("FINALIZER_LIVE_LANES", raising=False)
    assert worker_module._live_lanes(8) == 2


def test_live_lanes_reads_env(monkeypatch):
    monkeypatch.setenv("FINALIZER_LIVE_LANES", "3")
    assert worker_module._live_lanes(8) == 3


@pytest.mark.parametrize("bad", ["-1", "9", "many", ""])
def test_live_lanes_rejects_out_of_range_or_garbage(monkeypatch, bad):
    """More live lanes than lanes would silently mean 'all of them'."""
    monkeypatch.setenv("FINALIZER_LIVE_LANES", bad or " ")
    if bad == "":
        assert worker_module._live_lanes(8) == 2   # blank falls back to default
        return
    with pytest.raises(worker_module.RuntimeConfigurationError):
        worker_module._live_lanes(8)


def test_lanes_past_the_live_cutoff_are_archive_only(monkeypatch):
    """Live publication is globally rate limited; extra lanes must not park on it.

    Every lane holding a live queue client prefers live work (run_once polls it
    first), so without this only a handful can pass the global token bucket and
    the rest sleep instead of draining the backlog.
    """
    built = []

    class FakeWorker:
        def __init__(self):
            self.reconciler = object()
            self.live_queue = object()

        def run_forever(self, *, stop=None, idle_seconds=None):
            if stop is not None:
                stop.set()

    def build():
        w = FakeWorker()
        built.append(w)
        return w

    monkeypatch.setenv("FINALIZER_WORKER_CONCURRENCY", "6")
    monkeypatch.setenv("FINALIZER_LIVE_LANES", "2")
    monkeypatch.setenv("FINALIZER_IDLE_POLL_S", "0.01")
    monkeypatch.setattr(worker_module, "build_worker_from_env", build)
    monkeypatch.setattr(worker_module.signal, "signal", lambda *_a, **_k: None)
    worker_module.main()

    assert len(built) == 6
    assert all(w.live_queue is not None for w in built[:2])
    assert all(w.live_queue is None for w in built[2:])


def test_archive_only_lane_never_polls_the_live_queue():
    """The starvation fix itself: no live client means no live receive at all."""
    polled = []

    def receive(queue, lane):
        polled.append(lane)
        return None

    stub = SimpleNamespace(
        config=SimpleNamespace(mode=FinalizerMode.ACTIVE),
        live_queue=None,
        queue=object(),
        _receive_one=receive,
        _reconcile_if_due=lambda: False,
    )
    outcome = worker_module.BlobFinalizerWorker.run_once(stub)

    assert "live" not in polled          # would have parked on the token bucket
    assert polled == ["reconciliation"]
    assert outcome is worker_module.WorkerOutcome.IDLE


def test_single_lane_path_does_not_spawn_threads(monkeypatch):
    """lanes=1 must be byte-for-byte today's behaviour."""
    calls = {"built": 0}

    class FakeWorker:
        def run_forever(self, *, stop=None, idle_seconds=None):
            calls["threads"] = threading.active_count()

    def build():
        calls["built"] += 1
        return FakeWorker()

    monkeypatch.setenv("FINALIZER_WORKER_CONCURRENCY", "1")
    monkeypatch.setattr(worker_module, "build_worker_from_env", build)
    monkeypatch.setattr(worker_module.signal, "signal", lambda *_a, **_k: None)
    before = threading.active_count()
    worker_module.main()
    assert calls["built"] == 1
    assert calls["threads"] == before
