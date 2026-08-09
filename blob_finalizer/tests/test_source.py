from __future__ import annotations

import hashlib
import io
import json
import tempfile
import zipfile
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from blob_finalizer.config import SourceConfig
from blob_finalizer.models import (
    ArchiveOnlyReason,
    DownloadedSource,
    SourceRef,
    TimestampStatus,
)
from blob_finalizer.source import (
    GovMetadataResolver,
    InvalidAudioError,
    SourceError,
    UnsafeArchiveError,
    deterministic_event_id,
    open_packet,
    stream_download,
)


def _source_ref(*, etag: str = '"etag-1"', version_id: str = "") -> SourceRef:
    return SourceRef(
        account="govaccount",
        container="inbound",
        name="folder/packet.zip",
        etag=etag,
        version_id=version_id,
        uploaded_ms=9_999_999_999_999,
    )


def _downloaded(payload: bytes, *, etag: str = '"etag-1"') -> DownloadedSource:
    return DownloadedSource(
        ref=_source_ref(etag=etag),
        sha256=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
        file=io.BytesIO(payload),
    )


def _wav_bytes(*, seconds: int, channels: int, sample_rate: int) -> tuple[bytes, np.ndarray]:
    frames = seconds * sample_rate
    pcm = np.arange(frames * channels, dtype=np.int16).reshape(frames, channels)
    wav = io.BytesIO()
    sf.write(wav, pcm, sample_rate, format="WAV", subtype="PCM_16")
    return wav.getvalue(), pcm


def _packet_zip(
    *,
    seconds: int = 10,
    channels: int = 1,
    sample_rate: int = 10,
    captured_ms: int | None = None,
    include_time: bool = True,
    compression: int = zipfile.ZIP_STORED,
    metadata_updates: dict | None = None,
    extra_members: dict[str, bytes] | None = None,
) -> tuple[bytes, np.ndarray, dict]:
    wav, pcm = _wav_bytes(
        seconds=seconds, channels=channels, sample_rate=sample_rate
    )
    metadata = {
        "device_id": "TEST",
        "group": "HI",
        "sample_rate": sample_rate,
        "num_channels": channels,
        "location": {
            "latitude": 21.3,
            "longitude": -157.8,
            "altitude": 4,
        },
        "soh": {"battery_percent": 87.9, "temperature_c": 24.6},
    }
    if include_time:
        metadata["captured_ms"] = captured_ms if captured_ms is not None else 1_700_000_000_000
    metadata.update(metadata_updates or {})
    packet = io.BytesIO()
    with zipfile.ZipFile(packet, "w", compression=compression) as archive:
        archive.writestr("packet.json", json.dumps(metadata, sort_keys=True))
        archive.writestr("packet.wav", wav)
        for name, value in (extra_members or {}).items():
            archive.writestr(name, value)
    return packet.getvalue(), pcm, metadata


class _ChunkDownloader:
    def __init__(
        self,
        payload: bytes,
        chunk_size: int,
        ref: SourceRef,
        *,
        properties_etag: str | None = None,
    ):
        self.payload = payload
        self.chunk_size = chunk_size
        self.properties = SimpleNamespace(
            size=len(payload),
            etag=ref.etag if properties_etag is None else properties_etag,
            version_id=ref.version_id,
        )
        self.readall_called = False

    def chunks(self):
        for offset in range(0, len(self.payload), self.chunk_size):
            yield self.payload[offset : offset + self.chunk_size]

    def readall(self):
        self.readall_called = True
        raise AssertionError("readall must never be used")


class _Container:
    def __init__(self, downloader: _ChunkDownloader):
        self.downloader = downloader
        self.calls = []

    def download_blob(self, name, **kwargs):
        self.calls.append((name, kwargs))
        return self.downloader


def test_stream_download_is_chunked_seekable_spooled_and_hashes_separately():
    payload = bytes(range(100))
    ref = _source_ref(version_id="version-7")
    downloader = _ChunkDownloader(payload, chunk_size=13, ref=ref)
    container = _Container(downloader)
    config = SourceConfig(
        download_chunk_bytes=16,
        spool_memory_bytes=8,
        max_source_bytes=1024,
    )

    with stream_download(container, ref, config) as source:
        assert source.source_id == ref.source_id
        assert source.sha256 == hashlib.sha256(payload).hexdigest()
        assert source.sha256 not in source.source_id
        assert source.size_bytes == len(payload)
        assert source.file.seekable()
        assert source.file.read() == payload
        assert source.file._rolled is True  # SpooledTemporaryFile crossed 8 bytes.

    assert downloader.readall_called is False
    assert container.calls[0][0] == ref.name
    assert container.calls[0][1]["etag"] == ref.etag
    assert container.calls[0][1]["version_id"] == ref.version_id
    assert container.calls[0][1]["max_concurrency"] == 1


@pytest.mark.parametrize(
    ("queued_etag", "download_etag"),
    [
        ("0x8DEF61EC896045F", '"0x8DEF61EC896045F"'),
        ('"0x8DEF61EC896045F"', "0x8DEF61EC896045F"),
    ],
)
def test_stream_download_accepts_equivalent_bare_and_quoted_azure_etags(
    queued_etag: str,
    download_etag: str,
):
    payload = b"canary"
    listed = _source_ref(etag=queued_etag)
    downloader = _ChunkDownloader(
        payload,
        chunk_size=len(payload),
        ref=listed,
        properties_etag=download_etag,
    )
    container = _Container(downloader)

    with stream_download(container, listed) as source:
        assert source.ref.etag == download_etag
        assert source.ref.generation == listed.generation
        assert source.ref.source_id == listed.source_id

    # Representation normalization is identity-only. The transport fence must
    # remain the exact ETag received from the queue/list operation.
    assert container.calls[0][1]["etag"] == queued_etag
    assert container.calls[0][1]["match_condition"]


def test_stream_download_rejects_a_genuinely_different_azure_etag():
    listed = _source_ref(etag="0x8DEF61EC896045F")
    downloader = _ChunkDownloader(
        b"canary",
        chunk_size=6,
        ref=listed,
        properties_etag='"0x8DEF61EC8960460"',
    )

    with pytest.raises(SourceError, match="source ETag changed"):
        stream_download(_Container(downloader), listed)


def test_stream_download_rejects_a_downloader_that_breaks_the_chunk_bound():
    ref = _source_ref()
    downloader = _ChunkDownloader(b"x" * 33, chunk_size=33, ref=ref)
    config = SourceConfig(
        download_chunk_bytes=32,
        spool_memory_bytes=16,
        max_source_bytes=1024,
    )

    with pytest.raises(SourceError, match="chunk 33 exceeds"):
        stream_download(_Container(downloader), ref, config)


def test_multichannel_cross_hour_is_time_major_bounded_and_contract_compatible(monkeypatch):
    captured_ms = int(
        datetime(2026, 1, 1, 23, 59, 55, tzinfo=timezone.utc).timestamp() * 1000
    )
    payload, expected_pcm, _ = _packet_zip(
        seconds=15, channels=2, sample_rate=10, captured_ms=captured_ms
    )
    source = _downloaded(payload)
    resolver = GovMetadataResolver(
        locate=lambda *_: pytest.fail("known HI group should not geocode")
    )
    original_read = sf.SoundFile.read
    requested_frames: list[int] = []

    def bounded_read(sound_file, frames=-1, *args, **kwargs):
        requested_frames.append(frames)
        assert 0 < frames <= 50
        return original_read(sound_file, frames=frames, *args, **kwargs)

    monkeypatch.setattr(sf.SoundFile, "read", bounded_read)
    try:
        with open_packet(
            source, resolver, now_ms=captured_ms + 60_000
        ) as packet:
            assert packet.descriptor.expected_intervals == 6
            assert packet.descriptor.channels == 2
            assert packet.descriptor.interval_frames == 50
            assert packet.descriptor.metadata.site == "Honolulu"
            assert packet.descriptor.metadata.stream == "audio_bursts"
            assert packet.descriptor.metadata.ring == "quad"
            assert packet.descriptor.metadata.normalized_soh == {
                "captured_ms": captured_ms,
                "sohReportedAtMs": captured_ms,
                "deviceType": "ENSCO station",
                "batteryPercent": 87,
                "batteryTemperatureDeciC": 246,
                "latitude": 21.3,
                "longitude": -157.8,
                "altitude": 4,
                "location": {
                    "ts": captured_ms,
                    "accM": None,
                    "lat": 21.3,
                    "lon": -157.8,
                },
            }
            intervals = list(packet.iter_intervals())

        assert requested_frames == [50, 50, 50]
        assert [item.source_channel for item in intervals] == [0, 1, 0, 1, 0, 1]
        assert [item.source_offset_samples for item in intervals] == [0, 0, 50, 50, 100, 100]
        assert [item.device_id for item in intervals] == [
            "TEST_1", "TEST_2", "TEST_1", "TEST_2", "TEST_1", "TEST_2"
        ]
        assert [item.hour_key for item in intervals] == [
            "2026/01/01/23",
            "2026/01/01/23",
            "2026/01/02/00",
            "2026/01/02/00",
            "2026/01/02/00",
            "2026/01/02/00",
        ]
        assert all(item.pcm.nbytes <= 50 * 2 for item in intervals)
        np.testing.assert_array_equal(intervals[0].pcm, expected_pcm[:50, 0])
        np.testing.assert_array_equal(intervals[1].pcm, expected_pcm[:50, 1])
        assert all(item.archive_mode == "blob_source" for item in intervals)
        assert all(item.timestamp_valid for item in intervals)
    finally:
        source.close()


def test_event_id_is_stable_per_generation_channel_offset_and_not_content_hash():
    payload, _, _ = _packet_zip(seconds=5, channels=2)
    first = _downloaded(payload, etag='"generation-a"')
    retry = _downloaded(payload, etag='"generation-a"')
    replacement = _downloaded(payload, etag='"generation-b"')
    resolver = GovMetadataResolver()
    try:
        with open_packet(first, resolver, now_ms=1_700_000_001_000) as packet:
            first_intervals = list(packet.iter_intervals())
        with open_packet(retry, resolver, now_ms=1_700_000_001_000) as packet:
            retry_intervals = list(packet.iter_intervals())
        with open_packet(replacement, resolver, now_ms=1_700_000_001_000) as packet:
            replacement_intervals = list(packet.iter_intervals())

        assert [i.event_id for i in first_intervals] == [
            i.event_id for i in retry_intervals
        ]
        assert first_intervals[0].event_id == deterministic_event_id(
            first.ref.source_id, 0, 0
        )
        assert first_intervals[0].event_id != first_intervals[1].event_id
        assert first_intervals[0].event_id != replacement_intervals[0].event_id
        # A renamed/replaced source changes delivery identity, while semantic
        # archive overlap identity still converges for the same time and PCM.
        assert first_intervals[0].interval_key == replacement_intervals[0].interval_key
        assert first_intervals[0].burst_id == replacement_intervals[0].burst_id
        assert first.sha256 == replacement.sha256
    finally:
        first.close()
        retry.close()
        replacement.close()


@pytest.mark.parametrize(
    "payload_factory, message",
    [
        (
            lambda: _packet_zip(extra_members={"surprise.txt": b"x"})[0],
            "members",
        ),
        (
            lambda: _packet_zip(extra_members={"../escape.json": b"{}"})[0],
            "members",
        ),
    ],
)
def test_rejects_ambiguous_or_extra_zip_members(payload_factory, message):
    source = _downloaded(payload_factory())
    try:
        with pytest.raises(UnsafeArchiveError, match=message):
            open_packet(source, GovMetadataResolver(), now_ms=1_700_000_001_000)
    finally:
        source.close()


def test_rejects_zip_bomb_compression_ratio_before_wav_decode():
    packet = io.BytesIO()
    with zipfile.ZipFile(packet, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("packet.json", json.dumps({"captured_ms": 1_700_000_000_000}))
        archive.writestr("packet.wav", b"\0" * 100_000)
    source = _downloaded(packet.getvalue())
    config = replace(SourceConfig(), max_compression_ratio=10)
    try:
        with pytest.raises(UnsafeArchiveError, match="compression ratio"):
            open_packet(
                source,
                GovMetadataResolver(),
                config,
                now_ms=1_700_000_001_000,
            )
    finally:
        source.close()


@pytest.mark.parametrize(
    "packet_kwargs,config,match",
    [
        (
            {"sample_rate": 10},
            replace(SourceConfig(), max_sample_rate_hz=9),
            "sample rate",
        ),
        (
            {"channels": 2},
            replace(SourceConfig(), max_channels=1),
            "channel count",
        ),
        (
            {"channels": 2, "sample_rate": 10},
            replace(SourceConfig(), max_interval_pcm_bytes=199),
            "decoded interval",
        ),
        (
            {"sample_rate": 10, "metadata_updates": {"sample_rate": 11}},
            SourceConfig(),
            "must match",
        ),
    ],
)
def test_rejects_unbounded_or_inconsistent_pcm_shape(
    packet_kwargs, config, match
):
    payload, _, _ = _packet_zip(seconds=5, **packet_kwargs)
    source = _downloaded(payload)
    try:
        with pytest.raises(InvalidAudioError, match=match):
            open_packet(
                source,
                GovMetadataResolver(),
                config,
                now_ms=1_700_000_001_000,
            )
    finally:
        source.close()


def test_missing_timestamp_is_archive_only_and_never_uses_upload_time():
    payload, _, _ = _packet_zip(seconds=5, include_time=False)
    source = _downloaded(payload)
    try:
        with open_packet(
            source, GovMetadataResolver(), now_ms=1_800_000_000_000
        ) as packet:
            assert packet.descriptor.metadata.captured_ms is None
            assert packet.descriptor.metadata.timestamp_status is TimestampStatus.MISSING
            interval = next(packet.iter_intervals())

        assert interval.captured_ms is None
        assert interval.captured_ms != source.ref.uploaded_ms
        assert interval.hour_key is None
        assert interval.eligible_until_ms is None
        assert interval.archive_only_reason is ArchiveOnlyReason.INVALID_TIME
        assert interval.archive_only
    finally:
        source.close()


def test_implausibly_future_timestamp_is_preserved_but_never_live_eligible():
    now_ms = 1_800_000_000_000
    future_ms = now_ms + 60 * 60 * 1000
    payload, _, _ = _packet_zip(seconds=5, captured_ms=future_ms)
    source = _downloaded(payload)
    try:
        with open_packet(source, GovMetadataResolver(), now_ms=now_ms) as packet:
            interval = next(packet.iter_intervals())
        assert interval.captured_ms == future_ms
        assert interval.timestamp_status is TimestampStatus.FUTURE
        assert interval.hour_key is not None
        assert interval.eligible_until_ms is None
        assert interval.archive_only_reason is ArchiveOnlyReason.INVALID_TIME
    finally:
        source.close()


def test_source_ref_requires_a_generation_fence():
    with pytest.raises(ValueError, match="ETag or version"):
        SourceRef(account="a", container="c", name="packet.zip")
