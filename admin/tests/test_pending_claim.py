"""Unit test for the never-reuse device-id scan-forward (PendingRepo).

No Cosmos/Redis needed: we stub `_device_id_ever_used` to model a history of
used names and assert the counter skips them. Run: PYTHONPATH=src pytest tests/
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from admin.repos.pending import PendingRepo  # noqa: E402


def _repo(used):
    repo = PendingRepo(cfg=object())
    async def ever_used(device_id):  # noqa: ANN001
        return device_id in used
    repo._device_id_ever_used = ever_used  # type: ignore[assignment]
    return repo


def test_skips_used_names():
    # -001 and -002 were used (e.g. retired phones still in the archive)
    repo = _repo({"MESO-001", "MESO-002"})
    seq = asyncio.run(repo._next_free_seq("MESO", after=0))
    assert seq == 3  # scanned past the two retired ids


def test_no_history_starts_at_one():
    repo = _repo(set())
    assert asyncio.run(repo._next_free_seq("MESO", after=0)) == 1


def test_counter_reset_still_skips_history():
    # counter wiped back to 0, but -001..-004 exist durably -> must land on 005
    repo = _repo({f"MESO-{n:03d}" for n in (1, 2, 3, 4)})
    assert asyncio.run(repo._next_free_seq("MESO", after=0)) == 5


def test_advances_from_existing_counter():
    repo = _repo(set())
    assert asyncio.run(repo._next_free_seq("MESO", after=7)) == 8
