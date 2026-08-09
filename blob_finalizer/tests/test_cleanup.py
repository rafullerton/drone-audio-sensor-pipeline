from __future__ import annotations

import copy
import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone

import numpy as np
import pytest
import soundfile as sf

from blob_finalizer.cleanup import (
    CanonicalCleanupVerificationError,
    CanonicalCleanupVerifier,
)
from blob_finalizer.config import SourceConfig
from blob_finalizer.ledger import canonical_source_key
from blob_finalizer.models import DownloadedSource, SourceRef
from blob_finalizer.source import GovMetadataResolver, deterministic_event_id


_RATE = 8_000
_CAPTURED_MS = int(
    datetime(2026, 8, 8, 20, tzinfo=timezone.utc).timestamp() * 1000
)
_HOUR = "2026/08/08/20"


def _source() -> tuple[DownloadedSource, np.ndarray]:
    pcm = ((np.arange(10 * _RATE, dtype=np.int32) % 30_001) - 15_000).astype(
        np.int16
    )
    wav = io.BytesIO()
    sf.write(wav, pcm, _RATE, format="WAV", subtype="PCM_16")
    metadata = {
        "device_id": "DEV",
        "group": "HI",
        "sample_rate": _RATE,
        "captured_ms": _CAPTURED_MS,
        "location": {"latitude": 21.3, "longitude": -157.8, "altitude": 3},
        "soh": {"battery_percent": 90, "temperature_c": 25},
    }
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("packet.json", json.dumps(metadata))
        archive.writestr("packet.wav", wav.getvalue())
    raw = payload.getvalue()
    return DownloadedSource(
        ref=SourceRef(
            account="gov",
            container="inbound",
            name="packet.zip",
            etag='"e1"',
        ),
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        file=io.BytesIO(raw),
    ), pcm


def _encode_flac(pcm: np.ndarray) -> bytes:
    stream = io.BytesIO()
    sf.write(stream, pcm, _RATE, format="FLAC", subtype="PCM_16")
    return stream.getvalue()


def _current_pair(
    pcm: np.ndarray,
    *,
    containing: bool = False,
    include_soh: bool = True,
) -> tuple[bytes, dict]:
    flac = _encode_flac(pcm)
    if containing:
        bursts = [{
            "seq": 0,
            "captured_ms": _CAPTURED_MS,
            "samples": len(pcm),
            "flac_bytes": len(flac),
        }]
    else:
        bursts = [
            {
                "seq": index,
                "captured_ms": _CAPTURED_MS + index * 5_000,
                "samples": 5 * _RATE,
                "flac_bytes": len(flac),
            }
            for index in range(len(pcm) // (5 * _RATE))
        ]
    soh = [{
        "id": f"DEV:{_CAPTURED_MS}",
        "device_id": "DEV",
        "captured_ms": _CAPTURED_MS,
        "battery_percent": 90,
    }] if include_soh else []
    clean = {
        "device_id": "DEV",
        "origin": "gov",
        "hour": _HOUR,
        "site": "Oahu",
        "sample_rate": _RATE,
        "burst_count": len(bursts),
        "total_samples": len(pcm),
        "duration_s": round(len(pcm) / _RATE, 2),
        "first_captured_ms": bursts[0]["captured_ms"],
        "last_captured_ms": bursts[-1]["captured_ms"],
        "hourly_flac_bytes": len(flac),
        "bursts": bursts,
        "sensor_info": {
            "device_id": "DEV",
            "site": "Oahu",
            "origin": "gov",
            "sample_rate": _RATE,
            "soh_record_count": len(soh),
            "first_soh_ms": _CAPTURED_MS if soh else None,
            "last_soh_ms": _CAPTURED_MS if soh else None,
            "latest": soh[-1] if soh else None,
        },
        "soh_records": soh,
    }
    audio_sha = hashlib.sha256(flac).hexdigest()
    transaction_id = hashlib.sha256(
        audio_sha.encode()
        + b"\0"
        + json.dumps(clean, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    manifest = {
        **clean,
        "_archive_commit": {
            "schema_version": 2,
            "transaction_id": transaction_id,
            "audio_blob": f"prod/DEV/{_HOUR}.revisions/{audio_sha}.flac",
            "audio_sha256": audio_sha,
        },
    }
    return flac, manifest


class FakeLedger:
    def __init__(self, summary: dict, hour: dict):
        self.summary = summary
        self.hour = hour

    def require(self, source_key):
        assert source_key == self.summary["source_key"]
        return copy.deepcopy(self.summary)

    def reconciliation(self, source_key):
        assert source_key == self.summary["source_key"]
        return {
            "source_key": source_key,
            "state": self.summary["state"],
            "expected_hours": 1,
            "expected_hour_proofs": copy.deepcopy(
                self.summary["expected_hour_proofs"]
            ),
            "hour_documents": 1,
            "decode_verified": self.summary["decode_verified"],
            "decoded_hour_proofs": copy.deepcopy(
                self.summary["decoded_hour_proofs"]
            ),
            "recovery_verified": self.summary["recovery_verified"],
            "hours": [copy.deepcopy(self.hour)],
            "events": [],
        }


class FakePublisher:
    def __init__(self, flac: bytes, manifest: dict):
        self.flac = flac
        self.manifest = manifest
        self.catalog_id = f"audio/prod/DEV/{_HOUR}.flac"
        commit = manifest["_archive_commit"]
        self.catalog = {
            "id": self.catalog_id.translate({ord(c): "_" for c in "/\\?#"}),
            "device_id": "DEV",
            "origin": "gov",
            "hour": _HOUR,
            "blob_path": f"audio/{commit['audio_blob']}",
            "catalog_id_path": self.catalog_id,
            "archive_transaction_id": commit["transaction_id"],
            "size_bytes": len(flac),
            "sample_rate": _RATE,
            "burst_count": manifest["burst_count"],
            "first_captured_ms": manifest["first_captured_ms"],
            "last_captured_ms": manifest["last_captured_ms"],
            "_etag": "catalog-etag-1",
        }
        record_id = f"DEV:{_CAPTURED_MS}"
        self.soh = {
            record_id: {
                "id": record_id,
                "device_id": "DEV",
                "captured_ms": _CAPTURED_MS,
                "battery_percent": 90,
                "_etag": "soh-etag-1",
            }
        }

    def manifest_path_for_identity(self, *, origin, device_id, hour_key):
        return f"audio/manifests/prod/{device_id}/{hour_key}.manifest.json"

    def read_current_hour(self, *, origin, device_id, hour_key):
        assert (origin, device_id, hour_key) == ("gov", "DEV", _HOUR)
        return self.flac, copy.deepcopy(self.manifest)

    def is_current_commit(
        self, *, origin, device_id, hour_key, transaction_id
    ):
        return (
            origin,
            device_id,
            hour_key,
            transaction_id,
        ) == (
            "gov",
            "DEV",
            _HOUR,
            self.manifest["_archive_commit"]["transaction_id"],
        )

    def read_catalog_entry(self, device_id, catalog_id_path):
        assert device_id == "DEV"
        if catalog_id_path != self.catalog_id or self.catalog is None:
            raise RuntimeError("catalog row missing")
        return copy.deepcopy(self.catalog)

    def read_soh_history_record(self, device_id, record_id):
        assert device_id == "DEV"
        if record_id not in self.soh:
            raise RuntimeError("SOH Cosmos record missing")
        return copy.deepcopy(self.soh[record_id])


class NoVoice:
    @staticmethod
    def score(_pcm, _sample_rate):
        return 0.0


class AllVoice:
    @staticmethod
    def score(_pcm, _sample_rate):
        return 1.0


class SimpleVoice:
    def __init__(self, score):
        self._score = score

    def score(self, _pcm, _sample_rate):
        return self._score


class VoiceForDigest:
    def __init__(self, pcm: np.ndarray):
        self.digest = hashlib.sha256(
            np.ascontiguousarray(pcm, dtype="<i2").tobytes()
        ).hexdigest()

    def score(self, pcm, _sample_rate):
        digest = hashlib.sha256(
            np.ascontiguousarray(pcm, dtype="<i2").tobytes()
        ).hexdigest()
        return 1.0 if digest == self.digest else 0.0


def _fixture(*, containing: bool = False, voice=None):
    source, pcm = _source()
    flac, manifest = _current_pair(pcm, containing=containing)
    publisher = FakePublisher(flac, manifest)
    source_key = canonical_source_key(
        source.ref.account,
        source.ref.container,
        source.ref.name,
        source.ref.generation,
    )
    events = [
        deterministic_event_id(source.source_id, 0, offset)
        for offset in (0, 5 * _RATE)
    ]
    identity_sha = hashlib.sha256("\n".join(sorted(events)).encode()).hexdigest()
    expected_proof = {
        "identity": f"DEV/{_HOUR}",
        "device_id": "DEV",
        "hour_key": _HOUR,
        "expected_intervals": 2,
        "expected_samples": 10 * _RATE,
        "interval_identities_sha256": identity_sha,
    }
    summary = {
        "id": "source",
        "source_key": source_key,
        "state": "raw_archived",
        "account": source.ref.account,
        "container": source.ref.container,
        "blob_name": source.ref.name,
        "immutable_version": source.ref.generation,
        "source_sha256": source.sha256,
        "source_size_bytes": source.size_bytes,
        "created_ms": _CAPTURED_MS + 60_000,
        "expected_hours": 1,
        "committed_hours": 1,
        "expected_hour_proofs": [expected_proof],
        "decoded_hour_proofs": [expected_proof],
        "decode_verified": True,
        "soh_history_committed": True,
        "soh_disposition": "written",
        "soh_history_record_ids": [f"DEV:{_CAPTURED_MS}"],
        "recovery_verified": True,
    }
    hour = {
        "id": "hour:1",
        "source_key": source_key,
        "kind": "hour",
        "schema_version": 1,
        "identity": f"DEV/{_HOUR}",
        "device_id": "DEV",
        "hour_key": _HOUR,
        "expected_intervals": 2,
        "retained_intervals": 2,
        "voice_omitted_intervals": 0,
        "expected_samples": 10 * _RATE,
        "retained_samples": 10 * _RATE,
        "disposition": "committed",
        "interval_identities_sha256": identity_sha,
        # Deliberately stale: a later canonical merge superseded this generation.
        "transaction_id": "old-ledger-transaction",
        "audio_sha256": "a" * 64,
        "manifest_path": f"audio/manifests/prod/DEV/{_HOUR}.manifest.json",
        "catalog_id_path": publisher.catalog_id,
        "summary_counted": True,
    }
    ledger = FakeLedger(summary, hour)
    verifier = CanonicalCleanupVerifier(
        ledger=ledger,
        source_config=SourceConfig(),
        resolver=GovMetadataResolver(),
        publisher=publisher,
        voice=voice or NoVoice(),
        voice_threshold=0.5,
    )
    return verifier, source, source_key, ledger, publisher, pcm


def test_superseded_current_transaction_passes_with_exact_pcm_coverage():
    verifier, source, source_key, ledger, publisher, _pcm = _fixture()

    proof = verifier.verify(source, source_key)

    assert proof.hours[0].transaction_id == (
        publisher.manifest["_archive_commit"]["transaction_id"]
    )
    assert proof.hours[0].transaction_id != ledger.hour["transaction_id"]
    assert proof.retained_intervals == 2
    assert proof.voice_omitted_intervals == 0
    assert len(proof.coverage_sha256) == 64
    assert len(proof.evidence_sha256) == 64
    assert source.file.tell() == 0


def test_source_intervals_may_be_contained_in_a_larger_canonical_burst():
    verifier, source, source_key, _ledger, _publisher, _pcm = _fixture(
        containing=True
    )

    proof = verifier.verify(source, source_key)

    assert proof.retained_intervals == 2
    assert proof.hours[0].retained_samples == 10 * _RATE


def test_absent_pcm_must_exactly_equal_recorded_voice_omissions():
    verifier, source, source_key, ledger, _publisher, pcm = _fixture()
    flac, manifest = _current_pair(pcm[: 5 * _RATE])
    verifier._publisher = FakePublisher(flac, manifest)
    ledger.hour.update({
        "retained_intervals": 1,
        "voice_omitted_intervals": 1,
        "retained_samples": 5 * _RATE,
        "catalog_id_path": verifier._publisher.catalog_id,
    })
    verifier._voice = VoiceForDigest(pcm[5 * _RATE:])

    proof = verifier.verify(source, source_key)

    assert proof.retained_intervals == 1
    assert proof.voice_omitted_intervals == 1
    assert proof.hours[0].voice_omitted_samples == 5 * _RATE
    assert proof.hours[0].retained_identities_sha256 != (
        proof.hours[0].voice_omitted_identities_sha256
    )


def test_unrecorded_absent_pcm_fails_closed():
    verifier, source, source_key, _ledger, _publisher, pcm = _fixture()
    flac, manifest = _current_pair(pcm[: 5 * _RATE])
    verifier._publisher = FakePublisher(flac, manifest)
    verifier._voice = AllVoice()

    with pytest.raises(
        CanonicalCleanupVerificationError, match="coverage does not match"
    ):
        verifier.verify(source, source_key)


def test_wrong_interval_cannot_be_relabelled_as_the_voice_omission():
    verifier, source, source_key, ledger, _publisher, pcm = _fixture()
    second = pcm[5 * _RATE:]
    flac, manifest = _current_pair(second)
    manifest["bursts"][0]["captured_ms"] = _CAPTURED_MS + 5_000
    manifest["first_captured_ms"] = _CAPTURED_MS + 5_000
    manifest["last_captured_ms"] = _CAPTURED_MS + 5_000
    clean = dict(manifest)
    clean.pop("_archive_commit")
    audio_sha = hashlib.sha256(flac).hexdigest()
    transaction_id = hashlib.sha256(
        audio_sha.encode()
        + b"\0"
        + json.dumps(clean, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    manifest["_archive_commit"] = {
        "schema_version": 2,
        "transaction_id": transaction_id,
        "audio_blob": f"prod/DEV/{_HOUR}.revisions/{audio_sha}.flac",
        "audio_sha256": audio_sha,
    }
    verifier._publisher = FakePublisher(flac, manifest)
    verifier._voice = VoiceForDigest(second)
    ledger.hour.update({
        "retained_intervals": 1,
        "voice_omitted_intervals": 1,
        "retained_samples": 5 * _RATE,
        "catalog_id_path": verifier._publisher.catalog_id,
    })

    with pytest.raises(
        CanonicalCleanupVerificationError,
        match="does not meet the voice-omission threshold",
    ):
        verifier.verify(source, source_key)


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -0.1, 1.1])
def test_invalid_voice_score_cannot_authorize_an_omission(score):
    verifier, source, source_key, ledger, _publisher, pcm = _fixture()
    flac, manifest = _current_pair(pcm[: 5 * _RATE])
    verifier._publisher = FakePublisher(flac, manifest)
    ledger.hour.update({
        "retained_intervals": 1,
        "voice_omitted_intervals": 1,
        "retained_samples": 5 * _RATE,
        "catalog_id_path": verifier._publisher.catalog_id,
    })
    verifier._voice = SimpleVoice(score)

    with pytest.raises(
        CanonicalCleanupVerificationError,
        match=r"score outside \[0, 1\]",
    ):
        verifier.verify(source, source_key)


def test_missing_source_soh_disposition_fails_closed():
    verifier, source, source_key, ledger, _publisher, _pcm = _fixture()
    ledger.summary["soh_disposition"] = "not_present"
    ledger.summary["soh_history_record_ids"] = []

    with pytest.raises(
        CanonicalCleanupVerificationError, match="SOH disposition"
    ):
        verifier.verify(source, source_key)


def test_missing_soh_cosmos_record_fails_closed():
    verifier, source, source_key, _ledger, publisher, _pcm = _fixture()
    publisher.soh.clear()

    with pytest.raises(CanonicalCleanupVerificationError, match="SOH Cosmos"):
        verifier.verify(source, source_key)


def test_manifest_soh_content_must_equal_current_cosmos_record():
    verifier, source, source_key, _ledger, publisher, _pcm = _fixture()
    publisher.soh[f"DEV:{_CAPTURED_MS}"]["battery_percent"] = 1

    with pytest.raises(
        CanonicalCleanupVerificationError,
        match="SOH content differs between Cosmos",
    ):
        verifier.verify(source, source_key)


def test_current_manifest_without_soh_fails_closed():
    verifier, source, source_key, _ledger, publisher, pcm = _fixture()
    publisher.flac, publisher.manifest = _current_pair(pcm, include_soh=False)

    with pytest.raises(CanonicalCleanupVerificationError, match="embedded SOH"):
        verifier.verify(source, source_key)


def test_missing_current_catalog_row_fails_closed():
    verifier, source, source_key, _ledger, publisher, _pcm = _fixture()
    publisher.catalog = None

    with pytest.raises(CanonicalCleanupVerificationError, match="catalog row missing"):
        verifier.verify(source, source_key)


def test_policy_omitted_hour_is_never_deletable():
    verifier, source, source_key, ledger, _publisher, _pcm = _fixture()
    ledger.hour.update({
        "disposition": "policy_omitted",
        "retained_intervals": 0,
        "voice_omitted_intervals": 2,
        "retained_samples": 0,
        "transaction_id": "",
        "audio_sha256": "",
        "manifest_path": "",
        "catalog_id_path": "",
    })

    with pytest.raises(CanonicalCleanupVerificationError, match="policy_omitted"):
        verifier.verify(source, source_key)


def test_time_aligned_pcm_mismatch_fails_closed():
    verifier, source, source_key, _ledger, publisher, pcm = _fixture()
    changed = pcm.copy()
    changed[123] += 1
    publisher.flac, publisher.manifest = _current_pair(changed)
    replacement = FakePublisher(publisher.flac, publisher.manifest)
    verifier._publisher = replacement

    with pytest.raises(CanonicalCleanupVerificationError, match="PCM differs"):
        verifier.verify(source, source_key)


def test_lightweight_refence_rejects_post_verification_manifest_catalog_and_soh_drift():
    verifier, source, source_key, _ledger, publisher, _pcm = _fixture()
    proof = verifier.verify(source, source_key)
    assert verifier.refence(proof)

    publisher.catalog["site"] = "drifted"
    with pytest.raises(CanonicalCleanupVerificationError, match="catalog row changed"):
        verifier.refence(proof)
    publisher.catalog.pop("site")

    publisher.soh[f"DEV:{_CAPTURED_MS}"]["battery_percent"] = 1
    with pytest.raises(CanonicalCleanupVerificationError, match="SOH documents changed"):
        verifier.refence(proof)
    publisher.soh[f"DEV:{_CAPTURED_MS}"]["battery_percent"] = 90

    publisher.manifest["_archive_commit"]["transaction_id"] = "0" * 64
    with pytest.raises(CanonicalCleanupVerificationError, match="was superseded"):
        verifier.refence(proof)
