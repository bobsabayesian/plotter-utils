import re

import pytest
import vpype as vp

import plotter_utils as pu
from plotter_utils.leveling import build_z_map, grid_points, ladder_gcode, refine_z_map, z_offset

from test_pipeline import art, remote  # noqa: F401  (fixtures)

MAP = {"xs": [0.0, 100.0], "ys": [0.0, 100.0], "offsets": [[0.0, 0.4], [0.2, 0.6]]}


def _z_moves(lines):
    return [float(m.group(1)) for l in lines for m in [re.search(r"\bZ(-?[\d.]+)", l)] if m]


def test_bilinear_offset_and_clamping():
    assert z_offset(MAP, 0, 0) == 0
    assert z_offset(MAP, 100, 100) == pytest.approx(0.6)
    assert z_offset(MAP, 50, 50) == pytest.approx(0.3)
    assert z_offset(MAP, 50, 0) == pytest.approx(0.2)
    assert z_offset(MAP, -40, 500) == pytest.approx(0.2)  # outside: nearest edge
    assert z_offset(None, 5, 5) == 0


def test_build_z_map_centres_readings_and_follows_press_direction():
    xs, ys = [10, 90], [10, 50]
    m = build_z_map(xs, ys, [[0, 2], [-2, 4]], 0.1, pu.MachineProfile(pen_up_z=0, pen_down_z=6))
    assert m["offsets"] == [[-0.1, 0.1], [-0.3, 0.3]]  # mean of 1 removed; higher Z presses harder
    flipped = build_z_map(xs, ys, [[0, 2], [-2, 4]], 0.1, pu.MachineProfile(pen_up_z=6, pen_down_z=1))
    assert flipped["offsets"] == [[0.1, -0.1], [0.3, -0.3]]
    with pytest.raises(ValueError):
        build_z_map(xs, ys, [[0, 1]], 0.1, pu.MachineProfile())


def test_grid_points_leave_room_for_the_ladders():
    xs, ys = grid_points(200, 100, 3, 2, ticks_each_side=5)
    assert xs == [15, 100, 185] and ys == [9, 91]
    with pytest.raises(ValueError):
        grid_points(20, 20, 3, 3)
    with pytest.raises(ValueError):
        grid_points(200, 200, 1, 3)


def test_ladder_steps_pressure_and_checks_range_and_bed():
    p = pu.MachineProfile(pen_up_z=0, pen_down_z=6, bed_size_mm=(200, 100))
    lines = ladder_gcode(p, [50], [50], ticks_each_side=2, step=0.25)
    downs = [z for z in _z_moves(lines) if z != 0]
    assert downs == [5.5, 5.75, 6, 6.25, 6.5]
    assert lines[-1] == "G00 X0 Y0"
    with pytest.raises(ValueError, match="leave Z"):
        ladder_gcode(p, [50], [50], ticks_each_side=10, step=0.5)
    with pytest.raises(ValueError, match="outside the bed"):
        ladder_gcode(p, [2], [50], ticks_each_side=2, step=0.1)


def _line_doc(x0, x1, y):
    """A doc with one horizontal line in mm (page tall enough that Y is not flipped away)."""
    mm = vp.convert_length("1mm")
    doc = vp.Document(page_size=(300 * mm, 300 * mm))
    lc = vp.LineCollection()
    lc.append([complex(x0 * mm, y * mm), complex(x1 * mm, y * mm)])
    doc.add(lc, layer_id=1)
    return doc


def test_gcode_without_a_map_is_unchanged():
    lines = pu.document_to_gcode(_line_doc(0, 100, 0), pu.MachineProfile())
    assert "G00 Z6" in lines and not any(l.startswith("G01") and "Z" in l for l in lines)
    assert sum(l.startswith("G01") for l in lines) == 1


def test_gcode_follows_the_map_along_a_stroke():
    p = pu.MachineProfile(z_map=MAP, z_map_segment_mm=10)
    lines = pu.document_to_gcode(_line_doc(0, 100, 0), p)
    i = lines.index("G00 Z6")  # starts at the map's (0, 0): offset 0
    draws = [l for l in lines[i:] if l.startswith("G01")]
    assert len(draws) == 10
    assert draws[-1] == "G01 X100.0000 Y0.0000 Z6.4"
    zs = _z_moves(draws)
    assert zs == sorted(zs) and zs[0] == pytest.approx(6.04)


def test_flat_map_splits_nothing():
    flat = {"xs": [0.0, 100.0], "ys": [0.0, 100.0], "offsets": [[0.1, 0.1], [0.1, 0.1]]}
    lines = pu.document_to_gcode(_line_doc(0, 100, 0), pu.MachineProfile(z_map=flat))
    assert "G00 Z6.1" in lines and sum(l.startswith("G01") for l in lines) == 1


def test_profile_round_trip_keeps_the_map(tmp_path):
    pu.MachineProfile(z_map=MAP).save(tmp_path / "m.json")
    assert pu.MachineProfile.load(tmp_path / "m.json").z_map == MAP


def test_remote_leveling_flow(remote):
    assert remote.call("/api/level_ladder", {})[0] == 409  # zero not set
    remote.call("/api/zero", {})
    assert remote.call("/api/level_save", {"readings": [[0]]})[0] == 409  # no ladders yet
    code, state = remote.call("/api/level_ladder", {"cols": 2, "rows": 2, "ticks": 2, "step": 0.1})
    assert code == 200
    remote.wait_idle()
    level = remote.call("/api/state")[1]["level"]
    assert len(level["xs"]) == 2 and len(level["ys"]) == 2
    assert remote.call("/api/level_save", {"readings": [[0, "x"], [1, 1]]})[0] == 409
    state = remote.call("/api/level_save", {"readings": [[0, 2], [0, 2]]})[1]
    assert state["z_map"]["min"] == pytest.approx(-0.1) and state["z_map"]["max"] == pytest.approx(0.1)
    assert pu.MachineProfile.load(remote.save_path).z_map["offsets"] == [[-0.1, 0.1], [-0.1, 0.1]]

    # at zero (left of the grid) the pen goes 0.1 shallower; saving DOWN there keeps the reference
    assert state["down_here"] == pytest.approx(5.9)
    remote.call("/api/pen", {"z": 5.8})
    assert remote.call("/api/save_height", {"which": "down"})[1]["pen_down_z"] == pytest.approx(5.9)

    assert remote.call("/api/level_clear", {})[1]["z_map"] is None
    assert pu.MachineProfile.load(remote.save_path).z_map is None


def test_remote_warns_about_and_reloads_saved_settings(art, tmp_path):
    path = str(tmp_path / "machine.json")
    pu.MachineProfile(z_map=MAP, pen_down_z=5.5, port="/dev/elsewhere").save(path)
    fresh = pu.MachineProfile(bed_size_mm=(210, 297))  # built in the cell instead of loaded: no map
    r = pu.serve_remote(fresh, file=art, host="127.0.0.1", port=0, save_path=path, show_qr=False)
    try:
        state = r.state()
        assert {"height map", "pen down height"} <= set(state["saved_differs"])
        assert "Reload saved settings" in state["message"]
        r.reload_saved()
        assert fresh.z_map == MAP and fresh.pen_down_z == 5.5
        assert fresh.port == "/dev/ttyACM0" and fresh.test_mode  # connection settings kept
        assert r.state()["saved_differs"] == [] and "height map" in r.message
    finally:
        r.shutdown()


def test_reload_without_a_file_is_refused_and_saving_clears_the_warning(remote, tmp_path):
    assert remote.call("/api/reload_saved", {})[0] == 409  # nothing saved yet
    remote.saved_differs = ["height map"]
    remote.call("/api/settle", {"seconds": 0.2})  # any save writes the file: now in sync
    assert remote.call("/api/state")[1]["saved_differs"] == []
    assert remote.call("/api/reload_saved", {})[0] == 200


def test_check_ladders_follow_the_map_and_refine_adds_the_readings():
    p = pu.MachineProfile(pen_up_z=0, pen_down_z=6, bed_size_mm=(200, 200), z_map=MAP)
    lines = ladder_gcode(p, [10, 100], [100], ticks_each_side=2, step=0.1, z_map=MAP)
    downs = [z for z in _z_moves(lines) if z != 0]
    centres = downs[2::5]  # the long tick of each ladder
    assert centres == [pytest.approx(6 + z_offset(MAP, 10, 100)), pytest.approx(6.6)]
    with pytest.raises(ValueError, match="leave Z"):  # the offsets count toward the Z range
        ladder_gcode(pu.MachineProfile(pen_down_z=8.8), [50], [50], 2, 0.1, z_map=MAP)

    refined = refine_z_map(MAP, [[0, 0], [0, 0]], 0.1, p)
    assert refined["offsets"] == MAP["offsets"] and refined is not MAP
    refined = refine_z_map(MAP, [[1, -1], [0, 0]], 0.1, p)
    assert refined["offsets"] == [[0.1, 0.3], [0.2, 0.6]]


def test_remote_checks_and_refines_the_map(remote):
    remote.call("/api/zero", {})
    assert remote.call("/api/level_ladder", {"check": True})[0] == 409  # no map yet
    remote.call("/api/level_ladder", {"cols": 2, "rows": 2, "ticks": 2, "step": 0.1})
    remote.wait_idle()
    remote.call("/api/level_save", {"readings": [[0, 2], [0, 2]]})
    first = remote.profile.z_map

    remote.conn.sent.clear()
    assert remote.call("/api/level_ladder", {"check": True, "cols": 9, "ticks": 2, "step": 0.1})[0] == 200
    remote.wait_idle()
    level = remote.call("/api/state")[1]["level"]
    assert level["check"] and level["xs"] == first["xs"] and level["ys"] == first["ys"]
    centres = [z for z in _z_moves(remote.conn.sent) if z != 0][2::5]
    assert sorted(set(centres)) == [5.9, 6.1]  # each long tick at the map's height there

    state = remote.call("/api/level_save", {"readings": [[0, 0], [0, 0]]})[1]
    assert "checks out" in state["message"] and remote.profile.z_map == first
    assert state["level"] is None  # added once: saving them again would double them
    assert remote.call("/api/level_save", {"readings": [[0, 0], [0, 0]]})[0] == 409
    remote.call("/api/level_ladder", {"check": True, "ticks": 2, "step": 0.1})
    remote.wait_idle()
    state = remote.call("/api/level_save", {"readings": [[1, -1], [1, -1]]})[1]
    assert "refined" in state["message"]
    assert pu.MachineProfile.load(remote.save_path).z_map["offsets"] == [[0.0, 0.0], [0.0, 0.0]]

    remote.call("/api/level_ladder", {"check": True, "ticks": 2})
    remote.wait_idle()
    remote.call("/api/level_clear", {})
    assert remote.call("/api/state")[1]["level"] is None  # check readings mean nothing without the map
