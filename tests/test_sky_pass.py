"""The sky-first capped pass in solver.solve, with solve-field stubbed out.

The capped pass used to search the brightest 50 sources wherever they
were. With a lit tree in frame those are leaves. Now the sources are
extracted once per job, and each tier searches the brightest 50 on sky,
then the brightest 50 anywhere, then (budget allowing) everything. The
real-solve side is in test_solve_integration.py."""

import json
import os

import numpy as np
import pytest
from astropy.io import fits

from app import solver
from tests import synth

W, H = 1600, 1200
CLUTTER = [(0, 0, 520, H), (520, 900, W, H)]


def write_axy(out_dir, rows, width=W, height=H, name="sources.axy"):
    """A source list shaped like the one solve-field --just-augment writes."""
    rows = np.asarray(rows, dtype=np.float32)
    cols = [fits.Column(name=c, format="E", array=rows[:, i])
            for i, c in enumerate(("X", "Y", "FLUX", "BACKGROUND"))]
    primary = fits.PrimaryHDU()
    primary.header["IMAGEW"] = width
    primary.header["IMAGEH"] = height
    fits.HDUList([primary, fits.BinTableHDU.from_columns(cols)]).writeto(
        os.path.join(out_dir, name), overwrite=True)


def read_xy(path):
    with fits.open(path) as hdul:
        return [(float(r["X"]), float(r["Y"])) for r in hdul[1].data]


class Runner:
    """Stands in for solve-field. Extraction writes `rows` as the source
    list; a solve succeeds when its input file is named in `solves`."""

    def __init__(self, out_dir, rows=None, solves=()):
        self.out_dir, self.rows, self.solves = out_dir, rows, solves
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        rc = 1
        if "--just-augment" in cmd:
            if self.rows is not None:
                write_axy(self.out_dir, self.rows)
                rc = 0
        elif os.path.basename(cmd[-1]) in self.solves:
            open(os.path.join(self.out_dir, "solve.wcs"), "w").close()
            rc = 0

        class Proc:
            pass
        proc = Proc()
        proc.returncode = rc
        proc.stdout = proc.stderr = ""
        return proc

    @property
    def solves_run(self):
        return [c for c in self.calls if "--just-augment" not in c]


def flag(cmd, name):
    return cmd[cmd.index(name) + 1] if name in cmd else None


@pytest.fixture()
def trees(tmp_path):
    """A photo with trees on the left and bottom, and a source list in
    which the leaves outrank the stars, as solve-field ranks them."""
    path = tmp_path / "trees.jpg"
    rng = np.random.default_rng(3)
    stars = [(float(x), float(y)) for x, y in
             zip(rng.uniform(640, W - 40, 60), rng.uniform(40, 780, 60))]
    synth.render_points(str(path), stars, width=W, height=H, clutter=CLUTTER)
    leaves = [(float(x), float(y)) for x, y in
              zip(rng.uniform(10, 500, 80), rng.uniform(10, H - 10, 80))]
    rows = [(x, y, 250.0 - i, 90.0) for i, (x, y) in enumerate(leaves)] + \
           [(x, y, 120.0 - i, 10.0) for i, (x, y) in enumerate(stars)]
    out = tmp_path / "job"
    out.mkdir()
    return str(path), str(out), rows, stars, leaves


def test_sky_list_drops_the_leaves_and_keeps_solve_fields_order(trees, monkeypatch):
    image, out, rows, stars, leaves = trees
    monkeypatch.setattr(solver.subprocess, "run", Runner(out, rows))
    lists, seconds = solver._source_lists(image, out)

    assert [name for name, _ in lists["passes"]] == ["sky", "capped"]
    assert (lists["width"], lists["height"]) == (W, H)
    sky = read_xy(dict(lists["passes"])["sky"])
    # (The lists are float32, like solve-field's own.)
    assert np.allclose(sky, stars, atol=1e-2), \
        "the stars, in the order they came"
    everything = read_xy(dict(lists["passes"])["capped"])
    assert np.allclose(everything, leaves + stars, atol=1e-2), \
        "the plain list is solve-field's own, untouched"
    assert lists["sources"] == 140 and lists["sky_sources"] == 60


def test_extraction_happens_once_per_job(trees, monkeypatch):
    image, out, rows, *_ = trees
    run = Runner(out, rows)
    monkeypatch.setattr(solver.subprocess, "run", run)
    first, _ = solver._source_lists(image, out)
    again, seconds = solver._source_lists(image, out)
    assert len(run.calls) == 1, "every tier, and deep after quick, reuses it"
    assert seconds == 0.0
    assert [tuple(p) for p in again["passes"]] == [tuple(p) for p in first["passes"]]


def test_a_failed_extraction_is_remembered_not_retried(tmp_path, monkeypatch):
    run = Runner(str(tmp_path), rows=None)
    monkeypatch.setattr(solver.subprocess, "run", run)
    assert solver._source_lists("x.jpg", str(tmp_path))[0] is None
    assert solver._source_lists("x.jpg", str(tmp_path))[0] is None
    assert len(run.calls) == 1, "three tiers must not pay for three failures"


def test_lists_from_another_image_are_not_reused(trees, tmp_path, monkeypatch):
    image, out, rows, *_ = trees
    run = Runner(out, rows)
    monkeypatch.setattr(solver.subprocess, "run", run)
    solver._source_lists(image, out)
    other = tmp_path / "other.jpg"
    synth.render_points(str(other), [(800.0, 600.0)], width=W, height=H)
    solver._source_lists(str(other), out)
    assert len(run.calls) == 2


def test_an_all_sky_frame_gets_no_sky_pass(tmp_path, monkeypatch):
    """Nothing masked: the sky list would be the plain list, and searching
    it twice is fifteen seconds of CPU for nothing on every failing tier."""
    path = tmp_path / "sky.jpg"
    rng = np.random.default_rng(3)
    stars = [(float(x), float(y)) for x, y in
             zip(rng.uniform(40, W - 40, 80), rng.uniform(40, H - 40, 80))]
    synth.render_points(str(path), stars, width=W, height=H)
    rows = [(x, y, 200.0 - i, 10.0) for i, (x, y) in enumerate(stars)]
    monkeypatch.setattr(solver.subprocess, "run", Runner(str(tmp_path), rows))
    lists, _ = solver._source_lists(str(path), str(tmp_path))
    assert [name for name, _ in lists["passes"]] == ["capped"]


def test_too_little_sky_gets_no_sky_pass(trees, monkeypatch):
    image, out, rows, stars, leaves = trees
    monkeypatch.setattr(solver, "SKY_MIN_SOURCES", len(stars) + 1)
    monkeypatch.setattr(solver.subprocess, "run", Runner(out, rows))
    lists, _ = solver._source_lists(image, out)
    assert [name for name, _ in lists["passes"]] == ["capped"]


def test_an_unreadable_image_still_gets_the_plain_list(tmp_path, monkeypatch):
    # solve-field reads formats Pillow does not. No mask is not no solve.
    path = tmp_path / "odd.jpg"
    path.write_text("not something Pillow opens")
    rows = [(10.0 * i, 10.0 * i, 200.0 - i, 10.0) for i in range(1, 40)]
    monkeypatch.setattr(solver.subprocess, "run", Runner(str(tmp_path), rows))
    lists, _ = solver._source_lists(str(path), str(tmp_path))
    assert [name for name, _ in lists["passes"]] == ["capped"]


def test_sky_pass_runs_first_and_ends_the_tier_when_it_solves(trees, monkeypatch):
    image, out, rows, *_ = trees
    run = Runner(out, rows, solves={"sources-sky.xyls"})
    monkeypatch.setattr(solver.subprocess, "run", run)
    result = solver.solve(image, out, (30.0, 90.0))

    assert result["success"] is True
    assert result["pass"] == "sky"
    assert len(run.solves_run) == 1
    cmd = run.solves_run[0]
    assert cmd[-1].endswith("sources-sky.xyls")
    # A source list carries no image for solve-field to measure or shrink.
    assert (flag(cmd, "--width"), flag(cmd, "--height")) == (str(W), str(H))
    assert "--downsample" not in cmd
    assert flag(cmd, "--cpulimit") == str(solver.CAPPED_PASS_CPULIMIT)


@pytest.mark.parametrize("depth,objs", [(100, "100"), (0, None)],
                         ids=["deeper", "whole-list"])
def test_a_missed_sky_pass_is_followed_by_a_deeper_one(trees, monkeypatch, depth, objs):
    """The cap of 50 keeps junk out of the search, and the mask has
    already taken the junk out of the sky list. A wide field between trees
    (2026-12-31) had 50 real stars at the top of its sky list and did not
    solve from them; the same list solved in two seconds at 100. The
    plain list keeps its cap: nothing has cleaned that one."""
    image, out, rows, *_ = trees
    monkeypatch.setattr(solver, "SKY_SOURCE_DEPTH", depth)
    run = Runner(out, rows)
    monkeypatch.setattr(solver.subprocess, "run", run)
    result = solver.solve(image, out, (30.0, 90.0))

    sky, deep, plain, unbounded = run.solves_run
    assert sky[-1].endswith("sources-sky.xyls")
    assert flag(sky, "--objs") == str(solver.SOURCE_DEPTH)
    assert deep[-1].endswith("sources-sky.xyls")
    assert flag(deep, "--objs") == objs
    assert flag(deep, "--cpulimit") == str(solver.CAPPED_PASS_CPULIMIT)
    assert plain[-1].endswith("sources-all.xyls")
    assert flag(plain, "--objs") == str(solver.SOURCE_DEPTH)
    assert unbounded[-1] == image
    assert result["pass"] == "unbounded"


def test_a_sky_pass_that_solves_is_never_followed_by_the_deeper_one(trees, monkeypatch):
    """On a frame with few stars the deep end of the list is noise, and a
    solve from it can be accepted with a fit tens of pixels out. So a
    frame that solves at the cap keeps exactly the solution it had."""
    image, out, rows, *_ = trees
    run = Runner(out, rows, solves={"sources-sky.xyls"})
    monkeypatch.setattr(solver.subprocess, "run", run)
    result = solver.solve(image, out, (30.0, 90.0))
    assert result["pass"] == "sky"
    assert len(run.solves_run) == 1
    assert flag(run.solves_run[0], "--objs") == str(solver.SOURCE_DEPTH)


def test_the_deeper_sky_pass_is_named_when_it_wins(trees, monkeypatch):
    image, out, rows, *_ = trees

    class DeepOnly(Runner):
        def __call__(self, cmd, **kwargs):
            deep = flag(cmd, "--objs") == str(solver.SKY_SOURCE_DEPTH)
            self.solves = {"sources-sky.xyls"} if deep else set()
            return super().__call__(cmd, **kwargs)

    run = DeepOnly(out, rows)
    monkeypatch.setattr(solver.subprocess, "run", run)
    result = solver.solve_tiered(image, out, {"focal_35mm": None})
    assert result["success"] is True
    assert result["attempts"][0]["pass"] == "sky-deep"
    assert len(run.solves_run) == 2


def test_a_tier_without_the_budget_gets_no_deeper_sky_pass(trees, monkeypatch):
    """A deeper list does not exhaust, it runs to the limit. The quick
    pass spends that only where it spends its unbounded pass: the first
    tier."""
    image, out, rows, *_ = trees
    run = Runner(out, rows)
    monkeypatch.setattr(solver.subprocess, "run", run)
    solver.solve_tiered(image, out, {"focal_35mm": None},
                        tiers=[(30.0, 90.0), (8.0, 35.0)], quick=True)
    inputs = [(os.path.basename(c[-1]), flag(c, "--objs")) for c in run.solves_run]
    cap, deep = str(solver.SOURCE_DEPTH), str(solver.SKY_SOURCE_DEPTH)
    assert inputs == [
        ("sources-sky.xyls", cap), ("sources-sky.xyls", deep),
        ("sources-all.xyls", cap), ("trees.jpg", None),
        ("sources-sky.xyls", cap), ("sources-all.xyls", cap),
    ]


def test_a_sky_list_no_longer_than_the_cap_gets_no_deeper_pass(trees, monkeypatch):
    # Reading 100 deep into a list of 40 is the same search again.
    image, out, rows, stars, leaves = trees
    rows = rows[:80] + rows[80:120]  # all the leaves, 40 of the stars
    monkeypatch.setattr(solver.subprocess, "run", Runner(out, rows))
    lists, _ = solver._source_lists(image, out)
    assert lists["sky_sources"] == 40
    assert [p[0] for p in solver._capped_plan(lists, True)] == ["sky", "capped"]


def test_a_mask_that_changes_nothing_the_sky_pass_reads_is_no_sky_pass(trees, monkeypatch):
    """Here the stars outrank the leaves, so the first 60 sources are the
    same with or without the mask. A sky pass that reads 50 would repeat
    the plain one; one that reads the whole list would not."""
    image, out, rows, stars, leaves = trees
    rows = [(x, y, 250.0 - i, 10.0) for i, (x, y) in enumerate(stars)] + \
           [(x, y, 120.0 - i, 90.0) for i, (x, y) in enumerate(leaves)]
    monkeypatch.setattr(solver.subprocess, "run", Runner(out, rows))

    monkeypatch.setattr(solver, "SKY_SOURCE_DEPTH", 50)
    lists = solver._extract_sources(image, out)
    assert [name for name, _ in lists["passes"]] == ["capped"]

    monkeypatch.setattr(solver, "SKY_SOURCE_DEPTH", 0)
    lists = solver._extract_sources(image, out)
    assert [name for name, _ in lists["passes"]] == ["sky", "capped"]


def test_plain_list_and_unbounded_pass_still_run_behind_the_sky_pass(trees, monkeypatch):
    """The mask only reorders the search. A frame the sky list misses gets
    the plain capped pass, then the unbounded pass from the image itself,
    exactly as before there was a mask."""
    image, out, rows, *_ = trees
    run = Runner(out, rows)
    monkeypatch.setattr(solver.subprocess, "run", run)
    result = solver.solve(image, out, (30.0, 90.0))

    assert result["success"] is False
    assert result["pass"] == "unbounded"
    inputs = [os.path.basename(c[-1]) for c in run.solves_run]
    assert inputs == ["sources-sky.xyls", "sources-sky.xyls",
                      "sources-all.xyls", "trees.jpg"]
    unbounded = run.solves_run[-1]
    assert flag(unbounded, "--objs") is None
    assert flag(unbounded, "--downsample") == "2"
    assert flag(unbounded, "--cpulimit") == str(solver.CPU_LIMIT)


def test_plain_capped_pass_can_win_when_the_sky_list_misses(trees, monkeypatch):
    image, out, rows, *_ = trees
    run = Runner(out, rows, solves={"sources-all.xyls"})
    monkeypatch.setattr(solver.subprocess, "run", run)
    result = solver.solve(image, out, (30.0, 90.0), unbounded_cpulimit=0)
    assert result["success"] is True
    assert result["pass"] == "capped"
    assert len(run.solves_run) == 2


def test_quick_ceiling_still_skips_the_unbounded_pass(trees, monkeypatch):
    image, out, rows, *_ = trees
    run = Runner(out, rows)
    monkeypatch.setattr(solver.subprocess, "run", run)
    result = solver.solve(image, out, (8.0, 35.0), unbounded_cpulimit=0)
    assert result["success"] is False
    assert result["pass"] == "capped"
    assert [os.path.basename(c[-1]) for c in run.solves_run] == \
        ["sources-sky.xyls", "sources-all.xyls"]


def test_no_source_list_falls_back_to_the_image(tmp_path, monkeypatch):
    run = Runner(str(tmp_path), rows=None)
    monkeypatch.setattr(solver.subprocess, "run", run)
    result = solver.solve("x.jpg", str(tmp_path), (30.0, 90.0))
    assert result["pass"] == "unbounded"
    assert [c[-1] for c in run.solves_run] == ["x.jpg", "x.jpg"]
    assert flag(run.solves_run[0], "--objs") == str(solver.SOURCE_DEPTH)
    assert flag(run.solves_run[0], "--downsample") == "2"


def test_the_tier_s_seconds_include_the_extraction_once(tmp_path, monkeypatch):
    """Extraction used to hide inside every solve-field run. Now that it is
    a step of its own, the tier that pays for it has to say so, or the
    seconds a bench run reports would quietly shrink."""
    lists = {"width": W, "height": H,
             "passes": [("sky", "a.xyls"), ("capped", "b.xyls")]}
    costs = iter([7.0, 0.0])
    monkeypatch.setattr(solver, "_source_lists",
                        lambda *a: (lists, next(costs)))
    monkeypatch.setattr(solver, "_solve_once",
                        lambda *a, **k: {"success": False, "seconds": 10.0})
    first = solver.solve("x.jpg", str(tmp_path), (30.0, 90.0))
    second = solver.solve("x.jpg", str(tmp_path), (8.0, 35.0),
                          unbounded_cpulimit=0)
    assert first["seconds"] == 37.0   # extraction, sky, capped, unbounded
    assert second["seconds"] == 20.0  # sky, capped


def test_winning_pass_is_recorded_on_the_attempt(trees, monkeypatch):
    image, out, rows, *_ = trees
    monkeypatch.setattr(solver.subprocess, "run",
                        Runner(out, rows, solves={"sources-sky.xyls"}))
    result = solver.solve_tiered(image, out, {"focal_35mm": None})
    assert result["attempts"][0]["pass"] == "sky"
    json.dumps(result["attempts"])  # it is stored in result_json
