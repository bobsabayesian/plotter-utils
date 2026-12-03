import math

import vpype

from .leveling import down_z_at

__all__ = ["document_to_gcode", "estimate_plot"]


def document_to_gcode(document, profile, layer_ids=None):
    """
    Converts a vpype.Document into a list of G-code lines for the machine described
    by `profile`: millimeters, absolute, pen lifted with a Z move. Raises ValueError
    if a point falls outside profile.bed_size_mm (when set).

    With a height map (profile.z_map, from leveling) the pen-down height follows the bed:
    strokes are split into pieces of at most profile.z_map_segment_mm, and each G01 carries
    the Z for its end point when it differs from the last one.
    """
    px_per_mm = vpype.convert_length("1mm")
    height_mm = (document.page_size[1] / px_per_mm) if document.page_size else 0
    ids = list(document.layers) if layer_ids is None else layer_ids

    def pen(z):
        lines = [f"G00 Z{z:g}"]
        if profile.pen_settle_s:
            lines.append(f"G04 P{profile.pen_settle_s:g}")
        return lines

    def point(z):
        x, y = z.real / px_per_mm, z.imag / px_per_mm
        if profile.invert_y:
            y = height_mm - y
        tol = 1e-3  # mm; page-edge points land a hair outside after float conversion
        if profile.bed_size_mm and not (
            -tol <= x <= profile.bed_size_mm[0] + tol and -tol <= y <= profile.bed_size_mm[1] + tol
        ):
            raise ValueError(f"Point ({x:.1f}, {y:.1f}) mm is outside the bed {profile.bed_size_mm}")
        return x, y

    z_map = getattr(profile, "z_map", None)
    seg = max(float(getattr(profile, "z_map_segment_mm", 5) or 5), 0.5)

    out = ["G21", "G90", f"F{profile.draw_feed:g}"] + pen(profile.pen_up_z)
    for lid in ids:
        for line in document.layers[lid]:
            x, y = point(line[0])
            out.append(f"G00 X{x:.4f} Y{y:.4f}")
            if not z_map:
                out += pen(profile.pen_down_z)
                for z in line[1:]:
                    x, y = point(z)
                    out.append(f"G01 X{x:.4f} Y{y:.4f}")
            else:
                cur_z = down_z_at(profile, x, y)
                out += pen(cur_z)
                for z in line[1:]:
                    x1, y1 = point(z)
                    n = max(1, math.ceil(math.hypot(x1 - x, y1 - y) / seg))
                    for k in range(1, n + 1):
                        px, py = x + (x1 - x) * k / n, y + (y1 - y) * k / n
                        pz = down_z_at(profile, px, py)
                        if pz != cur_z:
                            out.append(f"G01 X{px:.4f} Y{py:.4f} Z{pz:g}")
                            cur_z = pz
                        elif k == n:  # a flat stretch needs no intermediate points
                            out.append(f"G01 X{px:.4f} Y{py:.4f}")
                    x, y = x1, y1
            out += pen(profile.pen_up_z)
    out.append("G00 X0 Y0")
    return out


# Rough time for one pen move (down or up) before any settle dwell. Unmeasured on the iDraw:
# a guess so that estimates for files with many paths are not wildly optimistic.
PEN_MOVE_S = 0.15


def estimate_plot(document, profile):
    """
    Rough plot time from path lengths, the draw feed rate and pen lifts. Returns
    {"draw_mm", "travel_mm", "paths", "lift_s", "seconds"}. Each path costs a pen down and
    a pen up (PEN_MOVE_S plus profile.pen_settle_s each). Ignores acceleration, so treat
    it as a lower bound.
    """
    px_per_mm = vpype.convert_length("1mm")
    draw = document.length() / px_per_mm
    travel = document.pen_up_length()
    if isinstance(travel, tuple):  # some vpype versions return (total, mean)
        travel = travel[0]
    travel /= px_per_mm
    paths = sum(len(lc) for lc in document.layers.values())
    lift = paths * 2 * (PEN_MOVE_S + (profile.pen_settle_s or 0))
    return {
        "draw_mm": draw,
        "travel_mm": travel,
        "paths": paths,
        "lift_s": lift,
        "seconds": (draw + travel) / (profile.draw_feed / 60) + lift,
    }
