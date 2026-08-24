#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
img2gds.py — convert an image (PNG/JPG/BMP/SVG) into a DRC-safe GDSII
logo cell for chip tapeout.

Pipeline (all geometry is a union of square "pixels" of size --pixel um):
  1. rasterize input at high resolution
  2. auto-crop content, fit into the target W x H box (aspect preserved)
  3. area-average down to the pixel grid, threshold at --threshold coverage
  4. cleanup: drop tiny islands / fill tiny holes (min-area rule)
  5. resolve checkerboard corner-touching pixels (0-width contact DRC error)
  6. punch relief holes until no metal is locally wider than --max-width
     (voids "min space when width > X um" wide-metal rules)
  7. merge pixel rows into polygons, fracture to <200 vertices,
     write identical geometry on every requested layer
  8. re-measure the final bitmap and report the rules it actually meets

DRC guarantees by construction:
  min width  = min space = --pixel        (choose >= your worst metal rule)
  max local metal width <= --max-width    (set below the wide-metal threshold)
  min area  >= --min-area
  every vertex on the --pixel grid (make it a multiple of your mfg grid)

All numeric defaults are neutral placeholders. Look up the real values in
your own PDK's design-rule manual and layer map before taping out.

Example:
  python img2gds.py logo.png -o logo.gds --size 350x100 --pixel 0.5 \\
      --layers 10,12,14,16,18 --max-width 9 --cell MY_LOGO
"""
import argparse, os, sys, tempfile

import numpy as np

try:
    import cv2
except ImportError:
    sys.exit("missing dependency: pip install opencv-python-headless")
try:
    import gdstk
except ImportError:
    sys.exit("missing dependency: pip install gdstk")
from PIL import Image

Image.MAX_IMAGE_PIXELS = None
RASTER_LONG_SIDE = 6000        # supersampled rasterization target (px)


# ----------------------------------------------------------------------
# input loading
# ----------------------------------------------------------------------
def load_input(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pptx":
        sys.exit("PPTX is not supported. Export the slide as PNG "
                 "(File > Save As > PNG) and pass the PNG instead.")
    if ext == ".svg":
        try:
            import cairosvg
        except ImportError:
            sys.exit("missing dependency for SVG: pip install cairosvg")
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "r.png")
            cairosvg.svg2png(url=path, write_to=out,
                             output_width=RASTER_LONG_SIDE)
            return Image.open(out).copy()
    return Image.open(path)


def to_mask_gray(pil, invert):
    """float 0..1 coverage map; 1 = metal. Uses alpha if meaningful,
    else dark-on-light luminance."""
    a = np.asarray(pil, dtype=np.float32)
    if pil.mode in ("RGBA", "LA") and a[..., -1].min() < 250:
        alpha = a[..., -1] / 255.0
        if pil.mode == "RGBA":
            ink = 1.0 - a[..., :3].mean(axis=2) / 255.0   # dark -> coverage
            # if visible pixels are mostly dark artwork, weight by darkness;
            # otherwise (colored/white artwork) alpha alone defines the shape
            cov = alpha * ink if ink[alpha > 0.5].mean() > 0.3 else alpha
        else:
            cov = alpha
    else:
        cov = 1.0 - np.asarray(pil.convert("L"), dtype=np.float32) / 255.0
    if invert:
        cov = 1.0 - cov
    return np.clip(cov, 0, 1)


# ----------------------------------------------------------------------
# bitmap operations
# ----------------------------------------------------------------------
def autocrop(cov, thr=0.2, pad_frac=0.01):
    ys, xs = np.where(cov > thr)
    if len(xs) == 0:
        sys.exit("input appears empty after thresholding "
                 "(try --invert or check the file).")
    p = int(max(cov.shape) * pad_frac)
    y0, y1 = max(ys.min() - p, 0), min(ys.max() + p + 1, cov.shape[0])
    x0, x1 = max(xs.min() - p, 0), min(xs.max() + p + 1, cov.shape[1])
    return cov[y0:y1, x0:x1]


def fit_to_grid(cov, gw, gh):
    """fit coverage map into gw x gh pixel grid, centered, aspect kept.
    INTER_AREA resize == box-filter supersampling (anti-aliased)."""
    ih, iw = cov.shape
    s = min(gw / iw, gh / ih)
    nw, nh = max(1, int(round(iw * s))), max(1, int(round(ih * s)))
    r = cv2.resize(cov, (nw, nh), interpolation=cv2.INTER_AREA)
    out = np.zeros((gh, gw), np.float32)
    y0, x0 = (gh - nh) // 2, (gw - nw) // 2
    out[y0:y0 + nh, x0:x0 + nw] = r
    return out


def drop_small_islands(bw, min_px):
    n, lab, st, _ = cv2.connectedComponentsWithStats(bw, connectivity=8)
    for i in range(1, n):
        if st[i, cv2.CC_STAT_AREA] < min_px:
            bw[lab == i] = 0
    return bw


def fill_small_holes(bw, min_px):
    inv = (1 - bw).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(inv, connectivity=4)
    for i in range(1, n):
        if st[i, cv2.CC_STAT_AREA] < min_px:
            bw[lab == i] = 1
    return bw


def fix_checkerboard(b):
    """fill 2x2 blocks around diagonal-only pixel contacts."""
    while True:
        d1 = (b[:-1, :-1] == 1) & (b[1:, 1:] == 1) & \
             (b[:-1, 1:] == 0) & (b[1:, :-1] == 0)
        d2 = (b[:-1, 1:] == 1) & (b[1:, :-1] == 1) & \
             (b[:-1, :-1] == 0) & (b[1:, 1:] == 0)
        ys, xs = np.where(d1 | d2)
        if len(ys) == 0:
            return b
        for y, x in zip(ys, xs):
            b[y:y + 2, x:x + 2] = 1


def limit_width(bw, pix, max_w_um, hole_um):
    """punch square relief holes at the widest spots until no local metal
    width exceeds max_w_um."""
    hs = max(2, int(round(hole_um / pix)))
    n = 0
    while True:
        dist = cv2.distanceTransform(bw, cv2.DIST_L2, 5) * pix
        if dist.max() <= max_w_um / 2:
            return bw, n, 2 * dist.max()
        cy, cx = np.unravel_index(np.argmax(dist), dist.shape)
        y0, x0 = max(0, cy - hs // 2), max(0, cx - hs // 2)
        bw[y0:y0 + hs, x0:x0 + hs] = 0
        n += 1
        if n > 20000:
            sys.exit("width limiter did not converge; increase --hole "
                     "or --max-width.")


def verify(bw, pix, min_area, max_w_um):
    """re-measure the finished bitmap; returns (min island, min hole,
    max width, checkerboard count) in um^2 / um. Holes touching the frame
    border are background, not holes."""
    px_area = pix * pix
    n, lab, st, _ = cv2.connectedComponentsWithStats(bw, connectivity=8)
    isl = min((st[i, cv2.CC_STAT_AREA] for i in range(1, n)), default=0)

    n, lab, st, _ = cv2.connectedComponentsWithStats((1 - bw).astype(np.uint8),
                                                     connectivity=4)
    outer = set(lab[0, :]) | set(lab[-1, :]) | set(lab[:, 0]) | set(lab[:, -1])
    hole = min((st[i, cv2.CC_STAT_AREA] for i in range(1, n)
                if i not in outer), default=0)

    mw = 2 * cv2.distanceTransform(bw, cv2.DIST_L2, 5).max() * pix
    d1 = (bw[:-1, :-1] == 1) & (bw[1:, 1:] == 1) & \
         (bw[:-1, 1:] == 0) & (bw[1:, :-1] == 0)
    d2 = (bw[:-1, 1:] == 1) & (bw[1:, :-1] == 1) & \
         (bw[:-1, :-1] == 0) & (bw[1:, 1:] == 0)
    return isl * px_area, hole * px_area, mw, int((d1 | d2).sum())


# ----------------------------------------------------------------------
# bitmap -> GDS
# ----------------------------------------------------------------------
def bitmap_to_polys(bw, pix):
    gh, gw = bw.shape
    rects = []
    for r in range(gh):
        row = bw[r]
        y1, y0 = (gh - r) * pix, (gh - r - 1) * pix
        c = 0
        while c < gw:
            if row[c]:
                c2 = c
                while c2 < gw and row[c2]:
                    c2 += 1
                rects.append(gdstk.rectangle((c * pix, y0), (c2 * pix, y1)))
                c = c2
            else:
                c += 1
    return gdstk.boolean(rects, [], "or", precision=pix / 100)


def write_gds(merged, pix, layers, datatype, cell_name, out_path):
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    cell = lib.new_cell(cell_name)
    frags = []
    for p in merged:
        for f in p.fracture(max_points=199, precision=pix / 100):
            pts = np.round(np.asarray(f.points) / pix) * pix   # snap
            frags.append(pts)
    for L in layers:
        for pts in frags:
            cell.add(gdstk.Polygon(pts, layer=L, datatype=datatype))
    lib.write_gds(out_path)
    return len(frags)


def preview(bw, pix, layers, out_png, W, H):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    gh, gw = bw.shape
    fig, ax = plt.subplots(figsize=(min(20, W / 25 + 4),
                                    min(20, H / 25 + 4)))
    ax.imshow(bw, cmap="binary", origin="upper",
              extent=[0, gw * pix, 0, gh * pix], interpolation="nearest")
    ax.plot([0, W, W, 0, 0], [0, 0, H, H, 0], "r--", lw=0.8)
    ax.set_aspect("equal")
    ax.set_title(f"{W:g} x {H:g} um | pixel {pix:g} um | layers {layers}")
    plt.tight_layout()
    plt.savefig(out_png, dpi=200)
    plt.close(fig)


# ----------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="image -> DRC-safe GDS logo. All numeric defaults are "
                    "neutral placeholders; set them from your own PDK.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("input", help="PNG/JPG/BMP/SVG image")
    ap.add_argument("-o", "--output", default=None, help="output .gds path")
    ap.add_argument("--size", default="350x100",
                    help="target WxH in um, e.g. 350x100")
    ap.add_argument("--pixel", type=float, default=0.5,
                    help="pixel size in um = min width = min space; "
                    "set >= your worst metal min-width/space rule")
    ap.add_argument("--layers", default="10,12,14,16,18",
                    help="comma-separated GDS layer numbers; take them from "
                    "your own PDK layer map")
    ap.add_argument("--datatype", type=int, default=0)
    ap.add_argument("--cell", default="LOGO", help="GDS cell name")
    ap.add_argument("--max-width", type=float, default=9.0,
                    help="max allowed local metal width in um "
                    "(set just below your fab's wide-metal threshold)")
    ap.add_argument("--hole", type=float, default=2.0,
                    help="relief hole size in um for the width limiter")
    ap.add_argument("--min-area", type=float, default=1.0,
                    help="minimum island/hole area in um^2")
    ap.add_argument("--threshold", type=float, default=0.5,
                    help="pixel ON coverage threshold (0..1); lower = bolder")
    ap.add_argument("--invert", action="store_true",
                    help="invert polarity (use for light artwork on dark bg)")
    ap.add_argument("--no-autocrop", action="store_true",
                    help="keep input framing instead of cropping to content")
    ap.add_argument("--grid", type=float, default=0.005,
                    help="manufacturing grid in um (pixel must be a multiple)")
    a = ap.parse_args()

    try:
        W, H = (float(v) for v in a.size.lower().split("x"))
    except ValueError:
        sys.exit("--size must look like 350x100")
    layers = [int(v) for v in a.layers.split(",") if v.strip()]
    if abs(round(a.pixel / a.grid) * a.grid - a.pixel) > 1e-9:
        sys.exit(f"--pixel {a.pixel} is not a multiple of --grid {a.grid}")
    if a.max_width <= a.pixel * 2:
        sys.exit("--max-width must be well above --pixel")
    if a.hole ** 2 < a.min_area:
        sys.exit(f"--hole {a.hole} would punch holes smaller than "
                 f"--min-area {a.min_area}; increase --hole")
    out = a.output or os.path.splitext(os.path.basename(a.input))[0] + ".gds"

    print(f"[1/7] loading {a.input}")
    cov = to_mask_gray(load_input(a.input), a.invert)
    if not a.no_autocrop:
        cov = autocrop(cov)
    gw, gh = int(round(W / a.pixel)), int(round(H / a.pixel))
    print(f"[2/7] fitting into {gw} x {gh} pixels "
          f"({W:g} x {H:g} um @ {a.pixel:g} um)")
    bw = (fit_to_grid(cov, gw, gh) >= a.threshold).astype(np.uint8)

    print("[3/7] min-area cleanup + checkerboard fix")
    min_px = max(1, int(round(a.min_area / a.pixel ** 2)))
    bw = fill_small_holes(drop_small_islands(bw, min_px), min_px)
    bw = fix_checkerboard(bw)
    bw = fill_small_holes(drop_small_islands(bw, min_px), min_px)

    print(f"[4/7] wide-metal limiter (target <= {a.max_width:g} um)")
    bw, nh, mw = limit_width(bw, a.pixel, a.max_width, a.hole)
    bw = drop_small_islands(bw, min_px)   # relief holes can isolate slivers
    print(f"      holes punched: {nh}, max width now {mw:.2f} um")

    print("[5/7] building polygons")
    merged = bitmap_to_polys(bw, a.pixel)

    print(f"[6/7] writing {out} on layers {layers} (dt {a.datatype})")
    npoly = write_gds(merged, a.pixel, layers, a.datatype, a.cell, out)
    png = os.path.splitext(out)[0] + "_preview.png"
    preview(bw, a.pixel, layers, png, W, H)

    isl, hole, mw, cb = verify(bw, a.pixel, a.min_area, a.max_width)
    print(f"[7/7] verify: min island {isl:.2f} um^2, min hole {hole:.2f} um^2, "
          f"max width {mw:.2f} um, corner contacts {cb}")
    bad = []
    if isl < a.min_area:
        bad.append(f"island {isl:.2f} < --min-area {a.min_area:g} um^2")
    if 0 < hole < a.min_area:
        bad.append(f"hole {hole:.2f} < --min-area {a.min_area:g} um^2")
    if mw > a.max_width + 1e-9:
        bad.append(f"width {mw:.2f} > --max-width {a.max_width:g} um")
    if cb:
        bad.append(f"{cb} corner contacts remain")
    if bad:
        print("WARNING: " + "; ".join(bad), file=sys.stderr)

    print(f"done: {npoly} polygons/layer x {len(layers)} layers, "
          f"cell '{a.cell}'\npreview: {png}")


if __name__ == "__main__":
    main()
