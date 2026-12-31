"""Wrapper around solve-field: build scale hints from EXIF, run the solve,
project the bright-star catalog through the resulting WCS."""

import csv
import json
import math
import os
import re
import subprocess
import time

import numpy as np

from . import skymask

INDEX_DIR = os.environ.get("ASTROMETRY_INDEX_DIR", "./indexes")
CATALOG_DIR = os.environ.get("CATALOG_DIR", "./catalogs")
CPU_LIMIT = int(os.environ.get("SOLVE_CPULIMIT", "60"))

# Each tier solves in two passes: first with the source list capped to the
# brightest SOURCE_DEPTH detections under a short CPU limit, then the
# original unbounded search with the full budget. Neither alone survives
# contact with real uploads (measured 2026-08-19):
#
#   - A short handheld exposure (0.3s, no night mode) yielded 1166 extracted
#     sources of which ~34 were real stars. Unbounded, solve-field drowned in
#     noise quads and failed every tier — 500+s across quick and deep passes,
#     and still unsolved at a 600s CPU limit. Capped to the brightest 50 it
#     solved in 2.4s: real stars outrank sensor noise.
#   - Two corpus night-mode frames that solve unbounded in 4.5s/12.3s FAIL
#     with the 50 cap (and solve again at 200) — in star-rich fields the
#     brightest 50 sources alone don't form the quads the index needs.
#
# No single depth serves both, so the capped pass runs as a cheap prefix:
# noisy frames solve there in seconds, and everything else falls through to
# exactly the search that shipped before, with its full CPU_LIMIT intact.
# The capped pass is itself two searches since 2026-12-31, sky first: see
# SKY_MIN_SOURCES below.
SOURCE_DEPTH = int(os.environ.get("SOLVE_SOURCE_DEPTH", "50"))
CAPPED_PASS_CPULIMIT = int(os.environ.get("SOLVE_CAPPED_CPULIMIT", "15"))

# The quick pass answers "will this solve?" while an uploader watches a
# ticker, so it gets a hard ceiling instead of thoroughness: the full
# unbounded budget only on the most likely tier, and the capped pass alone
# on the rest — worst case ~60s of CPU to a verdict on the two EXIF tiers,
# and ~105-145s of wall clock on the three fallbacks a photo without EXIF
# gets (#160, measured): source extraction runs per attempt, outside the
# cpulimit, so three tiers cost more than three cpulimits. Set against
# 2026-08-19's unthrottled two-pass quick pass, which held one upload for
# six minutes with two more people queued behind it. Deep mode re-runs every
# tier with the full budget, so nothing is lost, only deferred behind an
# explicit click.
QUICK_UNBOUNDED_CPULIMIT = int(os.environ.get("SOLVE_QUICK_CPULIMIT", "30"))

# The capped pass looks at the sky first (see skymask). "The brightest 50
# sources" is a list of stars only when the frame is all sky; with a lit
# tree in it the list is leaves, and the unbounded pass behind it then
# drowns in the same leaves. Measured 2026-12-31:
#
#   - The six production failures of the preceding five days, re-run from
#     their stored files through the quick pass with the EXIF their rows
#     recorded: three solve in the sky pass, in 7-11s of wall clock
#     including the extraction, after 50-480s of timeouts each in
#     production. A fourth solves in the sky pass in 0.9s once deep mode
#     reaches the 30-90 tier; its EXIF scale is wrong (a resized file), so
#     the quick pass never looks there.
#   - The capped pass alone over 34 photos (those six and 28 corpus frames,
#     EXIF ignored): the plain list solves 16, the sky list 23, and every
#     frame the plain list solves the sky list solves too. Where both
#     solve, the pointings agree to 0.7 degrees.
#   - `bench --quick` on 40 corpus photos, ten from each high-res
#     directory: 22 solved before, 24 after, none lost; 1334s before, 1298s
#     after. The 22 that solve either way cost the same (325s, 328s). The
#     16 that fail either way cost 2% more (904s, 922s): a second capped
#     search on each tier, less the extractions no longer repeated.
#
# It runs in front of the plain capped pass, not instead of it. An earlier
# form of the mask lost two frames the plain list solves in under a second,
# and outside the first tier the quick pass has no unbounded search to
# catch a miss; the plain pass is what makes a wrong mask cost seconds
# and not a solve. A sky list with fewer sources than SKY_MIN_SOURCES is
# not searched at all: too little sky survived to form quads from. That
# number is a judgement, not a measurement; no photo in either sample
# landed near it (the sparsest sky list that solved had 71 sources).
SKY_MIN_SOURCES = int(os.environ.get("SOLVE_SKY_MIN_SOURCES", "20"))

# How far down the sky list a second sky pass reads when the first, at
# SOURCE_DEPTH, misses; 0 means all of it. The cap of 50 keeps junk out
# of the search, and the mask has already taken most of the junk out of
# this list. The first day of the sky pass (2026-12-31) produced the case:
# a wide field between trees whose sky list led with 50 real stars,
# sixteen of them in the Pleiades and the Hyades, and did not solve from
# them. It solved in two seconds at 100. Star-rich fields missing at 50 is
# the second measurement at the top of this file; the unbounded pass used
# to cover for it, but that one reads the unmasked image and drowns in the
# trees.
#
# Measured that day on a sky pass alone, under its 15s limit, over the 32
# photos of 35 that get one (the 34 of the note above and the new one):
#
#     depth 50     21 solved     259s
#     depth 100    24 solved     324s    none of the 21 lost
#     depth 200    23 solved     346s    none of the 21 lost
#     whole list   21 solved     414s    one of the 21 lost
#
# Past 100 the limit runs out before the search does, which is how 200
# loses a photo that 100 solves.
#
# It is a second pass and not a deeper first one because of what a deep
# list does to a frame with few stars in it. On the satellite-streak
# fixture, whose sky has nothing fainter than magnitude 5.5, places 51 to
# 100 of the sky list are noise peaks; the depth-100 solve is accepted
# (log-odds 177) with a fit that is 12px out at the median and 92px at
# worst, where depth 50 is within 2px. Render that frame to magnitude 6.5
# and depth 100 is within 1.3px. A short handheld exposure is the
# star-poor case, and it is most of what gets uploaded. So anything that
# solves at 50 keeps the solution it had.
#
# The cost is on failures: a deeper list does not exhaust, it runs to the
# limit, about 16s a tier. Hence the rationing in `_capped_plan`: only on
# tiers that also get an unbounded pass, which in the quick pass is the
# first. All three photos the deeper pass gained were on their first tier.
#
# `bench --quick` on the 40 corpus photos of the note above, which have
# their EXIF: 24 solved before and after, no photo changed verdict; 1298s
# before, 1328s after. The 24 that solve cost less (376s, 286s): seven of
# them now land in the deeper sky pass where they used to wait for the
# unbounded one. The 16 that fail cost 13% more (922s, 1042s).
SKY_SOURCE_DEPTH = int(os.environ.get("SOLVE_SKY_SOURCE_DEPTH", "100"))

# Confidence floor for accepting a solve (#71). solve-field's exit code is not
# enough: when the CPU limit cuts a search short it can still write out the best
# hypothesis it had, and "best" can be a three-star triangle with two matching
# stars. That WCS points somewhere confidently wrong.
#
# Both numbers come from solve.match. LOGODDS is astrometry's natural-log odds
# that the match is real; astrometry's own --odds-to-solve default of 1e9 is
# log-odds 20.7, so 25 keeps our floor just above the library's while staying
# far below anything real.
#
# Measured 2026-08-15 on six featured production solves, the two synthetic
# fixtures, and two handheld Night Sight frames solved the same evening:
#
#     genuine solves    log-odds 43 - 825    12 - 192 matched stars
#     the #71 false WCS log-odds 9.5         2 matched stars
#
# The first calibration used only the featured solves and put the genuine
# range at 93-825 with 17-192 matches. Two ordinary phone shots taken hours
# later came in at 70.6/19 and 42.7/12, so that range was an artefact of a
# small, self-selected sample — featured solves are the good ones by
# definition. Real solves go lower than they suggested, and probably lower
# than this.
#
# The floors still sit in a genuine gap, but with less headroom than first
# claimed: the weakest real solve clears log-odds 25 by 1.7x and 8 matches by
# 1.5x, against a false match that misses both by 2.6x and 4x. Worth
# revisiting if a solve ever lands between them — that is the measurement
# that would settle whether these numbers are right.
DEFAULT_MIN_LOGODDS = 25.0
DEFAULT_MIN_MATCHES = 8
MIN_LOGODDS = float(os.environ.get("SOLVE_MIN_LOGODDS", DEFAULT_MIN_LOGODDS))
MIN_MATCHES = int(os.environ.get("SOLVE_MIN_MATCHES", DEFAULT_MIN_MATCHES))

_catalog_cache = None


def _write_cfg(out_dir):
    # List index files explicitly: autoindex tries every file in the dir and
    # logs a load failure for non-index files like .gitkeep (issue #17).
    cfg = os.path.join(out_dir, "astrometry.cfg")
    try:
        index_files = sorted(f for f in os.listdir(INDEX_DIR)
                             if f.endswith(".fits"))
    except OSError:
        index_files = []
    lines = ["inparallel"]
    if index_files:
        lines += [f"index {os.path.join(INDEX_DIR, f)}" for f in index_files]
    else:
        lines += [f"add_path {INDEX_DIR}", "autoindex"]
    with open(cfg, "w") as f:
        f.write("\n".join(lines) + "\n")
    return cfg


# What solve-field prints when --cpulimit cuts a search short. "We searched
# that scale and your photo isn't there" and "we ran out of time" are different
# outcomes (#72): the first says the scale was wrong, the second says nothing
# at all.
CPU_LIMIT_MARKER = "CPU time limit reached"


def match_stats(out_dir):
    """Match quality from solve-field's solve.match, or None if unreadable.

    Kept best-effort on purpose: a solve that wrote a WCS but no readable
    match table is accepted rather than thrown away, since the alternative is
    losing real solves to an astrometry output change."""
    path = os.path.join(out_dir, "solve.match")
    if not os.path.exists(path):
        return None
    try:
        from astropy.io import fits

        with fits.open(path) as hdul:
            row = hdul[1].data[0]
            return {"logodds": float(row["LOGODDS"]),
                    "nmatch": int(row["NMATCH"]),
                    "ndistract": int(row["NDISTRACT"])}
    except Exception:
        return None


def _clear_artifacts(out_dir):
    """Drop a previous attempt's outputs so this one can't inherit them.

    solve_tiered reuses one directory for every tier, and solve-field only
    writes solve.wcs when it solves. Before #71 that was harmless (the first
    success ended the loop), but a rejected low-confidence match now leaves a
    WCS on disk while the loop keeps going — and the next tier would be
    credited with it."""
    for name in ("solve.wcs", "solve.match", "solve.corr", "solve.rdls",
                 "solve.new", "solve-indx.xyls"):
        try:
            os.unlink(os.path.join(out_dir, name))
        except FileNotFoundError:
            pass


def solve(image_path, out_dir, fov_bounds, unbounded_cpulimit=None):
    """Run one tier: the capped passes, then the unbounded pass if they miss.
    Returns dict with success, seconds, wcs_path, log tail.

    The capped passes search the brightest SOURCE_DEPTH sources twice
    over: those on sky, then those anywhere, each from the one extraction
    `_source_lists` keeps in `out_dir`. Between the two, a tier with the
    budget for it reads the sky list deeper (`_capped_plan`). With no
    usable source list the capped pass runs from the image, as it did
    before there was a mask.

    `unbounded_cpulimit` trims or skips the unbounded pass: None means the
    full CPU_LIMIT, 0 means capped passes only (the quick pass's ceiling on
    less-likely tiers).

    A solve-field exit code of 0 is necessary but not sufficient: the match has
    to clear MIN_LOGODDS/MIN_MATCHES as well (#71)."""
    lists, spent = _source_lists(image_path, out_dir)
    first = None
    for name, path, depth in _capped_plan(lists, unbounded_cpulimit != 0):
        first = _solve_once(path, out_dir, fov_bounds, objs=depth,
                            cpulimit=CAPPED_PASS_CPULIMIT,
                            size=(lists["width"], lists["height"]))
        spent += first["seconds"]
        first["pass"] = name
        if first["success"]:
            break
    if first is None:
        first = _solve_once(image_path, out_dir, fov_bounds,
                            objs=SOURCE_DEPTH, cpulimit=CAPPED_PASS_CPULIMIT)
        spent += first["seconds"]
        first["pass"] = "capped"
    first["seconds"] = round(spent, 2)
    if first["success"] or unbounded_cpulimit == 0:
        return first
    second = _solve_once(image_path, out_dir, fov_bounds, objs=None,
                         cpulimit=unbounded_cpulimit or CPU_LIMIT)
    second["seconds"] = round(spent + second["seconds"], 2)
    second["pass"] = "unbounded"
    return second


def _capped_plan(lists, thorough):
    """The capped searches for one tier, in order: (name, list, depth).

    The sky list at SOURCE_DEPTH, then deeper ("sky-deep") if this tier
    has the budget for it, then the plain list. `thorough` is whether the
    tier gets an unbounded pass at all: the deeper sky search is rationed
    the same way, for the same reason."""
    plan = []
    for name, path in (lists or {}).get("passes", []):
        plan.append((name, path, SOURCE_DEPTH))
        if (name == "sky" and thorough and SKY_SOURCE_DEPTH != SOURCE_DEPTH
                and (lists.get("sky_sources") or 0) > SOURCE_DEPTH):
            plan.append(("sky-deep", path, SKY_SOURCE_DEPTH))
    return plan


SOURCES_META = "sources.json"


def _source_lists(image_path, out_dir):
    """The source lists the capped passes search, extracted once per job.

    Returns (lists, seconds): `lists` is {"width", "height", "passes":
    [(name, xyls path), ...]} or None when there is nothing to search from,
    and `seconds` is what the extraction cost this call, zero when the
    lists were already in `out_dir`. solve_tiered runs every tier, and
    deep mode after quick, in one directory, so the extraction that used
    to precede every capped pass now happens once.

    Best-effort like match_stats: any failure here means the capped pass
    runs from the image as it always did, never that the solve is lost."""
    meta_path = os.path.join(out_dir, SOURCES_META)
    try:
        with open(meta_path) as fh:
            meta = json.load(fh)
        if meta.get("image") == image_path:
            return (meta if meta.get("passes") else None), 0.0
    except (OSError, ValueError):
        pass
    t0 = time.monotonic()
    try:
        meta = _extract_sources(image_path, out_dir)
    except Exception:
        meta = None
    meta = dict(meta or {"passes": []}, image=image_path)
    try:
        with open(meta_path, "w") as fh:
            json.dump(meta, fh)
    except OSError:
        pass
    return (meta if meta["passes"] else None), time.monotonic() - t0


def _extract_sources(image_path, out_dir):
    """Run solve-field's own extraction and write the lists to search.

    The plain list is solve-field's, in solve-field's order, so the capped
    pass over it is the search that shipped before. The sky list is the
    same rows with the foreground ones dropped; it is only worth a pass of
    its own when it has enough sources and leads with different ones."""
    from astropy.io import fits

    os.makedirs(out_dir, exist_ok=True)
    cmd = ["solve-field", "--just-augment", "--dir", out_dir,
           "--out", "sources", "--overwrite", "--no-plots",
           "--downsample", "2", image_path]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    axy = os.path.join(out_dir, "sources.axy")
    if proc.returncode != 0 or not os.path.exists(axy):
        return None
    with fits.open(axy) as hdul:
        width = int(hdul[0].header["IMAGEW"])
        height = int(hdul[0].header["IMAGEH"])
        names = hdul[1].columns.names
        rows = np.array([[float(r[c]) for c in names] for r in hdul[1].data],
                        dtype=np.float32).reshape(-1, len(names))
    if not len(rows):
        return None

    def write(name, subset):
        path = os.path.join(out_dir, name)
        cols = [fits.Column(name=c, format="E", array=subset[:, i])
                for i, c in enumerate(names)]
        fits.HDUList([fits.PrimaryHDU(),
                      fits.BinTableHDU.from_columns(cols)]).writeto(
                          path, overwrite=True)
        return path

    passes = []
    mask = skymask.sky_mask(image_path)
    n_sky = None
    if mask is not None:
        keep = skymask.in_sky(mask, rows[:, names.index("X")],
                              rows[:, names.index("Y")])
        n_sky = int(keep.sum())
        sky = rows[keep]
        # Over as much of the list as a sky pass will read: a mask that
        # only removed sources below that is not a different search.
        depth = max(SOURCE_DEPTH, SKY_SOURCE_DEPTH) if SKY_SOURCE_DEPTH else len(rows)
        differs = not np.array_equal(sky[:depth], rows[:depth])
        if n_sky >= SKY_MIN_SOURCES and differs:
            passes.append(("sky", write("sources-sky.xyls", sky)))
    passes.append(("capped", write("sources-all.xyls", rows)))
    return {"width": width, "height": height, "passes": passes,
            "sources": len(rows), "sky_sources": n_sky}


def _solve_once(image_path, out_dir, fov_bounds, objs, cpulimit, size=None):
    """One solve-field run. `image_path` is the photo, or, when `size` gives
    the (width, height) of the frame it came from, a source list already
    extracted from it."""
    os.makedirs(out_dir, exist_ok=True)
    _clear_artifacts(out_dir)
    cfg = _write_cfg(out_dir)
    low, high = fov_bounds
    cmd = [
        "solve-field",
        "--config", cfg,
        "--dir", out_dir,
        "--out", "solve",
        "--overwrite",
        "--no-plots",
    ]
    if size:
        cmd += ["--width", str(size[0]), "--height", str(size[1])]
    else:
        cmd += ["--downsample", "2"]
    cmd += [
        "--cpulimit", str(cpulimit),
        "--scale-units", "degwidth",
        "--scale-low", f"{low:.2f}",
        "--scale-high", f"{high:.2f}",
    ]
    if objs:
        cmd += ["--objs", str(objs)]
    cmd.append(image_path)
    t0 = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True)
    seconds = time.monotonic() - t0
    wcs_path = os.path.join(out_dir, "solve.wcs")
    solved = proc.returncode == 0 and os.path.exists(wcs_path)
    output = proc.stdout + proc.stderr
    log_tail = "\n".join(output.strip().splitlines()[-15:])
    # Read from the whole output, not log_tail: the marker is often followed by
    # more than fifteen lines of teardown chatter.
    timed_out = CPU_LIMIT_MARKER in output and not solved

    stats = match_stats(out_dir) if solved else None
    low_confidence = bool(stats) and (stats["logodds"] < MIN_LOGODDS
                                      or stats["nmatch"] < MIN_MATCHES)
    if low_confidence:
        solved = False

    return {
        "success": solved,
        "seconds": round(seconds, 2),
        "wcs_path": wcs_path if solved else None,
        "fov_bounds": [round(low, 1), round(high, 1)],
        "log_tail": log_tail,
        "match": stats,
        "low_confidence": low_confidence,
        "timed_out": timed_out,
    }


# Scale ranges tried in order when we have no (trustworthy) EXIF hint, or when
# the EXIF-derived range fails (crops keep focal length but shrink the field).
# Phone-typical widths first, then the cropped/zoomed range, then telephoto.
#
# The shipped indexes (4108-4119) reach narrower than they were specified for:
# measured 2026-08-14, synthetic fields solve in ~0.7s down to 2.5 deg and
# fail below that. A 10x phone periscope is ~8.6 deg and a 5x is ~17, so the
# telephoto tier is about photos whose EXIF didn't survive (screenshots,
# re-encodes) — with a focal length present, tier_plan hints the scale
# directly and never needs it. It runs last because a miss costs a full
# CPU_LIMIT; quick mode reaches it only on the photos it was written for,
# the ones with no EXIF tiers to size the pass to instead (#160).
FALLBACK_TIERS = [(30.0, 90.0), (8.0, 35.0), (2.5, 10.0)]

# Widest field the shipped indexes (4108-4119, quads to ~30 deg) can
# plausibly solve. Bench 2026-08-13 (#46): 0/9 ultrawide shots whose EXIF
# put the field at ~117 deg solved on any tier — their EXIF tier just
# burned ~70s each before the fallbacks got their (equally doomed) turn.
MAX_EXIF_FIELD = 110.0


def exif_tiers(exif_info):
    """The EXIF-derived scale tiers, most likely first: the uncropped
    bracket, then the sensor-crop extension. Empty when EXIF offers no
    trustworthy hint — no focal length, or a field wider than the indexes
    cover (#46, ultrawide lenses).

    Split out of tier_plan so the worker can size its quick pass to the
    EXIF tiers: a hidden-crop shot then solves without a "try harder"
    click instead of failing the uncropped bracket and stopping."""
    f35 = exif_info.get("focal_35mm")
    if not f35:
        return []
    # fov_deg is orientation-corrected (portrait frames are narrower
    # across than 36mm/f35 implies). Older job records predate the key —
    # deepen replans from stored exif_json — so fall back to the
    # landscape formula they were written with (likewise fov_tiers,
    # whose records carried one full-envelope tier in fov_bounds).
    fov = exif_info.get("fov_deg")
    if fov is None:
        fov = math.degrees(2 * math.atan(36.0 / (2 * f35)))
    if fov > MAX_EXIF_FIELD:
        return []
    return [tuple(t) for t in exif_info.get("fov_tiers")
            or [exif_info["fov_bounds"]]]


def tier_plan(exif_info):
    """The scale tiers a full solve would try, in order: EXIF-derived
    bounds first when trustworthy — the uncropped range, then the
    sensor-crop extension — then the fallbacks (deduped)."""
    tiers = exif_tiers(exif_info)
    for t in FALLBACK_TIERS:
        if not any(abs(t[0] - u[0]) < 2 and abs(t[1] - u[1]) < 2 for u in tiers):
            tiers.append(t)
    return tiers


def quick_tiers(exif_info, plan=None):
    """The scale brackets a quick pass runs, given what EXIF offers.

    With a focal length: the EXIF-derived brackets only — the uncropped one
    plus the sensor-crop extension, so a hidden-crop phone shot (#57) solves
    without a "try harder" click, while the fallbacks wait for deep mode
    rather than charging every hinted upload for tiers its own scale
    estimate already ruled out.

    Without one there is nothing to size the pass to, so it runs the whole
    fallback plan (#160). Lives here rather than in the worker because the
    bench has to ask the same question to measure it: it used to run the
    full plan under the quick budget, which is neither mode the site ships.
    """
    if plan is None:
        plan = tier_plan(exif_info)
    return plan[:len(exif_tiers(exif_info))] or plan


def solve_tiered(image_path, out_dir, exif_info, tiers=None, quick=False):
    """Run solve() over successively broader scale guesses until one sticks.
    Returns the last solve() result, with an `attempts` summary appended.
    `tiers` overrides the plan (the worker's quick/deep split).

    `quick` applies the uploader-is-watching budget: the trimmed unbounded
    pass on the first (most likely) tier, the capped pass alone on the
    rest. Attempts then carry thorough=False so deep mode re-runs those
    tiers with the full budget instead of skipping them as already tried."""
    if tiers is None:
        tiers = tier_plan(exif_info)
    if not tiers:
        return {"success": False, "seconds": 0.0, "wcs_path": None,
                "fov_bounds": [0.0, 0.0], "log_tail": "no untried field scales",
                "attempts": [], "total_seconds": 0.0}

    attempts = []
    result = None
    for i, bounds in enumerate(tiers):
        limit = (QUICK_UNBOUNDED_CPULIMIT if i == 0 else 0) if quick else None
        result = solve(image_path, out_dir, bounds, unbounded_cpulimit=limit)
        attempt = {
            "fov_bounds": result["fov_bounds"],
            "seconds": result["seconds"],
            "success": result["success"],
            "timed_out": result.get("timed_out", False),
            "thorough": not quick,
        }
        # match/low_confidence ride along only when solve-field produced a
        # match to judge; timed_out above is on every attempt. The common
        # failure — nothing matched at all — carries neither key.
        if result.get("match"):
            attempt["match"] = result["match"]
            attempt["low_confidence"] = result["low_confidence"]
        # Which pass ended the tier: "sky", "capped" or "unbounded". On a
        # success it says whether the sky mask is what found it.
        if result.get("pass"):
            attempt["pass"] = result["pass"]
        attempts.append(attempt)
        if result["success"]:
            break
    result["attempts"] = attempts
    result["total_seconds"] = round(sum(a["seconds"] for a in attempts), 2)
    return result


# HYG's three-letter Greek abbreviations (`bayer` column) -> the letter itself.
GREEK_LETTERS = {
    "Alp": "α", "Bet": "β", "Gam": "γ", "Del": "δ", "Eps": "ε", "Zet": "ζ",
    "Eta": "η", "The": "θ", "Iot": "ι", "Kap": "κ", "Lam": "λ", "Mu": "μ",
    "Nu": "ν", "Xi": "ξ", "Omi": "ο", "Pi": "π", "Rho": "ρ", "Sig": "σ",
    "Tau": "τ", "Ups": "υ", "Phi": "φ", "Chi": "χ", "Psi": "ψ", "Ome": "ω",
}
_SUPERSCRIPTS = str.maketrans("123456789", "¹²³⁴⁵⁶⁷⁸⁹")


def _bayer_name(row):
    """Display name like "α Lup" or "γ² Vel" from HYG's `bayer`/`con`
    columns, or None when the row has no usable Bayer designation.
    hygdata_v41 writes component indices as "Gam-2"; accept "Gam2" too,
    since fetch-catalog.sh pulls an unpinned CURRENT csv that could drift."""
    bayer = (row.get("bayer") or "").strip()
    con = (row.get("con") or "").strip()
    if not bayer or not con:
        return None
    m = re.fullmatch(r"([A-Za-z]+)-?(\d?)", bayer)
    if not m:
        return None
    letter = GREEK_LETTERS.get(m.group(1))
    if not letter:
        return None
    return f"{letter}{m.group(2).translate(_SUPERSCRIPTS)} {con}"


def star_name(row):
    """The name a star is labelled with: its proper name, else its Bayer
    designation, else None. The Sun has none. The fly-around page joins a
    solve's labels back to the catalog by this name (fly.py), so there is
    one rule for it and it lives here."""
    name = (row.get("proper") or "").strip()
    if name == "Sol":
        return None
    if name:
        return name
    # Unnamed secondary components (Castor B and friends) would duplicate
    # their primary's designation at the same pixel.
    if (row.get("comp") or "1").strip() not in ("", "1"):
        return None
    return _bayer_name(row)


def load_catalog():
    """HYG database rows for bright stars, brightest first: proper-named
    stars plus Bayer designations for the bright stars without one.
    HYG stores RA in hours; convert to degrees."""
    global _catalog_cache
    if _catalog_cache is not None:
        return _catalog_cache
    path = os.path.join(CATALOG_DIR, "hyg.csv")
    stars = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            name = star_name(row)
            if not name:
                continue
            try:
                mag = float(row["mag"])
                ra = float(row["ra"]) * 15.0
                dec = float(row["dec"])
            except (KeyError, ValueError):
                continue
            if mag > 4.5:
                continue
            stars.append({"name": name, "ra": ra, "dec": dec, "mag": mag,
                          "con": (row.get("con") or "").strip()})
    stars.sort(key=lambda s: s["mag"])
    _catalog_cache = stars
    return stars


def pointing(wcs_path, width, height):
    """Where the solve put the frame: centre RA/Dec in degrees and the
    pixel scale in arcseconds, from the WCS. The one summary of a solve
    worth quoting in a bug report (#137), and the feed's thumbnails and
    the sky-overlap link (#119) will want it too."""
    from astropy.io import fits
    from astropy.wcs import WCS
    from astropy.wcs.utils import proj_plane_pixel_scales

    with fits.open(wcs_path) as hdul:
        wcs = WCS(hdul[0].header)
    ra, dec = (float(v) for v in wcs.all_pix2world(width / 2.0, height / 2.0, 0))
    scale = float(max(proj_plane_pixel_scales(wcs))) * 3600.0
    return {"ra": round(ra, 3), "dec": round(dec, 3),
            "arcsec_per_px": round(scale, 2),
            "fov_deg": [round(scale * width / 3600.0, 1), round(scale * height / 3600.0, 1)]}


def annotate(wcs_path, width, height, max_labels=40):
    """Project catalog stars through the solved WCS; return pixel-space labels."""
    from astropy.io import fits
    from astropy.wcs import WCS

    with fits.open(wcs_path) as hdul:
        wcs = WCS(hdul[0].header)

    labels = []
    for star in load_catalog():
        try:
            x, y = wcs.all_world2pix(star["ra"], star["dec"], 0)
            x, y = float(x), float(y)
        except Exception:
            # SIP inversion can fail to converge for points far off-frame.
            continue
        if not (0 <= x < width and 0 <= y < height):
            continue
        labels.append({"name": star["name"], "x": round(x, 1),
                       "y": round(y, 1), "mag": star["mag"], "kind": "star"})
        if len(labels) >= max_labels:
            break
    return labels


# How deep to read the catalog for the limiting-magnitude estimate (#122).
# A handheld night-mode shot reaches 4 to 6; a 16-second tripod frame at
# a dark site was measured still detecting its catalog stars at 7.75.
# The margin above that is what lets the estimate see the detection rate
# fall, rather than run out of stars first.
DEEP_MAG_LIMIT = 9.0
_deep_cache = None


def load_deep_catalog(max_mag=DEEP_MAG_LIMIT):
    """Every HYG star to `max_mag` as parallel (ra, dec, mag) arrays, no
    name filter: the depth estimate needs the faint end the labelled
    catalog deliberately stops short of. Unnamed secondary components are
    dropped as load_catalog drops them: they sit on their primary's pixel,
    and one peak must not count as two detections. Read once per
    process."""
    global _deep_cache
    if _deep_cache is not None and _deep_cache[0] == max_mag:
        return _deep_cache[1]
    path = os.path.join(CATALOG_DIR, "hyg.csv")
    ras, decs, mags = [], [], []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("proper") or "").strip() == "Sol":
                continue
            if not (row.get("proper") or "").strip() \
                    and (row.get("comp") or "1").strip() not in ("", "1"):
                continue
            try:
                mag = float(row["mag"])
                if mag > max_mag:
                    continue
                ra = float(row["ra"]) * 15.0
                dec = float(row["dec"])
            except (KeyError, ValueError):
                continue
            ras.append(ra)
            decs.append(dec)
            mags.append(mag)
    arrays = (np.asarray(ras, dtype=float), np.asarray(decs, dtype=float),
              np.asarray(mags, dtype=float))
    _deep_cache = (max_mag, arrays)
    return arrays


def project_deep(wcs_path, width, height, max_mag=DEEP_MAG_LIMIT):
    """Every catalog star to `max_mag` that lands in the frame, as
    [(x, y, mag)] brightest first: the population the depth estimate
    (#122) tests against the pixels. A spherical cut around the field
    centre comes first, so the SIP inversion only ever runs on stars near
    the field, where it converges."""
    from astropy.io import fits
    from astropy.wcs import WCS
    from astropy.wcs.utils import proj_plane_pixel_scales

    with fits.open(wcs_path) as hdul:
        wcs = WCS(hdul[0].header)
    ra0, dec0 = (math.radians(float(v)) for v in wcs.wcs.crval)
    scale = float(max(proj_plane_pixel_scales(wcs)))  # degrees per pixel
    radius = math.radians(scale * math.hypot(width, height) / 2.0 * 1.2)

    ras, decs, mags = load_deep_catalog(max_mag)
    ra_r, dec_r = np.radians(ras), np.radians(decs)
    cos_sep = (math.sin(dec0) * np.sin(dec_r)
               + math.cos(dec0) * np.cos(dec_r) * np.cos(ra_r - ra0))
    near = cos_sep >= math.cos(min(radius, math.pi / 2))
    if not near.any():
        return []
    xs, ys = wcs.all_world2pix(ras[near], decs[near], 0, quiet=True)
    xs, ys = np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
    ok = (np.isfinite(xs) & np.isfinite(ys)
          & (xs >= 0) & (xs < width) & (ys >= 0) & (ys < height))
    m = mags[near][ok]
    order = np.argsort(m, kind="stable")
    return [(float(x), float(y), float(g))
            for x, y, g in zip(xs[ok][order], ys[ok][order], m[order])]
