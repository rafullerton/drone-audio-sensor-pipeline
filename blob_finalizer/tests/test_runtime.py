from __future__ import annotations

import pytest

from blob_finalizer.runtime import FinalizerConfig, FinalizerMode


def _active_config(**overrides) -> FinalizerConfig:
    values = {
        "mode": FinalizerMode.ACTIVE,
        "source_allowlist": ("gov-primary",),
        "archive_hole_window_seconds": 900,
        "archive_non_owa_hole_window_seconds": 3600,
    }
    values.update(overrides)
    return FinalizerConfig(**values)


def test_landing_deletion_requires_an_explicit_cleanup_allowlist():
    with pytest.raises(ValueError, match="explicit source cleanup allowlist"):
        _active_config(delete_landing_enabled=True)


def test_cleanup_selection_requires_enabled_deletion_and_exact_source_key():
    selected = _active_config(
        delete_landing_enabled=True,
        delete_source_allowlist=("immutable-source-key",),
    )
    disabled = _active_config(
        delete_landing_enabled=False,
        delete_source_allowlist=("immutable-source-key",),
    )

    assert selected.source_cleanup_allowed(
        "immutable-source-key", "older/packet.zip"
    )
    assert not selected.source_cleanup_allowed(
        "some-other-source-key", "older/other.zip"
    )
    assert not disabled.source_cleanup_allowed(
        "immutable-source-key", "older/packet.zip"
    )


def test_literal_wildcard_explicitly_selects_every_source_for_cleanup():
    config = _active_config(
        delete_landing_enabled=True,
        delete_source_allowlist=("*",),
    )

    assert config.source_cleanup_allowed("source-a", "older/a.zip")
    assert config.source_cleanup_allowed("source-b", "older/b.zip")


def test_cleanup_wildcard_cannot_be_combined_with_exact_source_keys(
    monkeypatch,
):
    with pytest.raises(ValueError, match="wildcard.*only"):
        _active_config(
            delete_landing_enabled=True,
            delete_source_allowlist=("*", "immutable-source-key"),
        )

    monkeypatch.setenv("FINALIZER_MODE", "active")
    monkeypatch.setenv("FINALIZER_SOURCE_ALLOWLIST_JSON", '["gov-primary"]')
    monkeypatch.setenv("FINALIZER_ARCHIVE_HOLE_WINDOW_SECONDS", "900")
    monkeypatch.setenv(
        "FINALIZER_ARCHIVE_NON_OWA_HOLE_WINDOW_SECONDS", "3600"
    )
    monkeypatch.setenv("FINALIZER_DELETE_LANDING_ENABLED", "true")
    monkeypatch.setenv(
        "FINALIZER_DELETE_SOURCE_ALLOWLIST_JSON",
        '["*", "immutable-source-key"]',
    )

    with pytest.raises(ValueError, match="wildcard.*only"):
        FinalizerConfig.from_env()


def test_cleanup_allowlist_rejects_empty_direct_values():
    with pytest.raises(ValueError, match="nonempty strings"):
        _active_config(
            delete_landing_enabled=True,
            delete_source_allowlist=("",),
        )
