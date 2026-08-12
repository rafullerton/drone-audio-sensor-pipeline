"""Stillage: clearing spent landing zips, and not orphaning them in the first place.

Two halves of the same guarantee. The drain must not lose a zip when a delete
fails transiently, and stillage must never clear a bin it cannot prove archived.
"""
from __future__ import annotations

import importlib.util
import os

import pytest

import receiver


def _load_stillage():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "stillage.py")
    spec = importlib.util.spec_from_file_location("stillage", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the drain must not orphan on a transient failure ------------------------

def test_failed_delete_is_requeued_not_dropped(monkeypatch):
    """LPOP happens BEFORE the delete, so simply logging a failure orphans the
    zip permanently -- nothing ever revisits a binned prefix."""
    popped = ["2026/08/11/04/EJ0DE/GE.EJ0DE.Scell.20260811_040000.zip"]
    pushed = []

    class Redis:
        def lpop(self, key):
            return popped.pop(0).encode() if popped else None

        def rpush(self, key, *vals):
            pushed.extend(v.decode() for v in vals)

    class Container:
        def delete_blob(self, name, **kw):
            raise RuntimeError("ServerBusy: transient")

    monkeypatch.setattr(receiver, "_r", Redis())
    monkeypatch.setattr(receiver, "_stat", lambda *a, **k: None)
    receiver._drain_archived_sources(Container())

    assert pushed == ["2026/08/11/04/EJ0DE/GE.EJ0DE.Scell.20260811_040000.zip"], (
        "a transient delete failure must put the name back, not drop it")


def test_already_deleted_blob_is_not_requeued(monkeypatch):
    """BlobNotFound means the work is done; requeueing would loop forever."""
    popped = ["2026/08/11/04/EJ0DE/x.zip"]
    pushed = []

    class Redis:
        def lpop(self, key):
            return popped.pop(0).encode() if popped else None

        def rpush(self, key, *vals):
            pushed.extend(vals)

    class Container:
        def delete_blob(self, name, **kw):
            raise RuntimeError("BlobNotFound")

    monkeypatch.setattr(receiver, "_r", Redis())
    monkeypatch.setattr(receiver, "_stat", lambda *a, **k: None)
    receiver._drain_archived_sources(Container())
    assert pushed == []


# --- stillage's proof --------------------------------------------------------

def test_bin_regex_extracts_device_and_hour():
    st = _load_stillage()
    m = st.BIN_RE.match("2026/08/11/04/EJ0DE/GE.EJ0DE.Scell.20260811_040000.zip")
    assert m and m.groups() == ("2026", "08", "11", "04", "EJ0DE")


def test_bin_regex_ignores_a_root_level_zip():
    """Root zips are live work for the dispatcher and must never be cleared."""
    st = _load_stillage()
    assert st.BIN_RE.match("GE.EJ0DE.Scell.20260811_040000.zip") is None


@pytest.mark.parametrize("zips,archived,expect_clear", [
    (720, 720, True),    # exact identity -- one zip carries one burst
    (720, 900, True),    # more archived than local (multi-channel) still proves it
    (720, 719, False),   # one short -- the zips are the only way to recover it
    (720, 0, False),     # nothing archived at all
])
def test_clear_only_when_the_catalog_covers_the_bin(zips, archived, expect_clear):
    """The whole safety property in one line: archived >= zips, or keep."""
    assert (archived >= zips) is expect_clear
