import struct
import urllib.error
import urllib.request
import zlib

import numpy as np
import pytest
import vpype as vp

import plotter_utils as pu

from test_parts import _dashes
from test_pipeline import art, remote  # noqa: F401  (fixtures)


def _decode(png):
    """(height, width, 3) array from the PNGs document_to_png writes (8-bit RGB, filter 0)."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", png[16:24])
    i, idat = 8, b""
    while i < len(png):
        n, tag = struct.unpack(">I", png[i:i + 4])[0], png[i + 4:i + 8]
        if tag == b"IDAT":
            idat += png[i + 8:i + 8 + n]
        i += 12 + n
    rows = np.frombuffer(zlib.decompress(idat), np.uint8).reshape(h, 1 + w * 3)
    assert not rows[:, 0].any()
    return rows[:, 1:].reshape(h, w, 3)


def _doc(lines_mm, color="#ff0000", size_mm=(200, 100)):
    mm = vp.convert_length("1mm")
    doc = vp.Document(page_size=(size_mm[0] * mm, size_mm[1] * mm))
    lc = vp.LineCollection()
    for pts in lines_mm:
        lc.append([complex(x * mm, y * mm) for x, y in pts])
    lc.set_property(vp.METADATA_FIELD_COLOR, vp.Color(color))
    doc.add(lc, layer_id=1, with_metadata=True)
    return doc


def test_png_draws_lines_and_dots_in_the_layer_color():
    # a line along y=50 mm, and a dot (a zero-length dab, as a stipple file optimizes to)
    img = _decode(pu.document_to_png(_doc([[(20, 50), (180, 50)], [(100, 20), (100, 20)]]), long_side_px=400))
    assert img.shape == (200, 400, 3)  # 2 px per mm
    assert (img[100, 40:360] == (255, 0, 0)).all()  # the line, end to end
    assert (img[40, 200] == (255, 0, 0)).all()  # the dot
    assert (img[150, 200] == 255).all() and (img[100, 10] == 255).all()  # paper elsewhere


def test_png_draws_dashed_card_boxes():
    img = _decode(pu.document_to_png(_doc([]), long_side_px=400, boxes_mm=[(10, 10, 50, 50)]))
    edge = img[20, 20:120, 0]
    assert (edge == 136).any() and (edge == 255).any()  # grey with gaps


def test_remote_serves_cached_png_previews(remote, tmp_path):
    path = tmp_path / "dashes.svg"
    with open(path, "w") as f:
        vp.write_svg(f, _dashes(300, layers=(1, 2)), page_size=vp.convert_page_size("a4"))
    remote.set_file(str(path))

    def get(query):
        url = f"http://127.0.0.1:{remote.port}/api/preview.png?{query}"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"X-Token": remote.token})) as r:
            assert r.headers["Content-Type"] == "image/png"
            return r.read()

    whole, one = get("layer=all"), get("layer=1")
    assert whole != one and _decode(whole).shape[0] == 1600  # A4 is portrait: the long side is the height
    assert remote.preview_png(1) is remote.preview_png(1)  # drawn once
    remote.call("/api/max_paths", {"n": 100})
    first, last = get("layer=1&part=0"), get("layer=1&part=2")
    assert first != last != one
    for bad in ("layer=1&part=3", "layer=2&part=0", "layer=7"):
        with pytest.raises(urllib.error.HTTPError):
            get(bad)

    remote.call("/api/rotate", {"degrees": 90})
    assert _decode(get("layer=all")).shape[1] == 1600  # now landscape

    with open(path, "w") as f:  # new content at the same path is read again
        vp.write_svg(f, _dashes(5), page_size=vp.convert_page_size("a4"))
    remote.set_file(str(path))
    assert get("layer=all") != whole and [l.paths for l in remote.layers] == [5]
