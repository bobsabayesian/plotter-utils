import pytest
import vpype as vp

import plotter_utils as pu
from plotter_utils.gcode import PEN_MOVE_S

from test_pipeline import art, remote  # noqa: F401  (fixtures)


def _dashes(n, layers=(1,), color="#000000"):
    """A doc of n short separate dashes per layer, far enough apart that linemerge keeps them."""
    doc = vp.Document(page_size=vp.convert_page_size("a4"))
    for lid in layers:
        lc = vp.LineCollection()
        for k in range(n):
            x, y = 20 + (k % 20) * 30, 20 + (k // 20) * 30 + lid * 3
            lc.append([complex(x, y), complex(x + 10, y)])
        lc.set_property(vp.METADATA_FIELD_COLOR, vp.Color(color))
        lc.set_property(vp.METADATA_FIELD_NAME, f"dashes{lid}")
        doc.add(lc, layer_id=lid, with_metadata=True)
    return doc


def test_split_into_equal_parts_keeping_order_and_layers():
    doc = _dashes(6, layers=(1, 2))  # 12 paths
    parts = pu.split_into_parts(doc, 5)
    assert [sum(len(l) for l in p.layers.values()) for p in parts] == [4, 4, 4]
    assert sorted(parts[1].layers) == [1, 2]  # the middle part spans both layers
    assert parts[1].layers[2].property(vp.METADATA_FIELD_NAME) == "dashes2"
    flat = [line for p in parts for lid in sorted(p.layers) for line in p.layers[lid]]
    orig = [line for lid in sorted(doc.layers) for line in doc.layers[lid]]
    assert all((a == b).all() for a, b in zip(flat, orig)) and len(flat) == len(orig)
    assert pu.split_into_parts(doc, None) == [doc] and pu.split_into_parts(doc, 12) == [doc]


def test_estimate_counts_pen_lifts():
    doc = _dashes(10)
    plain = pu.estimate_plot(doc, pu.MachineProfile())
    settled = pu.estimate_plot(doc, pu.MachineProfile(pen_settle_s=0.5))
    assert plain["paths"] == 10 and plain["lift_s"] == pytest.approx(10 * 2 * PEN_MOVE_S)
    assert settled["seconds"] - plain["seconds"] == pytest.approx(10 * 2 * 0.5)


def _settled(remote):
    """The state once the background job has worked out the parts."""
    remote._plot_parts()
    return remote.call("/api/state")[1]


def test_state_never_waits_for_the_parts(remote, tmp_path):
    import threading
    path = tmp_path / "dashes.svg"
    with open(path, "w") as f:
        vp.write_svg(f, _dashes(300), page_size=vp.convert_page_size("a4"))
    remote.set_file(str(path))
    remote.profile.max_paths_per_part = 100
    with remote._parts_lock:  # as if a big file were still being optimized
        state = remote.call("/api/state")[1]
        assert state["parts_pending"] and state["parts"] == [] and state["plot_minutes"] is None
        assert [t for t in threading.enumerate() if t.name == "plot-parts"]
    state = _settled(remote)
    assert not state["parts_pending"] and len(state["parts"]) == 3


def _pen_downs(lines):
    return sum(l == "G00 Z6" for l in lines)


def test_remote_plots_a_long_file_in_parts(remote, tmp_path):
    path = tmp_path / "dashes.svg"
    with open(path, "w") as f:
        vp.write_svg(f, _dashes(300), page_size=vp.convert_page_size("a4"))
    remote.set_file(str(path))
    assert remote.call("/api/state")[1]["parts"] == []  # no splitting by default
    assert remote.call("/api/max_paths", {"n": 50})[0] == 409
    remote.call("/api/max_paths", {"n": 100})
    state = _settled(remote)
    assert pu.MachineProfile.load(remote.save_path).max_paths_per_part == 100
    assert [p["paths"] for p in state["parts"]] == [100, 100, 100] and state["part"] == 0

    remote.call("/api/zero", {})
    remote.conn.sent.clear()
    assert remote.call("/api/plot", {})[0] == 200
    remote.wait_idle()
    state = remote.call("/api/state")[1]
    assert _pen_downs(remote.conn.sent) == 100
    assert "part 1 of 3" in state["message"] and "Next: part 2 of 3" in state["message"]
    assert state["part"] == 1 and [p["done"] for p in state["parts"]] == [True, False, False]

    assert remote.call("/api/part", {"part": 5})[0] == 409
    remote.call("/api/part", {"part": 2})
    for expected_next in (1, 1):  # part 3, then back to the skipped part 2
        remote.conn.sent.clear()
        remote.call("/api/plot", {})
        remote.wait_idle()
        assert _pen_downs(remote.conn.sent) == 100
        assert remote.call("/api/state")[1]["part"] == expected_next
    state = remote.call("/api/state")[1]
    assert all(p["done"] for p in state["parts"]) and state["layers_done"] == [1]

    state = remote.call("/api/max_paths", {"n": 0})[1]
    assert state["parts"] == [] and state["max_paths_per_part"] is None


def test_changing_the_layer_starts_parts_over(remote, tmp_path):
    path = tmp_path / "two.svg"
    with open(path, "w") as f:
        vp.write_svg(f, _dashes(250, layers=(1, 2)), page_size=vp.convert_page_size("a4"))
    remote.set_file(str(path))
    remote.call("/api/max_paths", {"n": 100})
    assert len(_settled(remote)["parts"]) == 3  # layer 1: 250 paths
    remote.call("/api/part", {"part": 2})
    remote.call("/api/layer", {"layer": "all"})
    state = _settled(remote)
    assert len(state["parts"]) == 5 and state["part"] == 0  # 500 paths, a fresh start


def test_preview_shows_only_the_selected_part(remote, tmp_path):
    import urllib.error
    import urllib.request

    path = tmp_path / "dashes.svg"
    with open(path, "w") as f:
        vp.write_svg(f, _dashes(300), page_size=vp.convert_page_size("a4"))
    remote.set_file(str(path))
    remote.call("/api/max_paths", {"n": 100})

    def preview(query):
        url = f"http://127.0.0.1:{remote.port}/api/file.svg?{query}"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"X-Token": remote.token})) as r:
            return r.read().decode()

    whole = preview("layer=all")
    first, last = preview("layer=all&part=0"), preview("layer=all&part=2")
    assert whole.count("<line") + whole.count("<polyline") + whole.count("<path") >= 300
    assert first.count("<line") + first.count("<polyline") + first.count("<path") == 100
    assert first != last and 'width="21' in first  # still the full page, so the part sits where it plots
    for bad in ("layer=all&part=3", "layer=1&part=0"):  # past the end; not the selected layer
        with pytest.raises(urllib.error.HTTPError):
            preview(bad)
