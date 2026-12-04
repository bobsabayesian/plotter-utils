"""
Bed leveling for a pen plotter with no probe: a height map measured with "tick ladders".

The bed (a whiteboard, say) is never perfectly flat, and a long gantry sags, so one pen-down
height marks too lightly in some places and presses too hard in others. To measure it:

1. ladder_gcode() draws a short row of ticks at each point of a grid. Each tick is drawn a
   little deeper than the one before (left = lightest, right = hardest); the long tick in the
   middle is at the profile's pen-down height.
2. At each point you count from the long tick to the first tick that drew a solid line:
   left is negative, right positive. On a whiteboard with a dry-erase pen, wipe it afterwards.
3. build_z_map() turns those counts into a height map, profile.z_map. Only the differences
   between points matter: the counts are centred on their mean, so on average the pen presses
   exactly as hard as your saved DOWN height, and that height stays the one setting you tune.
4. To check a map, draw the ladders again with z_map=profile.z_map on the map's own grid.
   Each ladder is then centred on the map's height at its point, so a right map reads 0
   everywhere. refine_z_map() adds what you read to the map.

document_to_gcode() then lowers the pen to pen_down_z + z_offset(z_map, x, y), and splits
long strokes so the height follows the surface along each stroke.

The map is in the coordinates of your zero point: set zero at the same spot on the bed
every time (mark it), or the map no longer lines up with the surface.

Pure Python, no vpype: the G-code agent imports nothing from here.
"""
from bisect import bisect_right

__all__ = ["grid_points", "ladder_gcode", "build_z_map", "refine_z_map", "z_offset", "z_map_summary",
           "down_z_at"]

TICK_SPACING_MM = 2.0   # distance between ticks in a ladder
TICK_MM = 4.0           # length of an ordinary tick (drawn along +Y)
CENTER_TICK_MM = 8.0    # the reference tick is longer, so you can find it


def grid_points(width_mm, height_mm, cols, rows, ticks_each_side=5):
    """
    (xs, ys): the grid's column X positions and row Y positions in mm from zero, spread
    evenly over a width x height area with enough margin that every ladder fits inside it.
    """
    cols, rows = int(cols), int(rows)
    if not (2 <= cols <= 12 and 2 <= rows <= 12):
        raise ValueError("The grid needs 2-12 columns and 2-12 rows")
    mx = ticks_each_side * TICK_SPACING_MM + 5
    my = CENTER_TICK_MM / 2 + 5
    if width_mm - 2 * mx <= 0 or height_mm - 2 * my <= 0:
        raise ValueError(f"The area {width_mm:g} x {height_mm:g} mm is too small for a grid")

    def spread(lo, hi, n):
        return [round(lo + (hi - lo) * i / (n - 1), 3) for i in range(n)]
    return spread(mx, width_mm - mx, cols), spread(my, height_mm - my, rows)


def _press(profile):
    """+1 if a higher Z presses the pen harder, -1 if a lower Z does."""
    return 1 if profile.pen_down_z >= profile.pen_up_z else -1


def ladder_gcode(profile, xs, ys, ticks_each_side=5, step=0.1, z_range=(0, 9), z_map=None):
    """
    G-code that draws one tick ladder at every grid point (xs x ys). Tick k (from -n to +n)
    is at X = x + k * 2 mm and is drawn at Z = pen_down_z + k * step in the direction that
    presses harder. Raises ValueError if a tick height is out of z_range or a tick leaves
    the bed. Ends with the pen up at X0 Y0.

    With z_map, each ladder is centred on the map's down height at its point instead
    (pen_down_z + z_offset): that checks the map. Where the map is right, the ladder reads 0.
    """
    n = int(ticks_each_side)
    if not 2 <= n <= 10:
        raise ValueError("Use 2-10 ticks on each side")
    step = float(step)
    if not 0.01 <= step <= 1:
        raise ValueError("Tick step must be 0.01-1")
    lo, hi = z_range
    press = _press(profile)

    def heights(x, y):
        base = profile.pen_down_z + z_offset(z_map, x, y)
        return [round(base + press * k * step, 3) for k in range(-n, n + 1)]
    every = [z for y in ys for x in xs for z in heights(x, y)]
    if min(every) < lo or max(every) > hi:
        raise ValueError(f"Ladder heights {min(every):g}-{max(every):g} leave Z {lo}-{hi}; "
                         "use a smaller step or fewer ticks")
    bed = profile.bed_size_mm
    dwell = [f"G04 P{profile.pen_settle_s:g}"] if profile.pen_settle_s else []
    up = [f"G00 Z{profile.pen_up_z:g}", *dwell]
    out = ["G21", "G90", *up]
    for j, y in enumerate(ys):
        row = xs if j % 2 == 0 else list(reversed(xs))  # serpentine: less travel
        for x in row:
            for k, z in zip(range(-n, n + 1), heights(x, y)):
                tx = x + k * TICK_SPACING_MM
                y0, y1 = (y - CENTER_TICK_MM / 2, y + CENTER_TICK_MM / 2) if k == 0 else (y, y + TICK_MM)
                if bed and not (0 <= tx <= bed[0] and 0 <= y0 and y1 <= bed[1]):
                    raise ValueError(f"A ladder tick at ({tx:.1f}, {y0:.1f}) mm is outside the bed {bed}")
                out += [f"G00 X{tx:.3f} Y{y0:.3f}", f"G00 Z{z:g}", *dwell,
                        f"G01 Y{y1:.3f} F{profile.draw_feed:g}", *up]
    out.append("G00 X0 Y0")
    return out


def build_z_map(xs, ys, readings, step, profile):
    """
    The height map from your ladder readings. readings[j][i] is the count at column i of row j
    (rows in the order of ys, bottom to top): how many ticks right (+) or left (-) of the long
    tick the first solid line was. Returns a dict for profile.z_map.
    """
    if len(readings) != len(ys) or any(len(r) != len(xs) for r in readings):
        raise ValueError(f"Need {len(ys)} rows of {len(xs)} readings")
    flat = [float(v) for r in readings for v in r]
    if any(abs(v) > 50 for v in flat):
        raise ValueError("Readings are tick counts; keep them within -50..50")
    mean = sum(flat) / len(flat)
    press = _press(profile)
    offsets = [[round(press * (float(v) - mean) * step, 4) for v in r] for r in readings]
    return {"xs": [float(x) for x in xs], "ys": [float(y) for y in ys], "offsets": offsets}


def refine_z_map(z_map, readings, step, profile):
    """
    The map corrected by readings from a check (ladders drawn with z_map on its own grid):
    each reading is the error left at that point, so it is added to the offset there. The
    readings are centred like build_z_map's, which keeps your DOWN height the reference.
    """
    fix = build_z_map(z_map["xs"], z_map["ys"], readings, step, profile)["offsets"]
    offsets = [[round(a + b, 4) for a, b in zip(ra, rb)] for ra, rb in zip(z_map["offsets"], fix)]
    return {"xs": list(z_map["xs"]), "ys": list(z_map["ys"]), "offsets": offsets}


def _bracket(values, v):
    """(i, t): v lies between values[i] and values[i+1], a fraction t of the way; clamped at the ends."""
    if v <= values[0]:
        return 0, 0.0
    if v >= values[-1]:
        return len(values) - 2, 1.0
    i = bisect_right(values, v) - 1
    return i, (v - values[i]) / (values[i + 1] - values[i])


def z_offset(z_map, x, y):
    """The map's Z offset at (x, y) mm, by bilinear interpolation; points outside the grid
    take the value at its nearest edge. 0 with no map."""
    if not z_map:
        return 0.0
    xs, ys, off = z_map["xs"], z_map["ys"], z_map["offsets"]
    i, tx = _bracket(xs, x)
    j, ty = _bracket(ys, y)
    a = off[j][i] * (1 - tx) + off[j][i + 1] * tx
    b = off[j + 1][i] * (1 - tx) + off[j + 1][i + 1] * tx
    return a * (1 - ty) + b * ty


def down_z_at(profile, x, y):
    """The pen-down Z to use at (x, y) mm from zero, rounded to 0.001."""
    return round(profile.pen_down_z + z_offset(getattr(profile, "z_map", None), x, y), 3)


def z_map_summary(z_map):
    """A short dict for display: grid size and the offset range, or None."""
    if not z_map:
        return None
    flat = [v for r in z_map["offsets"] for v in r]
    return {"cols": len(z_map["xs"]), "rows": len(z_map["ys"]), "min": min(flat), "max": max(flat),
            "width_mm": z_map["xs"][-1] - z_map["xs"][0], "height_mm": z_map["ys"][-1] - z_map["ys"][0]}
