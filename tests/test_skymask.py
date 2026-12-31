"""The sky mask: which parts of a frame the capped pass should look at first.

The photo that prompted it was a gap of sky between floodlit trees whose
brightest 50 sources were nearly all leaves. These pin the behaviour that
makes the mask safe to put in front of every solve: textured foreground
goes, flat sky stays, and a frame with no foreground loses nothing."""

import numpy as np

from app import skymask
from tests import synth

W, H = 1600, 1200
# Trees down the left third and along the bottom, sky in between.
CLUTTER = [(0, 0, 520, H), (520, 900, W, H)]


def _sky_points(seed=3, n=60):
    rng = np.random.default_rng(seed)
    return [(float(x), float(y)) for x, y in
            zip(rng.uniform(640, W - 40, n), rng.uniform(40, 780, n))]


def test_foreground_is_masked_and_sky_is_kept(tmp_path):
    path = tmp_path / "trees.jpg"
    stars = _sky_points()
    synth.render_points(str(path), stars, width=W, height=H, clutter=CLUTTER)
    mask = skymask.sky_mask(str(path))

    xs, ys = zip(*stars)
    assert skymask.in_sky(mask, xs, ys).all(), "every star in the gap survives"

    rng = np.random.default_rng(9)
    leaves_x = np.concatenate([rng.uniform(5, 510, 200), rng.uniform(530, W - 5, 200)])
    leaves_y = np.concatenate([rng.uniform(5, H - 5, 200), rng.uniform(910, H - 5, 200)])
    assert not skymask.in_sky(mask, leaves_x, leaves_y).any(), \
        "nothing inside the trees is offered to the solver"


def test_the_fringe_of_the_foreground_goes_with_it(tmp_path):
    """The outermost leaves sit in blocks that are mostly sky. A point one
    block outside the trees is masked; one well clear of them is not."""
    path = tmp_path / "trees.jpg"
    synth.render_points(str(path), _sky_points(), width=W, height=H,
                        clutter=CLUTTER)
    mask = skymask.sky_mask(str(path))
    cell = mask["cell"]
    assert not skymask.in_sky(mask, [520 + cell], [400])[0]
    assert skymask.in_sky(mask, [520 + (skymask.GROW + 3) * cell], [400])[0]


def test_a_frame_that_is_all_sky_loses_nothing(tmp_path):
    path = tmp_path / "sky.jpg"
    synth.render_points(str(path), _sky_points(), width=W, height=H)
    mask = skymask.sky_mask(str(path))
    assert mask["sky"].all()


def test_uniform_noise_is_not_mistaken_for_foreground(tmp_path):
    """A short handheld exposure is rough everywhere. The mask judges each
    block against the frame's own quiet blocks, so a frame with no quiet
    blocks masks nothing and the solver sees what it always saw."""
    path = tmp_path / "noise.jpg"
    synth.render_noise(str(path))
    mask = skymask.sky_mask(str(path))
    assert mask["sky"].mean() > 0.98


def test_a_bright_star_is_not_masked_by_its_own_halo(tmp_path, monkeypatch):
    """Rigel and the Orion Nebula were both masked out of the photo this
    was written for: a fat saturated star fills enough of its block to
    look like texture. A small patch alone in the sky is put back."""
    path = tmp_path / "bright.jpg"
    stars = _sky_points()
    # Centred on a block, with a saturated core about 15px across.
    bright = (1096.0, 408.0)
    synth.render_points(str(path), stars + [bright], width=W, height=H,
                        amps=[180.0] * len(stars) + [1500.0], sigma=4.0,
                        clutter=CLUTTER)
    mask = skymask.sky_mask(str(path))
    assert skymask.in_sky(mask, [bright[0]], [bright[1]])[0]
    # ...and the trees are still trees.
    assert not skymask.in_sky(mask, [250.0], [600.0])[0]

    # The rule is what saved it: without it the star is the first to go.
    monkeypatch.setattr(skymask, "MAX_ISLAND", 0)
    mask = skymask.sky_mask(str(path))
    assert not skymask.in_sky(mask, [bright[0]], [bright[1]])[0]


def test_a_patch_too_big_to_be_a_star_stays_masked(tmp_path):
    """Nine blocks was tried as the limit and put lit pieces of foreground
    back on a real photo. A lamp-sized patch alone in the sky stays out."""
    path = tmp_path / "lamp.jpg"
    lamp = (1040, 368, 1120, 448)  # 5x5 blocks of texture, clear of the trees
    synth.render_points(str(path), _sky_points(), width=W, height=H,
                        clutter=CLUTTER + [lamp])
    mask = skymask.sky_mask(str(path))
    assert not skymask.in_sky(mask, [1080.0], [408.0])[0]


def test_coordinates_are_in_the_image_s_own_pixels(tmp_path):
    """The mask is computed at a working width; sources come back from
    solve-field in full-resolution pixels. A 2x frame gives the same
    answer at 2x the coordinates."""
    path = tmp_path / "big.jpg"
    stars = [(2 * x, 2 * y) for x, y in _sky_points()]
    synth.render_points(str(path), stars, width=2 * W, height=2 * H,
                        clutter=[tuple(2 * v for v in box) for box in CLUTTER],
                        sigma=2.6)
    mask = skymask.sky_mask(str(path))
    assert mask["cell"] == 2 * skymask.BLOCK
    xs, ys = zip(*stars)
    assert skymask.in_sky(mask, xs, ys).all()
    assert not skymask.in_sky(mask, [500.0], [1200.0])[0]


def test_unreadable_image_is_no_mask(tmp_path):
    path = tmp_path / "broken.jpg"
    path.write_text("not an image")
    assert skymask.sky_mask(str(path)) is None
    assert skymask.sky_mask(str(tmp_path / "missing.jpg")) is None
