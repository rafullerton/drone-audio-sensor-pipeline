"""Safety-sensitive configuration defaults."""

from pathlib import Path

import pytest

from archiver.config import Config


def test_outbox_is_enabled_by_default(monkeypatch):
    monkeypatch.delenv("ARCHIVER_OUTBOX_ENABLED", raising=False)
    assert Config().outbox_enabled is True


def test_outbox_can_be_explicitly_disabled(monkeypatch):
    monkeypatch.setenv("ARCHIVER_OUTBOX_ENABLED", "false")
    assert Config().outbox_enabled is False


def test_outbox_bool_accepts_whitespace_but_rejects_typos(monkeypatch):
    monkeypatch.setenv("ARCHIVER_OUTBOX_ENABLED", " true ")
    assert Config().outbox_enabled is True

    monkeypatch.setenv("ARCHIVER_OUTBOX_ENABLED", "tru")
    with pytest.raises(ValueError, match="ARCHIVER_OUTBOX_ENABLED"):
        Config()


def test_main_voice_bypass_is_explicit_and_strict(monkeypatch):
    monkeypatch.delenv("ARCHIVER_MAIN_BYPASS_VOICE", raising=False)
    assert Config().redis.main_bypass_voice is False

    monkeypatch.setenv("ARCHIVER_MAIN_BYPASS_VOICE", "true")
    assert Config().redis.main_bypass_voice is True

    monkeypatch.setenv("ARCHIVER_MAIN_BYPASS_VOICE", "maybe")
    with pytest.raises(ValueError, match="ARCHIVER_MAIN_BYPASS_VOICE"):
        Config()


def test_redis_batch_stays_below_production_headroom_boundary(monkeypatch):
    monkeypatch.delenv("ARCHIVER_REDIS_BATCH_COUNT", raising=False)
    assert Config().redis.batch_count == 64
    assert Config().redis.batch_count < 100

    for unsafe in ("0", "100"):
        monkeypatch.setenv("ARCHIVER_REDIS_BATCH_COUNT", unsafe)
        with pytest.raises(ValueError, match="ARCHIVER_REDIS_BATCH_COUNT"):
            Config()


def test_both_terraform_archivers_pin_the_safe_redis_batch_contract():
    terraform = Path(__file__).resolve().parents[2] / "infra" / "terraform"
    variables = (terraform / "variables.tf").read_text()
    assert 'variable "archiver_redis_batch_count"' in variables
    assert "default     = 64" in variables

    expected = 'name  = "ARCHIVER_REDIS_BATCH_COUNT"\n        value = tostring(var.archiver_redis_batch_count)'
    for name in ("archiver.tf", "archiver_owa.tf"):
        deployment = (terraform / name).read_text()
        assert deployment.count(expected) == 1
        assert deployment.count(
            "condition     = local.archiver_redis_batch_headroom_safe"
        ) == 1


def test_blob_source_skip_defaults_fail_closed(monkeypatch):
    monkeypatch.delenv("ARCHIVER_BLOB_SOURCE_SKIP_ENABLED", raising=False)
    monkeypatch.delenv("ARCHIVER_BLOB_SOURCE_ALLOWLIST_JSON", raising=False)
    config = Config()
    assert config.blob_source_skip_enabled is False
    assert config.blob_source_allowlist == frozenset()


def test_blob_source_skip_requires_a_strict_nonempty_json_allowlist(monkeypatch):
    monkeypatch.setenv("ARCHIVER_BLOB_SOURCE_SKIP_ENABLED", "true")
    monkeypatch.setenv("ARCHIVER_BLOB_SOURCE_ALLOWLIST_JSON", '["gov-primary"]')
    assert Config().blob_source_allowlist == frozenset({"gov-primary"})

    monkeypatch.setenv("ARCHIVER_BLOB_SOURCE_ALLOWLIST_JSON", "[]")
    with pytest.raises(ValueError, match="requires a non-empty"):
        Config()

    monkeypatch.setenv("ARCHIVER_BLOB_SOURCE_ALLOWLIST_JSON", '"gov-primary"')
    with pytest.raises(ValueError, match="JSON string array"):
        Config()


def test_archive_partition_cutover_is_explicit_paired_and_hour_aligned(monkeypatch):
    monkeypatch.setenv("ARCHIVER_WINDOW_SECONDS", "900")
    monkeypatch.setenv("ARCHIVER_PRE_CUTOVER_WINDOW_SECONDS", "3600")
    with pytest.raises(ValueError, match="configured together"):
        Config()

    monkeypatch.setenv("ARCHIVER_PARTITION_CUTOVER_MS", "1786097700000")
    with pytest.raises(ValueError, match="align to a UTC hour"):
        Config()

    monkeypatch.setenv("ARCHIVER_PARTITION_CUTOVER_MS", "1786096800000")
    config = Config()
    assert config.batch.pre_cutover_window_seconds == 3600
    assert config.batch.partition_cutover_ms == 1786096800000


def test_decoded_archive_pcm_limit_is_positive_and_explicit(monkeypatch):
    monkeypatch.setenv("ARCHIVER_MAX_ARCHIVE_PCM_BYTES", "123456")
    assert Config().batch.max_archive_pcm_bytes == 123456

    monkeypatch.setenv("ARCHIVER_MAX_ARCHIVE_PCM_BYTES", "0")
    with pytest.raises(ValueError, match="MAX_ARCHIVE_PCM_BYTES"):
        Config()
