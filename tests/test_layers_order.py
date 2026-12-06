import io

import vpype as vp

import plotter_utils as pu
from plotter_utils.layers import layer_summaries, match_pen

NS = 'xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape"'


def _group(label, color, y):
    lab = f' inkscape:label="{label}"' if label else ""
    return (f'<g inkscape:groupmode="layer"{lab}><path d="M10 {y} L90 {y}" stroke="{color}" fill="none"/></g>')


def test_groups_stay_separate_and_in_file_order(tmp_path):
    svg = (f'<svg {NS} width="100mm" height="100mm" viewBox="0 0 100 100">'
           + _group("Pen 6: Grey Micron (0.3 mm)", "#808080", 10)
           + _group("Pen 5: Black (0.8 mm)", "#000000", 20)
           + _group("Pen 6: Grey Micron (0.3 mm)", "#808080", 30)
           + _group(None, "#ff0000", 40) + "</svg>")
    path = tmp_path / "runs.svg"
    path.write_text(svg)
    for src in (str(path), io.StringIO(svg)):
        doc = pu.read_document(src)
        summary = layer_summaries(doc)
        assert [l.id for l in summary] == [1, 2, 3, 4]  # vpype alone: 603 (merged twice) and 50
        assert [l.name for l in summary] == ["Pen 6: Grey Micron (0.3 mm)", "Pen 5: Black (0.8 mm)",
                                             "Pen 6: Grey Micron (0.3 mm)", "layer4"]
        assert [l.pen for l in summary] == ["Grey", "Black", "Grey", "Red"]
    assert pu.read_document(str(path)).property(vp.METADATA_FIELD_SOURCE) == path


def test_shapes_outside_groups_are_layer_1(tmp_path):
    svg = (f'<svg {NS} width="100mm" height="100mm" viewBox="0 0 100 100">'
           '<path d="M0 5 L50 5" stroke="#000"/>' + _group("Layer 1", "#0000ff", 10) + "</svg>")
    doc = pu.read_document(io.StringIO(svg))
    assert sorted(doc.layers) == [1, 2] and len(doc.layers[1]) == 1 and len(doc.layers[2]) == 1


def test_pen_from_the_label_then_by_hue():
    assert match_pen((0x80, 0x80, 0x40), name="Pen 4: Green Fineliner (0.7 mm)") == "Green"
    assert match_pen((0x80, 0x80, 0x80), name="Gray marker") == "Grey"  # either spelling
    assert match_pen(None, name="Blue pen") == "Blue" and match_pen(None) == "Unassigned"
    assert match_pen((0x1f, 0x4f, 0xa3)) == "Blue"  # a dark blue is blue, not grey
    assert match_pen((0x1e, 0x1c, 0x1e)) == "Black" and match_pen((160, 160, 160)) == "Grey"
    assert match_pen((0x80, 0x80, 0x80), {"Black": (0, 0, 0), "Red": (255, 0, 0)}) == "Black"
    # a label naming two of your pens: the closer color wins
    assert match_pen((250, 10, 10), name="Red over Black") == "Red"
