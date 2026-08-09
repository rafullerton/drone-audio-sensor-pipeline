"""Safety-sensitive configuration defaults."""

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
