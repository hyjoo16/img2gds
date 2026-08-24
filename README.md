# img2gds — image to chip-logo GDS converter

Converts a PNG/JPG/BMP/SVG image into a DRC-safe GDSII logo cell for chip
tapeout. All geometry is generated as a union of square "pixels" of size
`--pixel`, so **min width and min space are guaranteed by construction**.

Workflow: prepare PNG -> convert -> check preview -> import into your layout
editor.

> **Every numeric default in this tool is a neutral placeholder.** The real
> width/space/area/wide-metal values and the GDS layer numbers for your
> metals live in your foundry's design-rule manual and layer map, which are
> under NDA. Look them up there and pass them on the command line. Nothing
> in this repository is derived from a specific PDK.

---

## 1. Install

Windows / Mac / Linux, Python >= 3.8. No admin rights needed.

```bash
pip install -r requirements.txt
```

- PNG/JPG/BMP input needs nothing else.
- SVG input additionally uses `cairosvg` (included in requirements).
- PowerPoint slides: export the slide as PNG first
  (File > Save As > PNG) and pass the PNG. This also avoids any font
  substitution issues.

## 2. Prepare your PNG (do this first!)

**Crop the PNG tightly to the logo content — no empty margins.** The
artwork is scaled to fill the `--size` box while keeping its aspect ratio,
so any white/transparent border around the logo becomes wasted area and
shrinks the actual logo on silicon.

Checklist before converting:

1. **Crop to content.** In PowerPoint, select only the logo elements and use
   right-click > "Save as Picture", or crop the exported PNG in any image
   editor so the logo touches all four edges. (The tool also auto-crops as a
   safety net, but a clean source is more predictable.)
2. **Match the aspect ratio of `--size`.** For a 350x100 um target, lay the
   artwork out at ~3.5:1. A square logo in a 3.5:1 box gets letterboxed and
   only fills 100x100 um in the middle.
3. **Resolution**: long side >= 1000–2000 px.
4. **Line weight**: thinnest line >= 2x the pixel size at final scale, or
   thin strokes may break up.
5. **Polarity**: dark artwork on white/transparent background is
   auto-detected; light-on-dark needs `--invert`.
6. **PNG over JPG** — JPG compression noise dirties the edges.

## 3. Convert

```bash
python img2gds.py my_logo.png

# with options — substitute values and layer numbers from your own PDK
python img2gds.py my_logo.png -o logo.gds --size 350x100 --pixel 0.5 \
    --layers 10,12,14,16,18 --cell MY_LOGO
```

Two files are produced:

- `logo.gds` — the GDS cell
- `logo_preview.png` — **always inspect this before tapeout!**

The last line of output re-measures the finished geometry and reports the
rules it actually meets, so the guarantees below are checked rather than
assumed:

```
[7/7] verify: min island 5.00 um^2, min hole 4.00 um^2, max width 9.00 um, corner contacts 0
```

Anything out of spec is printed as a `WARNING` on stderr.

## 4. All options

| Option | Default | Description |
|---|---|---|
| `--size WxH` | 350x100 | overall size in um |
| `--pixel` | 0.5 | pixel size in um = **min width = min space**; set >= the tightest rule among the layers you use |
| `--layers` | 10,12,14,16,18 | GDS layer numbers — **replace with the metal drawing layers from your PDK layer map**; identical geometry is written on every layer |
| `--datatype` | 0 | GDS datatype |
| `--cell` | LOGO | cell name |
| `--max-width` | 9.0 | upper bound on local metal width (um); set just below your fab's wide-metal threshold; relief holes are punched automatically where exceeded |
| `--hole` | 2.0 | relief hole size (um); must satisfy `hole^2 >= --min-area` |
| `--min-area` | 1.0 | islands/holes smaller than this are removed (um^2) |
| `--threshold` | 0.5 | pixel ON coverage threshold; lower = bolder, higher = thinner |
| `--invert` | off | invert polarity |
| `--no-autocrop` | off | keep original framing instead of cropping to content |
| `--grid` | 0.005 | manufacturing grid (um); pixel must be a multiple of this |

## 5. DRC checklist

Fill each item in from your own design-rule manual — the defaults are only
starting points and are not tied to any particular process.

1. **`--pixel` >= max(min width, min space)** across all layers you include.
   Thick top-metal layers usually have the loosest rules, so including them
   forces a larger pixel; restricting `--layers` to lower metals lets you go
   finer and keeps more detail.
2. **`--max-width`**: many decks have a rule of the form "min space becomes
   S when line width exceeds W". Set `--max-width` below that W and no metal
   wide enough to trigger the rule exists at all. If hundreds of relief holes
   appear and the artwork looks hatched, raise `--max-width` as far as the
   rule allows.
3. **`--min-area`**: set at or above the metal min-area rule for your layers.
4. **`--grid`**: set to your manufacturing grid, and keep `--pixel` an exact
   multiple of it (the tool enforces this).
5. **A final run of the fab DRC deck is mandatory.** The tool structurally
   satisfies the common rules (width / space / area / grid / wide-metal /
   corner contact) but cannot guarantee process-specific rules.

## 6. Import into a layout editor

In Cadence Virtuoso:

1. In the CIW (main Virtuoso window), select **File > Import > Stream**.
2. **Stream File**: browse to the generated `logo.gds`.
3. **Library**: select the library you want the logo cell to go into
   (create one first via File > New > Library if needed, attached to your
   technology library).
4. Set **Layer Map / Technology** according to your PDK. Because `--layers`
   takes raw GDS layer numbers, they must match the metal drawing layers in
   your layer map, or supply an explicit map file.
5. Run the import. The cell (name given by `--cell`, layout view) appears
   in the chosen library.
6. Open it, confirm the metal layers look right, then instantiate the cell
   in your top-level layout and place it.

Placement tips:

- Cover the logo area with the **dummy/fill blockage layers** so metal fill
  does not invade the artwork.
- The logo is floating metal (no vias); waive floating-metal warnings if
  the DRC/LVS deck reports them.
- Guaranteed by the tool: every vertex on-grid, < 200 vertices per polygon,
  no diagonal corner-touching (checkerboard) pixels, no metal wider than
  `--max-width`, min island/hole area respected.

## 7. Examples

```bash
# ring mark only, 100x100, single layer
python img2gds.py ring.png --size 100x100 --pixel 0.5 --layers 10 --cell RING

# lower metals only, finer pixel and a tighter width cap
python img2gds.py emblem.png --size 80x80 --pixel 0.25 --layers 10,12 \
    --max-width 4 --cell EMBLEM

# light logo on dark background, bolder
python img2gds.py dark_logo.png --invert --threshold 0.4 --size 200x80
```

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| "input appears empty" | try `--invert`, or check the file actually has content |
| logo looks small inside the box | crop the source PNG to content and match the `--size` aspect ratio (Section 2) |
| thin lines break up | `--threshold 0.4`, or thicken lines in the source |
| result too bold / too thin | adjust `--threshold` (0.4 bolder, 0.6 thinner) |
| too many relief holes | raise `--max-width` as far as the fab rule allows |
| "width limiter did not converge" | raise `--hole` or `--max-width` |
| slide fonts look wrong | export the slide as PNG from PowerPoint and use the PNG |
| Stream import errors | check the layer map for your PDK and that `--layers` matches the metal drawing layers |

## License

MIT — see [LICENSE](LICENSE).
