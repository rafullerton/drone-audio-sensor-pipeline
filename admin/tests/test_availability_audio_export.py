"""Selecting hours on the Availability grid and downloading them as audio.

Two things make this more than a file fetch. An hour of 16 kHz mono is ~115 MB of
WAV and a day is ~2.7 GB, so the size has to be known BEFORE the click and the
response has to stream rather than buffer. And Archive-tier blobs cannot be read
at all — an export that silently omitted them would look like missing audio.
"""

import asyncio
import datetime
import io
import zipfile

from admin.repos.catalog import CatalogRepo

UTC = datetime.timezone.utc


class _FakeContainer:
    def __init__(self, docs):
        self.docs, self.params = docs, None

    def query_items(self, *, query, parameters=None, partition_key=None):
        self.params = {p["name"]: p["value"] for p in (parameters or [])}

        async def gen():
            for d in self.docs:
                yield d
        return gen()


def _repo(docs):
    r = CatalogRepo.__new__(CatalogRepo)
    r._cfg, r._container = None, _FakeContainer(docs)
    return r


def _doc(hour, *, dur=900, sr=16000, size=1_000_000, tier="Hot", dev="DEV-1"):
    return {"hour": hour, "blob_path": f"audio/prod/{dev}/{hour}.revisions/abc.flac",
            "size_bytes": size, "duration_s": dur, "tier": tier, "sample_rate": sr,
            "first_captured_ms": 1, "last_captured_ms": 2, "site": "Patrick"}


def _win(docs, hours):
    return asyncio.run(_repo(docs).windows_for_hours("DEV-1", hours))


# --- resolving a selection to files -------------------------------------------

def test_only_the_selected_hours_come_back():
    """The query is ONE range over min..max, so unselected hours inside a scattered
    selection are read and must then be filtered out."""
    docs = [_doc("2026/08/12/01-0000"), _doc("2026/08/12/02-0000"),
            _doc("2026/08/12/03-0000")]
    got = _win(docs, ["2026-08-12T01", "2026-08-12T03"])
    assert [w["cell"] for w in got] == ["2026-08-12T01", "2026-08-12T03"]


def test_one_hour_can_yield_several_files():
    """15-minute devices store four windows an hour. Each is its own file — the
    archive's boundaries are the honest unit, and stitching across them would
    invent continuity over what may be a real outage."""
    docs = [_doc(f"2026/08/12/05-{mm:02d}00") for mm in (0, 15, 30, 45)]
    got = _win(docs, ["2026-08-12T05"])
    assert len(got) == 4
    assert [w["mm"] for w in got] == [0, 15, 30, 45], "ordered within the hour"


def test_legacy_hourly_windows_still_resolve():
    assert len(_win([_doc("2026/07/17/08", dur=3600)], ["2026-07-17T08"])) == 1


def test_the_range_covers_the_whole_last_hour():
    """`last_captured_ms` is a burst START on 15-min windows, so bounding at the
    top of the last selected hour would clip its final window."""
    r = _repo([])
    asyncio.run(r.windows_for_hours("DEV-1", ["2026-08-12T05"]))
    lo, hi = r._container.params["@lo"], r._container.params["@hi"]
    assert hi - lo == 3_600_000, "one full hour of span for a one-hour selection"
    assert datetime.datetime.fromtimestamp(lo / 1000, UTC).hour == 5


def test_rows_without_a_blob_are_skipped():
    """A catalog row with no blob_path cannot be downloaded; offering it would
    produce an entry that 404s mid-stream."""
    bad = {**_doc("2026/08/12/01-0000"), "blob_path": None}
    assert _win([bad], ["2026-08-12T01"]) == []


def test_nothing_selected_is_not_a_query():
    r = _repo([_doc("2026/08/12/01-0000")])
    assert asyncio.run(r.windows_for_hours("DEV-1", [])) == []
    assert r._container.params is None, "must not hit Cosmos for an empty selection"


def test_garbage_hours_do_not_reach_cosmos():
    r = _repo([])
    assert asyncio.run(r.windows_for_hours("DEV-1", ["not-a-date", "xTy"])) == []
    assert r._container.params is None


# --- the size estimate, which is what stops a 2.7 GB accident -----------------

def test_wav_size_is_computed_from_duration_and_rate():
    """Verified against production: a 400 s 16 kHz window decoded to exactly
    12,800,044 bytes, which is what this predicts."""
    w = _win([_doc("2026/08/12/01-3000", dur=400, sr=16000)], ["2026-08-12T01"])[0]
    assert w["wav_bytes"] == 400 * 16000 * 2 + 44 == 12_800_044


def test_a_low_rate_station_is_costed_at_its_own_rate():
    """Gov stations run well below 16 kHz (EP0E6 records at 2 kHz), so a flat
    per-hour estimate would overstate them by 8x."""
    w = _win([_doc("2026/08/12/01-0000", dur=3600, sr=2000)], ["2026-08-12T01"])[0]
    assert w["wav_bytes"] == 3600 * 2000 * 2 + 44


def test_a_window_missing_metadata_costs_zero_rather_than_guessing():
    w = _win([_doc("2026/08/12/01-0000", dur=0, sr=0)], ["2026-08-12T01"])[0]
    assert w["wav_bytes"] == 0


def test_tier_is_carried_through_so_archive_can_be_refused():
    w = _win([_doc("2026/08/12/01-0000", tier="Archive")], ["2026-08-12T01"])[0]
    assert w["tier"] == "Archive"


# --- streaming the ZIP --------------------------------------------------------

class _Sink:
    """Mirrors the export route's sink: no tell()/seek(), which is what makes
    ZipFile emit data descriptors instead of seeking back to patch headers."""

    def __init__(self):
        self.parts = []

    def write(self, b):
        self.parts.append(bytes(b))
        return len(b)

    def flush(self):
        return None

    def drain(self):
        out = b"".join(self.parts)
        self.parts.clear()
        return out


def test_an_unseekable_sink_still_produces_a_valid_zip():
    """The whole point of streaming: bytes leave for the client as each window is
    read, so peak memory is one window however many were selected."""
    sink, chunks = _Sink(), []
    zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
    for i in range(3):
        zf.writestr(f"DEV-1_2026-08-12-0{i}-0000.wav", b"RIFF" + bytes(4096))
        chunks.append(sink.drain())          # flushed mid-stream, not at the end
    zf.close()
    chunks.append(sink.drain())
    assert all(chunks[:3]), "each entry must emit bytes before the next is read"

    z = zipfile.ZipFile(io.BytesIO(b"".join(chunks)))
    assert z.testzip() is None
    assert z.namelist() == [f"DEV-1_2026-08-12-0{i}-0000.wav" for i in range(3)]
    assert len(z.read(z.namelist()[0])) == 4100


def test_the_sink_cannot_be_seekable():
    """If the sink ever grows tell(), ZipFile switches to seeking mode and the
    streamed output becomes a corrupt archive."""
    s = _Sink()
    assert not hasattr(s, "tell") and not hasattr(s, "seek")
