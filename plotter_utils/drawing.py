import vpype

__all__ = [
    "PAPER_SIZE_GROUPS", "page_size_mm", "paper_size_table", "format_paper_sizes",
    "registration_ticks_document", "write_svg", "write_registration_ticks",
    "preview_svg", "generate_registration_ticks", "print_paper_sizes",
    "svg_page_size_mm", "page_size_label", "page_size_string", "registration_ticks_svg", "rotate_document", "bounding_box_document", "document_to_svg_text", "corner_tick_lines",
    "document_to_png",
]

# ==============================================================================
# CORE FUNCTIONS
# Pure: take paths / vpype objects, return values, never print or display.
# Safe to reuse from a GUI.
# ==============================================================================

# Reference sizes shown by the paper size guide: (group, size string, description).
# Standard names are built into vpype; "WIDTHxHEIGHT[unit]" strings are custom sizes.
PAPER_SIZE_GROUPS = [
    ("Standard sizes (built into vpype, case-insensitive)", [
        ("a1", "Standard A1 Blueprint"),
        ("a2", "A2 Art Print"),
        ("a3", "Medium Sketch"),
        ("a4", "A4 Document"),
        ("letter", "Standard Document"),
        ("legal", "Legal Document"),
        ("tabloid", "Tabloid/Ledger"),
        ("executive", "Smaller Notebook"),
    ]),
    ("Postcards", [
        ("4x6in", "Standard US Postcard"),
        ("5x7in", "Large US Postcard"),
        ("a6", "ISO Postcard - built-in name"),
    ]),
    ("Envelopes", [
        ("4.125x9.5in", "US #10 Business"),
        ("4.375x5.75in", "US A2 Invitation"),
        ("4.75x6.5in", "US A6 / Cards"),
        ("5.25x7.25in", "US A7 / Fits 5x7"),
        ("110x220mm", "ISO DL Pocket"),
        ("114x162mm", "ISO C6 Pocket"),
    ]),
]


def page_size_mm(paper_size):
    """
    Returns (width, height) in mm for a standard name ("a1") or a custom
    "WIDTHxHEIGHT[unit]" string ("24x36in"). Case-insensitive.
    """
    w, h = vpype.convert_page_size(paper_size.lower())
    mm = vpype.convert_length("1mm")
    return w / mm, h / mm


def svg_page_size_mm(path):
    """
    Returns the page (width, height) in mm that an SVG declares, from its root
    width/height (any CSS unit) or, failing that, its viewBox (user units = px).
    Returns None if it declares neither. Reads only the root tag, so it is fast on big files.
    """
    import xml.etree.ElementTree as ET
    for _, root in ET.iterparse(path, events=("start",)):
        break  # the first start event is the <svg> root
    mm = vpype.convert_length("1mm")

    def length(value):
        if not value or value.strip().endswith("%"):
            return None
        try:
            return vpype.convert_length(value.strip())
        except ValueError:
            return None

    w, h = length(root.get("width")), length(root.get("height"))
    if w is None or h is None:
        try:
            _, _, vw, vh = (float(v) for v in root.get("viewBox", "").replace(",", " ").split())
            w, h = vw, vh
        except ValueError:
            return None
    return w / mm, h / mm


def page_size_label(width_mm, height_mm):
    """
    A human-readable name for a size: the standard name if it matches one (either
    orientation, within 1 mm), else e.g. "500.0x700.0mm". For display only; to build
    geometry use page_size_string(), which keeps the exact orientation.
    """
    for name in ("a0", "a1", "a2", "a3", "a4", "a5", "a6", "letter", "legal", "tabloid", "executive"):
        sw, sh = page_size_mm(name)
        if (abs(sw - width_mm) < 1 and abs(sh - height_mm) < 1) or (abs(sw - height_mm) < 1 and abs(sh - width_mm) < 1):
            return name if abs(sw - width_mm) < 1 else f"{name} (landscape)"
    return f"{width_mm:.1f}x{height_mm:.1f}mm"


def page_size_string(width_mm, height_mm):
    """
    An exact vpype page-size string, e.g. "594.00x841.00mm".
    """
    return f"{width_mm:.2f}x{height_mm:.2f}mm"


def paper_size_table():
    """
    Returns the paper size guide as data: a list of
    {"group", "size", "description", "width_mm", "height_mm"} dicts.
    """
    rows = []
    for group, entries in PAPER_SIZE_GROUPS:
        for size, description in entries:
            w, h = page_size_mm(size)
            rows.append({"group": group, "size": size, "description": description,
                         "width_mm": w, "height_mm": h})
    return rows


def format_paper_sizes():
    """
    Renders paper_size_table() as a human-readable text guide.
    """
    rule = "=" * 80
    lines = [rule, "PLOTTER PAPER & CARD SIZES".center(80), rule]
    group = None
    for r in paper_size_table():
        if r["group"] != group:
            group = r["group"]
            lines += ["", group.upper(), "-" * 80]
        lines.append(
            f'"{r["size"]}"'.ljust(16)
            + f'{r["width_mm"]:6.1f} x {r["height_mm"]:6.1f} mm | '
            + f'{r["width_mm"] / 25.4:5.2f} x {r["height_mm"] / 25.4:5.2f} in   ({r["description"]})'
        )
    lines += ["", rule,
              'Custom sizes use "WIDTHxHEIGHT[unit]" with no spaces; units: in, cm, mm, px, pc, pt.',
              "To draw corner ticks on any size above:",
              '>> pu.generate_registration_ticks("a1", "2mm")',
              '>> pu.generate_registration_ticks("4x6in", "0.1in", filename="postcard_ticks.svg")',
              rule]
    return "\n".join(lines)


def corner_tick_lines(x0, y0, x1, y1, t):
    """
    The four diagonal registration ticks for a rectangle (px), each pointing inward
    from a corner by `t` on both axes. Returns a list of two-point lines.
    """
    return [
        [complex(x0, y0), complex(x0 + t, y0 + t)],  # Top-Left
        [complex(x1, y0), complex(x1 - t, y0 + t)],  # Top-Right
        [complex(x1, y1), complex(x1 - t, y1 - t)],  # Bottom-Right
        [complex(x0, y1), complex(x0 + t, y1 - t)],  # Bottom-Left
    ]


def registration_ticks_document(paper_size="a1", tick_length="2mm"):
    """
    Builds a vpype.Document with a diagonal registration mark pointing inward
    from each corner of the page. tick_length is the distance travelled inward
    on BOTH the X and Y axes, in any vpype unit ("2mm", "0.25in").
    """
    w, h = vpype.convert_page_size(paper_size.lower())
    t = vpype.convert_length(tick_length)

    lc = vpype.LineCollection()
    for line in corner_tick_lines(0, 0, w, h, t):
        lc.append(line)

    doc = vpype.Document(page_size=(w, h))
    doc.add(lc, layer_id=1)
    return doc


def registration_ticks_svg(paper_size="a1", tick_length="2mm"):
    """
    The registration ticks as SVG text, held in memory (nothing is written to disk).
    Feed it to read_document(io.StringIO(text)) to plot it like any other SVG.
    """
    return document_to_svg_text(registration_ticks_document(paper_size, tick_length))


def document_to_svg_text(document):
    """
    A vpype.Document as SVG text, in memory (nothing is written to disk).
    """
    import io
    buf = io.StringIO()
    vpype.write_svg(buf, document, page_size=document.page_size)
    return buf.getvalue()


def _sample_segments(starts, ends, spacing):
    """Points every `spacing` along each segment (complex arrays), ends included, and each
    point's distance from its segment's start."""
    import numpy as np
    d = np.abs(ends - starts)
    n = (d // spacing).astype(np.int64) + 1
    seg = np.repeat(np.arange(len(starts)), n)
    k = np.arange(int(n.sum())) - np.repeat(np.cumsum(n) - n, n)
    t = k / np.maximum(n - 1, 1)[seg]
    return starts[seg] + (ends - starts)[seg] * t, t * d[seg]


def _stamp(img, pts, color, radius):
    """Paints a disc of `radius` px at every point (complex, in pixels)."""
    import numpy as np
    h, w, _ = img.shape
    xi, yi = np.rint(pts.real).astype(np.int64), np.rint(pts.imag).astype(np.int64)
    flat = np.unique(yi * (w + 64) + xi)  # one stamp per pixel (+64 keeps off-page points apart)
    yi, xi = np.divmod(flat, w + 64)
    r = int(np.ceil(radius))
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx * dx + dy * dy <= radius * radius:
                x, y = xi + dx, yi + dy
                ok = (x >= 0) & (x < w) & (y >= 0) & (y < h)
                img[y[ok], x[ok]] = color


def _png_bytes(img):
    """An RGB uint8 array as PNG bytes (no imaging library needed)."""
    import struct
    import zlib

    import numpy as np
    h, w, _ = img.shape
    raw = np.concatenate([np.zeros((h, 1), np.uint8), img.reshape(h, w * 3)], axis=1).tobytes()

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def document_to_png(document, long_side_px=1600, pen_width_mm=0.4, boxes_mm=()):
    """
    A vpype.Document drawn as a PNG image (bytes): white paper, each layer in its color,
    later layers on top, the long side `long_side_px` pixels. Lines are drawn as wide as
    the layer's pen width (else pen_width_mm), at least 2 px across so they show; a path
    that starts and ends on one point is a dot. boxes_mm, (x, y, width, height) in mm,
    are drawn as grey dashed rectangles (the cards of a batch).

    Much lighter than SVG for a browser to show when a file has tens of thousands of paths.
    Needs only numpy, which vpype already uses.
    """
    import numpy as np
    w, h = document.page_size
    scale = long_side_px / max(w, h)
    img = np.full((max(1, round(h * scale)), max(1, round(w * scale)), 3), 255, np.uint8)
    mm = vpype.convert_length("1mm")
    for lid in sorted(document.layers):
        lc = document.layers[lid]
        lines = [line for line in lc if len(line)]
        if not lines:
            continue
        color = lc.property(vpype.METADATA_FIELD_COLOR)
        rgb = (color.red, color.green, color.blue) if color is not None else (0, 0, 0)
        pen = lc.property(vpype.METADATA_FIELD_PEN_WIDTH) or pen_width_mm * mm
        starts = np.concatenate([line[:-1] if len(line) > 1 else line for line in lines]) * scale
        ends = np.concatenate([line[1:] if len(line) > 1 else line for line in lines]) * scale
        pts, _ = _sample_segments(starts, ends, 0.7)
        _stamp(img, pts, rgb, max(1.0, float(pen) * scale / 2))
    for x, y, bw, bh in boxes_mm:
        c = np.array([x, x + bw, x + bw, x, x]) * mm * scale + 1j * np.array([y, y, y + bh, y + bh, y]) * mm * scale
        pts, dist = _sample_segments(c[:-1], c[1:], 1.0)
        _stamp(img, pts[(dist % 14) < 8], (136, 136, 136), 1.0)
    return _png_bytes(img)


def bounding_box_document(document, which="page"):
    """
    A new Document, same page size, holding one closed rectangle:
      which="page"  the page edge, i.e. where the paper goes
      which="art"   the smallest box around all the drawn paths
    Raises ValueError for an unknown choice or an empty drawing (for "art").
    """
    w, h = document.page_size
    if which == "page":
        x0, y0, x1, y1 = 0, 0, w, h
    elif which == "art":
        bounds = document.bounds()
        if bounds is None:
            raise ValueError("The drawing is empty, so it has no bounds")
        x0, y0, x1, y1 = (float(v) for v in bounds)
    else:
        raise ValueError("which must be 'page' or 'art'")
    lc = vpype.LineCollection()
    lc.append([complex(x0, y0), complex(x1, y0), complex(x1, y1), complex(x0, y1), complex(x0, y0)])
    out = vpype.Document(page_size=(w, h))
    out.add(lc, layer_id=1)
    return out


def rotate_document(document, degrees=90):
    """
    Returns a rotated copy of a vpype.Document, clockwise as you look at the page
    (90 turns a landscape page into portrait, with the old top edge on the right).
    The page size is swapped for quarter turns and the drawing is moved so it still
    fills the page, so this is the same as turning the paper. Only multiples of 90
    are allowed; the input is not modified.
    """
    import copy
    import math

    degrees = degrees % 360
    if degrees % 90:
        raise ValueError("Rotation must be a multiple of 90 degrees")
    out = copy.deepcopy(document)  # clone() would drop the paths
    if degrees == 0:
        return out
    w, h = document.page_size
    out.rotate(math.radians(degrees))  # about the page corner, z -> z * e^(i*angle)
    shift = {90: (h, 0), 180: (w, h), 270: (0, w)}[degrees]
    out.translate(*shift)
    out.page_size = (h, w) if degrees in (90, 270) else (w, h)
    return out


def write_svg(document, filename):
    """
    Writes a vpype.Document to an SVG file at its page size. Returns filename.
    """
    with open(filename, "w") as f:
        vpype.write_svg(f, document, page_size=document.page_size)
    return filename


def write_registration_ticks(paper_size="a1", tick_length="2mm", filename="registration_ticks.svg"):
    """
    Writes corner registration ticks to an SVG file. Returns filename.
    """
    return write_svg(registration_ticks_document(paper_size, tick_length), filename)


# ==============================================================================
# NOTEBOOK WRAPPERS
# Thin layers that print / display. Not for use from a GUI.
# ==============================================================================

def preview_svg(filename):
    """
    Renders an SVG file directly inside the Jupyter Notebook.
    """
    from IPython.display import SVG, display
    display(SVG(filename))


def generate_registration_ticks(paper_size="a1", tick_length="2mm", filename="registration_ticks.svg"):
    """
    Notebook wrapper for write_registration_ticks that reports what it saved.
    """
    write_registration_ticks(paper_size, tick_length, filename)
    print(f"Saved '{filename}' at size {paper_size} with {tick_length} diagonal corner ticks.")


def print_paper_sizes():
    print(format_paper_sizes())
