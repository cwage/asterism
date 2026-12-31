"""Which parts of a frame are sky, so the solver is not handed the trees.

solve-field ranks the sources it extracts by brightness and searches from
the top. A lit tree, a porch, a string of leaves against the sky are all
brighter than stars and all made of small bright details, so they fill
the top of that list: on the upload this was written for (2026-12-31, a
gap of sky between floodlit eucalypts) 1417 sources were extracted, the
brightest 50 held two or three real stars, and every tier timed out for
eight minutes over a field whose inner third solved in 2.6 seconds once
cropped by hand.

Judging sources one at a time does not separate them: a leaf tip against
dark sky is a compact, isolated peak, which is exactly what a star is.
`verify.count_stars`' isolation test, tried on that photo's source list,
kept 621 of 1417 and three of the top 50. What separates them is the
neighbourhood. Sky is flat apart from a few star pixels; foreground is
textured everywhere. So the frame is cut into blocks and each block is
judged by the spread of its brightness (the interquartile range, which
a handful of star pixels cannot move), relative to the quietest blocks
of the same frame. No absolute level is involved, so a noisy short
exposure, where every block is equally rough, masks nothing.

The mask only ever narrows what the capped pass looks at first. The
unfiltered searches still run behind it (`solver.solve`), so a wrong mask
costs seconds, not a solve.
"""

import numpy as np
from PIL import Image

# The mask is computed at one working width, like the star gate
# (`verify.GATE_WIDTH`), so the block size means the same thing on a 3MP
# and a 50MP upload.
MASK_WIDTH = 1600
BLOCK = 16

# The two percentiles of a block's brightness whose difference is its
# spread: the interquartile range.
SPREAD_PERCENTILES = (25, 75)

# A block is foreground when its spread exceeds SPREAD_K times the spread
# of the frame's quiet blocks (the 20th percentile). SPREAD_FLOOR keeps a
# denoised night-mode sky, whose spread is near zero, from making ordinary
# sensor grain look like texture.
SPREAD_K = 3.0
SPREAD_FLOOR = 2.0
QUIET_PERCENTILE = 20

# Foreground is grown by this many blocks: the outermost leaves of a tree
# sit in blocks that are mostly sky, and they are the brightest isolated
# points in the frame.
GROW = 2

# A foreground patch this small, alone in the sky, is a bright star's halo
# (or a planet, or a small nebula), not a tree: put it back. Without this
# the brightest stars in a frame are the first thing the mask removes.
#
# Measured 2026-12-31 on the capped sky pass alone, over 34 photos (the
# six production failures of the week and 28 corpus frames, EXIF ignored;
# the unmasked list solves 16):
#
#     no islands restored   21 solved, 2 the unmasked list solves are lost
#     up to 9 blocks        22 solved, none lost
#     up to 3 blocks        23 solved, none lost
#
# Nine is too generous: on one shaken phone shot it put back lit pieces of
# foreground along with the stars. Taking the spread from the dark half of
# each block instead (10th to 50th percentile), which no star halo can
# move, was tried in place of this and was worse than no mask: 12 solved.
MAX_ISLAND = 3


def _drop_islands(fg, max_cells):
    """Clear 8-connected foreground components of at most `max_cells`."""
    fg = fg.copy()
    seen = np.zeros_like(fg)
    gh, gw = fg.shape
    for y0, x0 in zip(*np.nonzero(fg)):
        if seen[y0, x0]:
            continue
        seen[y0, x0] = True
        stack, cells = [(y0, x0)], []
        while stack:
            y, x = stack.pop()
            cells.append((y, x))
            for ny in range(max(0, y - 1), min(gh, y + 2)):
                for nx in range(max(0, x - 1), min(gw, x + 2)):
                    if fg[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        if len(cells) <= max_cells:
            for y, x in cells:
                fg[y, x] = False
    return fg


def _grow(fg, steps):
    gh, gw = fg.shape
    for _ in range(steps):
        p = np.pad(fg, 1)
        fg = np.zeros_like(fg)
        for dy in (0, 1, 2):
            for dx in (0, 1, 2):
                fg |= p[dy:dy + gh, dx:dx + gw]
    return fg


def sky_mask(image_path):
    """The frame's sky as a coarse grid, or None if the image can't be read.

    Returns {"sky": bool array (rows, cols), "cell": block size in the
    image's own pixels}. True means sky."""
    try:
        with Image.open(image_path) as src:
            full_w = src.width
            img = src.convert("L")
            if img.width > MASK_WIDTH:
                img = img.resize(
                    (MASK_WIDTH,
                     max(1, round(img.height * MASK_WIDTH / img.width))),
                    Image.LANCZOS)
            a = np.asarray(img, dtype=np.float32)
    except Exception:
        return None
    h, w = a.shape
    gh, gw = h // BLOCK, w // BLOCK
    if gh < 1 or gw < 1:
        return None
    blocks = a[:gh * BLOCK, :gw * BLOCK].reshape(gh, BLOCK, gw, BLOCK)
    blocks = blocks.transpose(0, 2, 1, 3).reshape(gh, gw, -1)
    lo, hi = np.percentile(blocks, SPREAD_PERCENTILES, axis=2)
    spread = hi - lo
    quiet = max(float(np.percentile(spread, QUIET_PERCENTILE)), SPREAD_FLOOR)
    fg = spread > SPREAD_K * quiet
    fg = _grow(_drop_islands(fg, MAX_ISLAND), GROW)
    return {"sky": ~fg, "cell": BLOCK * full_w / w}


def in_sky(mask, xs, ys):
    """Which of the points (in image pixels) fall on sky."""
    sky = mask["sky"]
    gh, gw = sky.shape
    bx = np.clip((np.asarray(xs) / mask["cell"]).astype(int), 0, gw - 1)
    by = np.clip((np.asarray(ys) / mask["cell"]).astype(int), 0, gh - 1)
    return sky[by, bx]
