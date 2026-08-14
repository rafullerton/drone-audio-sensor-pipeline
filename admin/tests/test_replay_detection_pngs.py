"""Replay keeps the spectrograms GANON draws, instead of deleting them.

The local_white engine (Navi) renders a PNG beside every summary JSON it writes —
unconditionally, no config flag. Those land in the run's `--out` dir, which
`_run` removes in its `finally`, so they were being produced and thrown away on
every single job.

Retention is bounded and dies with the job: a busy hour fires a lot of
detections, each PNG is ~1 MB at 150 dpi, and the runner already prunes to the
most recent 25 jobs.
"""

import os
import pathlib

from admin.replay import MAX_IMAGES, PNG_BASE, Job, ReplayRunner, _drop_images, _keep_images


def _job(jid="testjob1"):
    return Job(id=jid, device="DEV-1", start_utc="2026-08-13T02:00:00Z", hours=1.0,
               backend="navi")


def _out(tmp_path, pngs, others=("decisions.jsonl", "run.log")):
    d = tmp_path / "out"
    d.mkdir(parents=True)
    for n in pngs:
        (d / n).write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(64))
    for n in others:
        (d / n).write_text("x")
    return str(d)


def test_pngs_survive_the_temp_dir_being_deleted(tmp_path):
    """The whole bug: they were written into a directory that is removed moments
    later."""
    job = _job()
    out = _out(tmp_path, ["EJ0B8_LOCAL_LEVEL_0_1-20260813T020102123_GANON_UAS.png"])
    try:
        _keep_images(job, out)
        assert job.images == ["EJ0B8_LOCAL_LEVEL_0_1-20260813T020102123_GANON_UAS.png"]
        assert os.path.isfile(os.path.join(PNG_BASE, job.id, job.images[0]))
    finally:
        _drop_images(job.id)


def test_only_pngs_are_kept(tmp_path):
    job = _job("testjob2")
    out = _out(tmp_path, ["a.png"])
    try:
        _keep_images(job, out)
        assert job.images == ["a.png"]
        assert sorted(os.listdir(os.path.join(PNG_BASE, job.id))) == ["a.png"]
    finally:
        _drop_images(job.id)


def test_a_run_with_no_detections_keeps_nothing(tmp_path):
    job = _job("testjob3")
    _keep_images(job, _out(tmp_path, []))
    assert job.images == [] and job.images_dropped == 0


def test_the_cap_is_enforced_and_reported(tmp_path):
    """Silently truncating would read as 'that is all there was'."""
    job = _job("testjob4")
    out = _out(tmp_path, [f"det{i:03d}.png" for i in range(MAX_IMAGES + 7)])
    try:
        _keep_images(job, out)
        assert len(job.images) == MAX_IMAGES
        assert job.images_dropped == 7
    finally:
        _drop_images(job.id)


def test_a_missing_out_dir_does_not_raise(tmp_path):
    job = _job("testjob5")
    _keep_images(job, str(tmp_path / "nope"))
    assert job.images == []


# --- serving them safely -------------------------------------------------------

def _runner():
    cfg = type("C", (), {"replay_enabled": True, "replay_pkg_root": "/pkg",
                         "replay_navi_pkg_root": "", "replay_max_concurrent": 2})()
    return ReplayRunner(cfg)


def test_a_name_the_job_never_produced_is_refused(tmp_path):
    """The list of files the job recorded is the allowlist — the URL is not
    trusted, which is what stops a traversal or a guessed path."""
    r = _runner()
    job = _job("testjob6")
    out = _out(tmp_path, ["real.png"])
    try:
        _keep_images(job, out)
        r._jobs[job.id] = job
        assert r.image_path(job.id, "real.png") is not None
        for bad in ("../../etc/passwd", "other.png", "", "..%2Fx.png"):
            assert r.image_path(job.id, bad) is None, bad
    finally:
        _drop_images(job.id)


def test_an_unknown_job_serves_nothing():
    assert _runner().image_path("nosuchjob", "a.png") is None


def test_pruning_a_job_deletes_its_images(tmp_path):
    """25-job cap already exists; without this the PNGs outlive every job and the
    temp dir grows forever."""
    r = _runner()
    keep = []
    try:
        for i in range(27):
            j = Job(id=f"prune{i:02d}", device="D", start_utc="x", hours=1.0,
                    backend="navi", started_ms=1000 + i)
            _keep_images(j, _out(tmp_path / f"o{i}", ["a.png"]))
            r._jobs[j.id] = j
            keep.append(j.id)
        r._prune()
        assert len(r._jobs) == 25
        gone = [k for k in keep if k not in r._jobs]
        for k in gone:
            assert not os.path.isdir(os.path.join(PNG_BASE, k)), k
    finally:
        for k in keep:
            _drop_images(k)


# --- the page shows them -------------------------------------------------------

TEMPLATE = (pathlib.Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "replay.html")


def test_thumbnails_render_small_and_open_large():
    html = TEMPLATE.read_text()
    assert "rp-shots" in html and "job.images" in html
    assert "/replay/png/" in html
    assert 'id="rp-lb"' in html, "lightbox for the enlarged view"
    assert "zoom-in" in html and "zoom-out" in html
    assert "loading=\"lazy\"" in html, "a run can produce dozens"


def test_a_truncated_gallery_says_so():
    assert "images_dropped" in TEMPLATE.read_text()
