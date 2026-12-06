import os
import re
from dataclasses import dataclass

import vpype

from .config import DEFAULT_PENS

__all__ = ["LayerInfo", "LayerSummary", "match_pen", "split_layers", "read_document", "layer_summaries", "extract_layer"]


@dataclass
class LayerInfo:
    index: int
    name: str
    pen: str
    hex_color: str
    filename: str


@dataclass
class LayerSummary:
    id: int            # vpype layer id (what extract_layer takes)
    name: str
    pen: str
    hex_color: str
    paths: int


def _describe(layer, lid, pens):
    """(name, pen, hex_color) for one vpype layer."""
    color = layer.property(vpype.METADATA_FIELD_COLOR) if layer.property_exists(vpype.METADATA_FIELD_COLOR) else None
    name = layer.property(vpype.METADATA_FIELD_NAME) if layer.property_exists(vpype.METADATA_FIELD_NAME) else f"layer{lid}"
    rgb = _rgb(color)
    return name, match_pen(rgb, pens, name if layer.property_exists(vpype.METADATA_FIELD_NAME) else None), \
        "#%02x%02x%02x" % rgb if rgb else ""


def layer_summaries(document, pens=None):
    """
    Describes each non-empty layer of a vpype.Document, in layer-id order, as
    LayerSummary(id, name, pen, hex_color, paths). Used for layer pickers.
    """
    out = []
    for lid in sorted(document.layers):
        layer = document.layers[lid]
        if not layer.is_empty():
            name, pen, hex_color = _describe(layer, lid, pens)
            out.append(LayerSummary(lid, name, pen, hex_color, len(layer)))
    return out


def extract_layer(document, layer_id):
    """
    Returns a new Document holding only one layer of `document` (same page size,
    same layer id and metadata). Raises KeyError if the layer is missing or empty.
    """
    layer = document.layers.get(layer_id)
    if layer is None or layer.is_empty():
        raise KeyError(layer_id)
    single = vpype.Document(page_size=document.page_size)
    single.add(layer, layer_id=layer_id, with_metadata=True)
    return single


_INKSCAPE_LABEL = "{http://www.inkscape.org/namespaces/inkscape}label"
_SHAPES = {"path", "line", "polyline", "polygon", "rect", "circle", "ellipse", "use", "text"}


def _number_layers_in_order(text):
    """
    The SVG text with every top-level group labelled with its place in the file (1, 2, 3…),
    and the original labels in that order. vpype numbers a layer by the digits in its label,
    so "Pen 6: Grey (0.3 mm)" twice in one file would become one layer, out of file order.
    Returns (None, None) if the text is not XML that this can handle.
    """
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None, None
    local = lambda el: el.tag.rpartition("}")[2] if isinstance(el.tag, str) else ""
    # shapes outside any group go to layer 1, so the groups start after it
    first = 2 if any(local(el) in _SHAPES for el in root) else 1
    labels = []
    for el in root:
        if local(el) == "g":
            labels.append(el.get(_INKSCAPE_LABEL))
            el.set(_INKSCAPE_LABEL, str(first + len(labels) - 1))
    return ET.tostring(root, encoding="unicode"), (first, labels)


def read_document(svg_filepath):
    """
    Reads an SVG into a vpype.Document, curves flattened and transforms applied. Each
    top-level group (an Inkscape layer) is its own layer, numbered 1, 2, 3… in the order the
    file lists them, and keeps its label as its name. So two groups with the same label (the
    same pen used twice, in separate runs) stay separate, and layers plot in file order.
    Shapes outside any group are layer 1. Accepts a path or a text stream.
    """
    import io
    q = vpype.convert_length("0.1mm")
    if hasattr(svg_filepath, "read"):
        text = svg_filepath.read()
    else:
        with open(svg_filepath, encoding="utf-8") as f:
            text = f.read()
    numbered, found = _number_layers_in_order(text)
    if numbered is None:
        return vpype.read_multilayer_svg(io.StringIO(text), quantization=q)
    doc = vpype.read_multilayer_svg(io.StringIO(numbered), quantization=q)
    first, labels = found
    for k, label in enumerate(labels):
        layer = doc.layers.get(first + k)
        if layer is not None:
            if label is None:
                layer.metadata.pop(vpype.METADATA_FIELD_NAME, None)
            else:
                layer.set_property(vpype.METADATA_FIELD_NAME, label)
    if not hasattr(svg_filepath, "read"):  # as vpype records it when given the path itself
        import pathlib
        source = pathlib.Path(svg_filepath).absolute()
        doc.set_property(vpype.METADATA_FIELD_SOURCE, source)
        doc.add_to_sources(source)
    return doc


def _rgb(color):
    if color is None:
        return None
    if hasattr(color, "red"):
        return color.red, color.green, color.blue
    return vpype.Color(color).red, vpype.Color(color).green, vpype.Color(color).blue


def _hue_chroma_light(rgb):
    """(hue in degrees, chroma 0-255, lightness 0-255) of an (R, G, B) tuple."""
    import colorsys
    r, g, b = (v / 255 for v in rgb)
    h, l, _ = colorsys.rgb_to_hls(r, g, b)
    return h * 360, (max(r, g, b) - min(r, g, b)) * 255, l * 255


NEUTRAL_CHROMA = 40  # below this a color counts as black, grey or white


def _by_color(rgb, pens):
    """The pen whose color is closest: by hue for a colored ink (a dark blue is still blue,
    not grey), by lightness for a neutral one."""
    hue, chroma, light = _hue_chroma_light(rgb)
    neutral = chroma < NEUTRAL_CHROMA
    same_kind = [n for n in pens if (_hue_chroma_light(pens[n])[1] < NEUTRAL_CHROMA) == neutral] or list(pens)

    def distance(n):
        h, c, l = _hue_chroma_light(pens[n])
        if neutral or c < NEUTRAL_CHROMA:
            return abs(l - light) + (0 if neutral else 1000)
        dh = abs(h - hue) % 360
        return min(dh, 360 - dh) * 4 + abs(l - light) * 0.5
    return min(same_kind, key=distance)


def _by_name(name, pens):
    """Pens named as a word in a layer label ("Pen 3: Blue (0.5 mm)" -> Blue); grey = gray."""
    text = re.sub(r"\bgray\b", "grey", (name or "").lower())
    return [n for n in pens if re.search(r"\b" + re.escape(re.sub(r"\bgray\b", "grey", n.lower())) + r"\b", text)]


def match_pen(rgb, pens=None, name=None):
    """
    The pen for a layer: one named in its label, if the label names exactly one of your pens
    (or several, then the closest in color); otherwise the closest by color, comparing hue
    for colored inks and lightness for black and grey. "Unassigned" with neither.
    """
    pens = DEFAULT_PENS if pens is None else pens
    named = _by_name(name, pens)
    if len(named) == 1 or (named and rgb is None):
        return named[0]
    if rgb is None:
        return "Unassigned"
    return _by_color(rgb, {n: pens[n] for n in named} if named else pens)


def _clean(text):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(text)).strip("_") or "layer"


def split_layers(svg_filepath, output_dir="layerfile", pens=None, group_by_pen=False, rotate=0):
    """
    Splits a multi-layer SVG into one SVG per layer in output_dir, preserving the
    page size, and returns a list of LayerInfo (one per non-empty layer).

    With group_by_pen=True, layers that match the same pen are merged into one
    layer/file, so each pen is loaded once and the paths can be optimized together.
    Groups keep the order in which each pen first appears.

    rotate turns the artwork by 0/90/180/270 degrees clockwise (page size included)
    before splitting, so the layer files, registration marks and plots all follow.
    """
    os.makedirs(output_dir, exist_ok=True)
    doc = read_document(svg_filepath)
    if rotate:
        from .drawing import rotate_document
        doc = rotate_document(doc, rotate)

    # (name, pen, hex, LineCollection) per non-empty layer, in layer order
    found = []
    for lid in sorted(doc.layers):
        layer = doc.layers[lid]
        if layer.is_empty():
            continue
        name, pen, hex_color = _describe(layer, lid, pens)
        found.append([name, pen, hex_color, layer])

    if group_by_pen:
        grouped = {}
        for name, pen, hex_color, layer in found:
            if pen in grouped:
                grouped[pen][0] += f", {name}"
                grouped[pen][3] = _merged(grouped[pen][3], layer)
            else:
                grouped[pen] = [name, pen, hex_color, layer]
        found = list(grouped.values())

    layers = []
    for index, (name, pen, hex_color, layer) in enumerate(found):
        single = vpype.Document(page_size=doc.page_size)
        single.add(layer, layer_id=1, with_metadata=True)
        filename = os.path.join(output_dir, f"{index:02d}_{pen}_{_clean(name)[:40]}_{hex_color.lstrip('#')}.svg")
        with open(filename, "w") as f:
            vpype.write_svg(f, single, page_size=single.page_size)
        layers.append(LayerInfo(index, name, pen, hex_color, filename))
    return layers


def _merged(a, b):
    out = vpype.LineCollection(a)  # clone() would drop the lines, so copy via the constructor
    out.extend(b)
    return out
