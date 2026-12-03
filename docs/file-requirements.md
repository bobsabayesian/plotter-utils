# File requirements: downloads and SVGs

What `plotter-utils` expects of a file, and what it does when a file doesn't meet that.
Each rule says where it comes from:

- **[ours]** is in this library's code and was read when this was written.
- **[vpype]** is how the vpype SVG reader behaves. We hand the file to vpype, and I have
  **not** run vpype on real files in this setup, so treat these as strong expectations,
  not guarantees. If one proves wrong, fix it here.

---

## 1. Downloaded files: `download_file(url, folder_name=".", file_name=None, timeout=30)`

[ours] `plotter_utils/fetch.py`

| Topic | Rule |
|---|---|
| URL | `http://` or `https://` only. Anything else (`file://`, `ftp://`) raises `ValueError`. Redirects are followed. |
| Destination | `folder_name` is created if missing (nested folders are fine). Default is the current folder. |
| Name | `file_name` if given. Otherwise the last part of the URL **path**, URL-decoded (`card%20one.svg` is saved as `card one.svg`). The query string (`?id=3`) is not part of the name. If the path ends in `/` or has no name, the file is called `downloaded_file`. |
| Overwriting | An existing file of the same name is replaced, but only after the new download completes. |
| Atomic write | Data goes to `<name>.part` and is renamed when finished. A failed or interrupted download leaves no half-written file and doesn't touch an existing good one. |
| Timeout | `timeout` seconds (default 30) applies to the connection and to each wait for data. It is not a limit on total download time. |
| Return value | The absolute path of the saved file. It also prints `Downloading to: ...`. |
| Errors | Network and HTTP errors (`URLError`, `HTTPError`, `TimeoutError`) propagate unchanged. A 404 raises. |

**What it does not check**
- **It doesn't check that the file is an SVG** or even what type it is. A web page, an error page served with status 200 or a login page is saved as is.
- **It has no size limit.** Only download from sources you trust.
- **It doesn't name by content type.** Because the name comes from the URL, a link like `https://host/download?id=3` is saved as `download`, with **no `.svg`**.

**This matters:** the tablet page decides what a file is by its **extension**. A name ending in `.svg` is read as artwork. Anything else is treated as raw G-code and sent line by line. If a download has no `.svg` extension, pass the name yourself:

```python
path = pu.download_file(url, "downloads", file_name="card.svg")
remote.set_file(path)
```

**Trust.** A downloaded SVG or G-code file will move your plotter. Open an unfamiliar file and look at the preview before plotting. For raw G-code, read it first: the library sends it as written, apart from stripping comments.

---

## 2. What we expect of an SVG

### 2.1 Page size

[ours] `svg_page_size_mm` reads the **root `<svg>` tag only**:

1. `width` and `height` in any CSS unit (`mm`, `cm`, `in`, `pt`, `px`). Unitless numbers are pixels, at 96 px per inch.
2. If either is missing, or given in `%`, the `viewBox` width and height are used, as pixels.
3. If neither works the file **declares no size**. The tablet page then uses `profile.paper_size`. The job runner raises *"The SVG declares no page size; pass paper_size"*.

Recommendation: set `width` and `height` in real units (for example `width="610mm"`), and keep the `viewBox` in proportion. Illustrator exports often give only a `viewBox`, in which case 1 unit is read as 1/96 inch.

Landscape and portrait are respected. Rotation by 90 degrees swaps the page size.

### 2.2 Layers

[vpype] Each **top-level group** (`<g>` directly under `<svg>`) is a layer. Its `id` or `inkscape:label` gives the layer's name. Paths that sit outside any group form a single layer.

- **One layer per pen** is the intended structure. Layers whose colours match the same pen can be merged (`group_by_pen`), and batch mode always merges by pen.
- **Empty layers are ignored.** [ours]
- **Layer order is the plotting order.** [ours] The layer picker lists layers in id order. "All" plots them in that order.
- **Hidden layers.** An element hidden with `display:none` (an Illustrator "hidden layer" export looks like `<g id="blue" class="cls-2">` plus `.cls-2{display:none}` in the style block) is expected to be **skipped** [vpype]. If a layer is missing from the picker, `grep -c 'display:none' file.svg` is the first thing to check.
- **Nested groups** below the top level are flattened into their top-level layer.

### 2.3 What gets drawn

[vpype] Only **geometry** is drawn: paths, lines, polylines, polygons, rectangles, circles and ellipses. Curves are flattened to line segments with a 0.1 mm tolerance [ours], and transforms (`translate`, `rotate`, `matrix`, and so on) are applied.

| In the SVG | Result |
|---|---|
| Strokes | Drawn as a single centre line. **Stroke width is ignored**: the pen's own width applies. |
| Fills | **Not filled or hatched.** A filled shape is drawn as its outline only. For a shaded look, hatch it first (for example with a vpype hatch step). |
| `<text>` | Expect it to be **ignored**. Convert text to outlines before saving. |
| `<image>`, filters, gradients, masks, clip paths | Not drawn. Expect clipping to be ignored, so flatten it before exporting. |
| Many separate or tiny paths | Kept as they are, unless `optimize` runs. It joins strokes whose ends meet (`linemerge`), reorders them to cut pen travel (`linesort`), starts closed paths at the nearest point (`reloop`) and simplifies (`linesimplify`). |

### 2.4 Pens and colours

[ours] Each layer's colour is matched to the **nearest pen** by distance in RGB, among `profile.pens` (defaults: Cyan, Magenta, Yellow, Black, Red, Blue, Green). A layer with no colour is **"Unassigned"**.

[vpype] Which colour vpype reports for a layer depends on how the SVG stores it (stroke on the paths or the group, or a CSS class). Colours defined only through a CSS class (`.cls-1{stroke:#1a1a1a}`) are the least predictable. If every layer comes up as the same pen, the layer names are right but the colour isn't being read: put the stroke colour in an attribute or inline `style` on the layer's group, or name the layers after the pens.

### 2.5 Geometry limits

- [ours] Every point must fall **inside `profile.bed_size_mm`** (with a 0.001 mm tolerance) once the page is placed with its top-left corner at zero. Anything outside raises *"Point (...) is outside the bed"* before any motion. Check `bed_size_mm` against the A1 hardware, which hasn't been verified yet.
- [ours] The drawing is placed by its **page**, not its artwork: the page's top-left is machine zero. Empty space inside the page is part of the sheet. To draw only the art bounds, crop the page to the artwork.
- [ours] `invert_y` flips Y if drawings come out mirrored.
- [ours] Rotation must be 0, 90, 180 or 270 degrees clockwise.

### 2.6 Batches (several SVGs on one sheet)

[ours] Each SVG is a **card**, placed left to right, then top to bottom, on a sheet of `sheet_mm` (default `bed_size_mm`) with `gap_mm` between cards and `margin_mm` around the edge.

- A card's size is its **page** size, so each file should declare one (section 2.1).
- A card that doesn't fit raises a `ValueError` that names the card.
- Fit is checked with 0.01 mm tolerance, so an exact fit isn't pushed to a new row by rounding noise.
- Layers are merged **by pen** across cards, so each pen is loaded once.

### 2.7 A good SVG, in one checklist

1. `width`/`height` in real units on the root `<svg>`, matching the paper.
2. One top-level group per pen, named or coloured after the pen.
3. All layers **visible** (no `display:none`).
4. Text converted to outlines. Strokes for anything you want drawn, because fills are not drawn.
5. Nothing outside the page or the bed.
6. Saved as plain SVG (Illustrator: *Presentation Attributes* or *Inline Style* for the styling option avoids CSS classes).

---

## 3. Raw G-code files

[ours] `read_gcode` strips `;` and `( )` comments and blank lines. The remaining lines are sent as written. Expected dialect: GRBL, millimetres (`G21`) and absolute (`G90`). Pen up and down are Z moves (`G00 Z0` and `G00 Z6` by default). A file containing `M3` or `M4` is treated as a **laser job**, and the agent's dead-man switch applies to it (see the README).

The tablet page treats any file that does **not** end in `.svg` as G-code.
