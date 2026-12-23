"""tools/octoburn_wrap_bands.py: a wrap image cut into LightBurn raster bands with one plan.

The records and images here are small and synthetic: a 20 mm cylinder (no profile, so LightBurn X
is plain machine Y) and a barrel with a profile that slopes where the art starts. The mapping
tests restate the formulas of the job the tool came from (LightBurn Y of an image column,
LightBurn X of an image row) instead of calling the tool's own helpers, and their marks are not
symmetric, so a flipped axis fails.

One regression test runs against the real job the tool was written from. Its files are private and
are not in the repository, so it is skipped unless they are found (set OCTOBURN_WRAP_REAL_JOB to
their folder, or keep them where they were made).
"""
import base64
import copy
import importlib.util
import json
import math
import os
import pathlib
import re
import xml.etree.ElementTree as ET

import cv2
import numpy as np
import pytest

from lhp_pkg import rotary_gcode as rg

ROOT = pathlib.Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("octoburn_wrap_bands", str(ROOT / "tools" / "octoburn_wrap_bands.py"))
wb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wb)

ROWS, COLS = 150, 360            # the test image: 0.2 mm rows over 30 mm of art, one degree columns


def cylinder(diameter=20.0, lo=40.0, hi=70.0):
    """A plain cylinder: no profile."""
    return dict(params=dict(diameter=None),
                summary=dict(diameter=diameter, diameter_measured=diameter, body_from_y=lo, body_to_y=hi,
                             axis_x=164.3),
                axis=dict(y0=55.0, x0=164.3, z0=105.0, dx_dy=0.0, dz_dy=0.0), runout=[], touches=[],
                finished=1795000000.5, module="2W IR", focus_offset=73.95)


def barrel():
    """A shaped object: nominal diameter 24, true radius 9 to 11, sloping from Y40 to Y60."""
    rec = cylinder(diameter=24.0)
    rec["profile"] = [[40.0, 9.0], [50.0, 10.0], [60.0, 11.0], [70.0, 10.0]]
    return rec


def white(rows=ROWS, cols=COLS):
    return np.full((rows, cols), 255, np.uint8)


def black_of(*boxes, **kw):
    """A white image with black boxes (row0, row1, col0, col1), half-open."""
    img = white(**kw)
    for r0, r1, c0, c1 in boxes:
        img[r0:r1, c0:c1] = 0
    return img


def tone_of(*boxes, **kw):
    """A black image with white boxes: white marks the tone areas."""
    return 255 - black_of(*boxes, **kw)


def plan(black, tone=None, record=None, **kw):
    args = dict(name="t", folder="/lightburn/jobs", speed=1000, power=100, pitch=0.2)
    args.update(kw)
    return wb.plan_job(record or cylinder(), black, tone, **args)


def bitmap_of(path):
    """(rows, W, H, centre x, centre y) of the one bitmap in a band file."""
    root = ET.fromstring(pathlib.Path(path).read_text())
    shape, = [s for s in root.iter("Shape") if s.get("Type") == "Bitmap"]
    x = [float(v) for v in shape.find("XForm").text.split()]
    rows = cv2.imdecode(np.frombuffer(base64.b64decode(shape.get("Data")), np.uint8), cv2.IMREAD_UNCHANGED)
    return rows, float(shape.get("W")), float(shape.get("H")), x[4], x[5]


def save_png(path, img):
    ok, buf = cv2.imencode(".png", img)
    assert ok
    pathlib.Path(path).write_bytes(buf.tobytes())
    return str(path)


def cli(tmp_path, black, tone=None, record=None, out="out", extra=()):
    """The command line for a job whose inputs are written into tmp_path."""
    (tmp_path / "rotary.json").write_text(json.dumps(record or cylinder()))
    argv = ["--record", str(tmp_path / "rotary.json"), "--black", save_png(tmp_path / "black.png", black),
            "--speed", "1000", "--power", "100", "--pitch", "0.2", "--out", str(tmp_path / out), "--name", "t",
            "--folder", "/lightburn/jobs"]
    if tone is not None:
        argv += ["--tone", save_png(tmp_path / "tone.png", tone)]
    return argv + list(extra)


def done(job, files=None):
    """A copy of the job's plan with bands marked done (all of them, or those named)."""
    ledger = copy.deepcopy(job.plan)
    for band in ledger["bands"]:
        if files is None or band["file"] in files:
            band["state"] = "done"
    return ledger


# -- the grid --------------------------------------------------------------------------------------

def test_lines_per_turn_and_pitch_on_a_cylinder():
    job = plan(black_of((10, 20, 30, 60)))
    g = job.grid
    circ = math.pi * 20.0
    assert g.n == int(round(circ / 0.2)) == 314
    assert g.p == pytest.approx(circ / 314) and job.plan["pitch"] == g.p
    assert g.along == int(30.0 // g.p) == 149 and job.plan["along"] == 149
    assert job.plan["lines_per_turn"] == 314
    assert g.y_origin == 37.0 and g.x_left == pytest.approx(3.0)        # art-from 40 less x-shift 3


def test_the_pitch_is_set_at_the_widest_radius_of_the_art():
    # nominal radius 12, widest true radius 11: LightBurn's lines are 12 / 11 further apart than the surface's
    g = plan(black_of((10, 20, 30, 60)), record=barrel()).grid
    circ = math.pi * 24.0
    assert g.r_max == 11.0
    assert g.n == int(round(circ / (0.2 * 12.0 / 11.0)))
    assert g.p * 11.0 / 12.0 == pytest.approx(0.2, rel=0.01)           # 0.2 mm on the surface where it is widest
    # art that stops short of the widest part needs fewer lines: its own widest turn is shorter
    short = plan(black_of((10, 20, 30, 60)), record=barrel(), art_from=40.0, art_to=55.0).grid
    assert short.r_max == pytest.approx(10.5) and short.n == int(round(circ / (0.2 * 12.0 / 10.5))) < g.n


def test_art_must_run_up_the_machine_and_stay_on_the_body():
    with pytest.raises(wb.Refused, match="must be below art-to"):
        plan(black_of((10, 20, 30, 60)), art_from=60.0, art_to=45.0)
    with pytest.raises(wb.Refused, match="leaves the measured body"):
        plan(black_of((10, 20, 30, 60)), art_from=35.0)
    with pytest.raises(wb.Refused, match="too short"):
        plan(black_of((10, 20, 30, 60)), row_mm=0.1)                    # 150 rows of 0.1 mm for 30 mm of art


# -- the mapping -----------------------------------------------------------------------------------

def reference_design(g, black, row_mm, x_shift, turn):
    """The job's pixels from the reference job's formulas, worked backwards from LightBurn's canvas:

        LightBurn Y of an image column edge = circ * (1 - col / columns) - turn / 360 * circ
        LightBurn X of an image row edge    = x_shift + art length - row * row_mm
    """
    rows, cols = black.shape
    y = (np.arange(g.n) + 0.5) * g.p                    # line centres
    x = x_shift + (np.arange(g.along) + 0.5) * g.p      # pixel centres
    col = np.floor(((1.0 - y / g.circ - turn / 360.0) % 1.0) * cols).astype(int) % cols
    row = np.floor((x_shift + g.art_len - x) / row_mm).astype(int)
    return (black < 128)[np.ix_(row, col)].T


def test_a_mark_lands_where_the_reference_mapping_puts_it():
    # an L: its foot points to the design's right at its top (towards row 0)
    black = black_of((20, 60, 100, 110), (20, 30, 110, 130))
    job = plan(black, seam=97.5, turn=33.3)
    g = job.grid
    want = reference_design(g, black, 0.2, 3.0, 33.3)
    assert want.any() and np.array_equal(job.design, want)
    for flipped in (want[::-1], want[:, ::-1]):
        assert not np.array_equal(job.design, flipped)


def test_design_right_is_minus_y_and_row_0_is_the_art_to_end():
    black = black_of((5, 10, 90, 95), (100, 105, 180, 185))             # A: top left. B: lower, 90 degrees to the right
    job = plan(black, seam=97.5, turn=33.3)
    g = job.grid
    lines, pixels = np.nonzero(job.design)
    upper = pixels > g.along // 2                                       # A sits near row 0: high X
    ya, yb = [(lines[m].mean() + 0.5) * g.p for m in (upper, ~upper)]
    xa, xb = [3.0 + (pixels[m].mean() + 0.5) * g.p for m in (upper, ~upper)]
    # along: row 0 is at the art-to end, the high X end; B is 95 rows of 0.2 mm further down
    assert xa == pytest.approx(3.0 + 30.0 - 7.5 * 0.2, abs=g.p)
    assert xa - xb == pytest.approx(95 * 0.2, abs=g.p)
    assert g.y_of_lbx(3.0 + 30.0) == pytest.approx(70.0) and g.y_of_lbx(3.0) == pytest.approx(40.0)
    # round: B is 90 columns (90 degrees) to the right of A, a quarter turn towards -Y
    assert (ya - yb) % g.circ == pytest.approx(g.circ / 4.0, abs=g.p)
    assert ya == pytest.approx((g.circ * (1.0 - 92.5 / 360.0) - 33.3 / 360.0 * g.circ) % g.circ, abs=g.p)
    # the bridge turns the chuck to B = -Y in degrees: image column 0 is on top at B = turn,
    # and the seam is its design angle
    ja = int(round(lines[upper].mean()))
    b = -360.0 * (ja + 0.5) / g.n
    assert (b - 33.3) % 360.0 == pytest.approx(92.5, abs=1.2)
    assert g.phi_of_line(ja) == pytest.approx(97.5 + 92.5, abs=1.2)
    assert g.col_of_line(ja, COLS) in range(90, 95)


def test_on_a_slope_the_bitmap_starts_where_the_bridge_puts_art_from(tmp_path):
    rec = barrel()
    black = black_of((0, 4, 0, 360), (146, 150, 0, 360))                # a ring at each end of the art
    job = plan(black, record=rec, art_from=45.0, art_to=65.0, band_minutes=60, zones="none")
    g = job.grid
    slope = math.hypot(1.0, 0.1)
    assert g.y_origin == 42.0                                           # exactly art-from less x-shift
    assert g.x_left == pytest.approx(3.0 * slope) and g.x_left > 3.0    # surface length, not machine Y
    assert g.art_len == pytest.approx(15.0 * slope + 5.0 * slope)
    assert job.plan["y_origin"] == 42.0 and job.plan["x_shift"] == g.x_left
    # what the bridge does with LightBurn X (rotary_gcode's machine()): Y = y_at_arc(arc_at(y_origin) + X)
    surface = rg.Surface(rec, 0.0)

    def bridge_y(x):
        return surface.y_at_arc(surface.arc_at(42.0) + x)

    files = wb.write_job(job, str(tmp_path))
    rows, w, h, cx, cy = bitmap_of(tmp_path / files[0])
    assert bridge_y(cx - w / 2) == pytest.approx(45.0, abs=1e-4)
    assert 65.0 - g.p < bridge_y(cx + w / 2) <= 65.0
    band, = job.plan["bands"]
    assert band["x"][0] == pytest.approx(g.x_left, abs=1e-4)            # the far ring starts at art-from
    assert bridge_y(band["x"][0]) == pytest.approx(45.0, abs=1e-3)
    assert bridge_y(band["x"][1]) == pytest.approx(65.0, abs=g.p)       # the row 0 ring ends at art-to


# -- tone: the chequer -----------------------------------------------------------------------------

def test_the_chequer_takes_its_phase_from_the_job_grid_and_burns_half():
    tone = tone_of((20, 120, 0, 360))                                   # a tone ring all the way round
    job = plan(white(), tone, tone_cell=6)
    g = job.grid
    i, j = np.arange(g.along), np.arange(g.n)
    ring = (g.from_row0() >= 4.0) & (g.from_row0() < 24.0)              # rows 20 to 119 at 0.2 mm
    want = ((((i[None, :] // 6) + (j[:, None] // 6)) % 2) == 0) & ring[None, :]
    assert np.array_equal(job.design, want)
    assert job.design[:, ring].mean() == pytest.approx(0.5, abs=0.02)
    i0 = int(np.flatnonzero(ring)[0]) + 6                               # a pixel well inside the ring
    assert job.design[0, i0] != job.design[6, i0] and job.design[0, i0] == job.design[12, i0]      # round
    assert job.design[0, i0] != job.design[0, i0 + 6] and (job.design[0:6, i0] == job.design[0, i0]).all()
    small = plan(white(), tone, tone_cell=3)
    assert np.array_equal(small.design, ((((i[None, :] // 3) + (j[:, None] // 3)) % 2) == 0) & ring[None, :])
    assert job.plan["tone_cell"] == 6 and small.plan["tone_cell"] == 3


def test_black_stays_solid_beside_a_tone_area():
    black = black_of((20, 60, 0, 180))
    tone = tone_of((20, 60, 180, 360))
    job = plan(black, tone)
    solid = reference_design(job.grid, black, 0.2, 3.0, 0.0)
    assert np.array_equal(job.design & solid, solid)                    # every black pixel burns
    rest = job.design & ~solid
    in_tone = reference_design(job.grid, 255 - tone, 0.2, 3.0, 0.0)
    assert rest.any() and not (rest & ~in_tone).any()
    assert rest.sum() / float(in_tone.sum()) == pytest.approx(0.5, abs=0.03)


def test_black_and_tone_may_not_overlap_and_must_match_in_size():
    black = black_of((20, 60, 0, 180))
    with pytest.raises(wb.Refused, match="overlap on 10 pixel"):
        plan(black, tone_of((59, 61, 170, 190)))                        # one row and ten columns of the black
    with pytest.raises(wb.Refused, match="must match"):
        plan(black, tone_of((20, 60, 180, 360), rows=100))


# -- zones -----------------------------------------------------------------------------------------

# rings of art at rows 0-19, 80-99 and 120-149: blank rings of 12 mm (rows 20-79) and 4 mm (rows 100-119)
RINGS = [(0, 20, 0, 360), (80, 100, 0, 360), (120, 150, 0, 360)]


def test_zones_auto_cuts_in_the_middle_of_wide_blank_rings():
    job = plan(black_of(*RINGS))
    assert job.plan["zones"] == [dict(name="Z1", from_mm=0.0, to_mm=10.0),
                                 dict(name="Z2", from_mm=10.0, to_mm=30.0)]
    narrow = plan(black_of(*RINGS), zone_gap=3.0)                       # now the 4 mm ring counts too
    assert [(z["from_mm"], z["to_mm"]) for z in narrow.plan["zones"]] == [(0.0, 10.0), (10.0, 22.0), (22.0, 30.0)]


def test_zones_auto_never_cuts_before_or_after_all_the_art():
    job = plan(black_of((60, 90, 0, 360)))                              # 12 mm blank at each end
    assert [z["name"] for z in job.plan["zones"]] == ["Z1"]
    assert job.plan["zones"][0] == dict(name="Z1", from_mm=0.0, to_mm=30.0)


def test_zones_none_and_explicit_cuts():
    one = plan(black_of(*RINGS), zones="none")
    assert one.plan["zones"] == [dict(name="Z1", from_mm=0.0, to_mm=30.0)]
    three = plan(black_of(*RINGS), zones="8,21.5")
    assert [(z["from_mm"], z["to_mm"]) for z in three.plan["zones"]] == [(0.0, 8.0), (8.0, 21.5), (21.5, 30.0)]
    assert [z["name"] for z in three.plan["zones"]] == ["Z1", "Z2", "Z3"]
    assert wb.parse_zones("AUTO") == "auto" and wb.parse_zones("3.2, 31,126") == [3.2, 31.0, 126.0]


@pytest.mark.parametrize("cuts,match", [
    ("2", "cut at 2 mm goes through artwork"),          # row 10: inside the first ring
    ("4.2", "cut at 4.2 mm goes through artwork"),      # blank itself, but 0.3 mm from the ring's edge
    ("10,18", "cut at 18 mm goes through artwork"),     # the second cut is in the middle ring
    ("40", "40 mm does not fit"),                       # beyond the art
    ("21,10", "10 mm does not fit"),                    # not rising
    ("soon", "--zones is"),
])
def test_a_cut_must_lie_in_a_blank_ring(cuts, match):
    with pytest.raises(wb.Refused, match=match):
        plan(black_of(*RINGS), zones=cuts)


def test_each_zone_is_its_own_pass_and_no_line_sweeps_the_blank_between():
    one = plan(black_of(*RINGS), zones="none")
    three = plan(black_of(*RINGS), zones="10,22")
    g = three.grid
    assert [b["zone"] for b in three.plan["bands"]] == sorted(b["zone"] for b in three.plan["bands"])
    for band in three.plan["bands"]:
        lo, hi = band["zone_mm"]
        assert band["zone_mm"] == [z for z in three.plan["zones"] if z["name"] == band["zone"]
                                   for z in (z["from_mm"], z["to_mm"])]
        # row 0 is the high X end: mm from the row 0 end run down LightBurn X
        assert band["x"][0] >= 3.0 + 30.0 - hi - g.p and band["x"][1] <= 3.0 + 30.0 - lo + g.p
        rows = three.band_rows(band)
        outside = (g.from_row0() < lo) | (g.from_row0() >= hi)
        assert (rows[:, outside] == 255).all() and (rows == 0).any()
    assert three.plan["burn_pixels"] == one.plan["burn_pixels"] == int(one.design.sum())
    assert three.plan["total_seconds"] < one.plan["total_seconds"]      # 14 mm of art, not 30 mm of sweep
    swept = [sum((b["x"][1] - b["x"][0]) * (b["lines"][1] - b["lines"][0]) for b in j.plan["bands"])
             for j in (one, three)]
    assert swept[1] == pytest.approx(swept[0] * 14.0 / 30.0, rel=0.03)


# -- lines and bands -------------------------------------------------------------------------------

def test_the_line_time_model():
    row = np.zeros((2, 200), bool)
    row[0, 10:60] = True                                                # 50 pixels from first to last
    row[0, 20:40] = False                                               # a gap inside costs the same
    seconds = wb.line_seconds(row, 0.1, 1200, real=0.92)
    assert seconds[0] == pytest.approx(((5.0 * 1.05 + 1.0) / 20.0 * 1.09 + 0.35) * 0.92)
    assert seconds[1] == 0.0                                            # a blank line takes nothing


def test_bands_split_by_time():
    lines, secs = list(range(100)), [10.0] * 100
    assert wb.split_bands(lines, secs, 300.0) == [(0, 30, 300.0), (30, 60, 300.0), (60, 90, 300.0), (90, 100, 100.0)]


def test_a_stub_of_a_band_is_folded_into_the_one_before():
    lines, secs = list(range(95)), [10.0] * 95                          # the last band would be 50 s
    assert wb.split_bands(lines, secs, 300.0) == [(0, 30, 300.0), (30, 60, 300.0), (60, 95, 350.0)]
    apart = list(range(90)) + [95, 96, 97]                              # a stub that does not touch stays
    assert wb.split_bands(apart, [10.0] * 93, 300.0)[-2:] == [(60, 90, 300.0), (95, 98, 30.0)]
    # with short bands the stub is 30% of the limit, so a 20 s tail of 60 s bands stays its own band
    assert wb.split_bands(list(range(8)), [10.0] * 8, 60.0) == [(0, 6, 60.0), (6, 8, 20.0)]
    assert wb.split_bands(list(range(7)), [10.0] * 7, 60.0) == [(0, 7, 70.0)]


def test_blank_lines_inside_a_band_cost_nothing_and_between_bands_belong_to_neither():
    lines = list(range(10)) + list(range(20, 30))
    assert wb.split_bands(lines, [10.0] * 20, 300.0) == [(0, 30, 200.0)]
    lines = list(range(30)) + list(range(40, 70))
    assert wb.split_bands(lines, [10.0] * 60, 300.0) == [(0, 30, 300.0), (40, 70, 300.0)]
    barred = np.zeros(30, bool)
    barred[15] = True                                                   # a line no band may span
    lines = list(range(10)) + list(range(20, 30))
    assert wb.split_bands(lines, [10.0] * 20, 300.0, breaks=barred) == [(0, 10, 100.0), (20, 30, 100.0)]


def test_a_job_is_split_into_bands_of_the_time_asked_for():
    job = plan(black_of((0, 150, 0, 360)), band_minutes=2)              # every line burns end to end
    g, bands = job.grid, job.plan["bands"]
    per_line = ((g.along * g.p * 1.05 + 1.0) / (1000 / 60.0) * 1.09 + 0.35) * 0.92
    each = int(120.0 // per_line)
    assert [b["lines"] for b in bands[:2]] == [[0, each], [each, 2 * each]]
    assert bands[0]["seconds"] == int(round(each * per_line)) <= 120
    assert bands[-1]["lines"][1] == g.n == 314                          # up to the last line and no further
    assert [b["lines"][0] for b in bands[1:]] == [b["lines"][1] for b in bands[:-1]]
    assert len(bands) == g.n // each                                    # the 2-line stub joined the last band
    assert bands[-1]["lines"][1] - bands[-1]["lines"][0] == each + g.n % each
    assert job.plan["total_seconds"] == sum(b["seconds"] for b in bands)
    assert len(plan(black_of((0, 150, 0, 360)), band_minutes=5).plan["bands"]) == 3


def test_bands_never_cross_lightburn_y_0():
    black = black_of((30, 60, 300, 360), (30, 60, 0, 50))               # art across the image's own seam
    for turn in (0.0, 20.0, 180.0, 355.0):                              # ... turned across LightBurn Y 0 or not
        job = plan(black, turn=turn, band_minutes=0.5)
        n = job.grid.n
        assert all(0 <= b["lines"][0] < b["lines"][1] <= n for b in job.plan["bands"])
        assert all(0.0 <= b["y_deg"][0] <= b["y_deg"][1] < 360.0 for b in job.plan["bands"])
        assert job.plan["burn_pixels"] == int(job.design.sum())
    job = plan(black, turn=20.0, band_minutes=0.5)                      # the art straddles line 0
    first, last = job.plan["bands"][0], job.plan["bands"][-1]
    assert job.design[0].any() and job.design[-1].any() and not job.design[job.grid.n // 2].any()
    assert len(job.plan["bands"]) > 2 and first["lines"][0] == 0 and last["lines"][1] == job.grid.n
    assert first["y_deg"][0] == pytest.approx(180.0 / job.grid.n, abs=1e-4)
    assert last["y_deg"][1] == pytest.approx(360.0 - 180.0 / job.grid.n, abs=1e-4)


# -- the plan --------------------------------------------------------------------------------------

def test_plan_version_2_fields():
    black = black_of((0, 20, 0, 360), (80, 100, 40, 200), (120, 150, 0, 360))
    job = plan(black, tone_of((85, 95, 220, 300)), seam=97.5, turn=185.0, band_minutes=2, zones="10,22")
    p, g = job.plan, job.grid
    assert list(p)[:21] == ["octoburn_plan", "name", "folder", "mode", "module", "y_origin", "diameter", "record",
                            "lines_per_turn", "pitch", "x_shift", "along", "speed", "power", "seam", "turn",
                            "tone_cell", "zones", "total_seconds", "art_from", "art_to"]
    assert list(p)[-1] == "bands"
    assert (p["octoburn_plan"], p["name"], p["folder"], p["mode"], p["module"]) == (2, "t", "/lightburn/jobs",
                                                                                   "rotary", "2W IR")
    assert p["y_origin"] == 37.0 and p["diameter"] == 20.0 and p["x_shift"] == pytest.approx(3.0)
    assert p["record"] == dict(finished=1795000000.5, diameter=20.0)
    assert (p["speed"], p["power"], p["seam"], p["turn"], p["tone_cell"]) == (1000, 100, 97.5, 185.0, 6)
    assert isinstance(p["speed"], int) and isinstance(p["power"], int)
    assert p["art_from"] == 40.0 and p["art_to"] == 70.0 and p["row_mm"] == pytest.approx(0.2)
    assert p["left_out"] == dict(lines=0, pixels=0) and p["max_g1_per_s"] > 0
    assert p["total_seconds"] == sum(b["seconds"] for b in p["bands"])
    assert json.loads(json.dumps(p)) == p                               # plain JSON types all through
    assert [b["file"] for b in p["bands"]] == ["t_%02d.lbrn2" % k for k in range(1, len(p["bands"]) + 1)]
    zones = dict((z["name"], [z["from_mm"], z["to_mm"]]) for z in p["zones"])
    assert [b["zone"] for b in p["bands"]] == sorted(b["zone"] for b in p["bands"])     # zone by zone
    total = 0
    for band in p["bands"]:
        assert list(band) == ["file", "zone", "zone_mm", "kind", "lines", "seconds", "expect_burn_mm", "y_deg", "x",
                              "b_deg", "max_runs", "state"]
        assert band["kind"] == "image" and band["state"] == "pending" and band["zone_mm"] == zones[band["zone"]]
        j0, j1 = band["lines"]
        rows = job.band_rows(band) == 0
        total += int(rows.sum())
        assert band["expect_burn_mm"] == int(round(rows.sum() * p["pitch"]))
        assert band["y_deg"] == pytest.approx([(j0 + 0.5) * 360.0 / g.n, (j1 - 0.5) * 360.0 / g.n], abs=1e-4)
        assert band["b_deg"] == pytest.approx([-360.0 * j1 / g.n, -360.0 * j0 / g.n], abs=1e-4)
        used = np.flatnonzero(rows.any(axis=0))
        assert band["x"] == pytest.approx([3.0 + used[0] * g.p, 3.0 + (used[-1] + 1) * g.p], abs=1e-4)
        runs = [np.count_nonzero(r[1:] != r[:-1]) + int(r[0]) + 1 for r in rows if r.any()]
        assert band["max_runs"] == max(runs)
        assert rows[0].any() and rows[-1].any()                         # a band starts and ends on artwork
    assert total == p["burn_pixels"] == int(job.design.sum())
    lines_in_zone = [[b["lines"] for b in p["bands"] if b["zone"] == z] for z in zones]
    assert all(a[1] <= b[0] for ranges in lines_in_zone for a, b in zip(ranges, ranges[1:]))    # ascending


def test_the_record_must_be_a_measurement_and_name_a_module():
    rec = cylinder()
    del rec["module"]
    with pytest.raises(wb.Refused, match="no module"):
        plan(black_of((10, 20, 30, 60)), record=rec)
    assert plan(black_of((10, 20, 30, 60)), record=rec, module="10W").plan["module"] == "10W"
    with pytest.raises(wb.Refused, match="no diameter"):
        plan(black_of((10, 20, 30, 60)), record=dict(summary={}, params={}, module="10W"))
    with pytest.raises(wb.Refused, match="not a finished rotary measurement"):
        plan(black_of((10, 20, 30, 60)), record=dict(summary=dict(diameter=20.0), module="10W"))
    with pytest.raises(wb.Refused, match="nothing to burn"):
        plan(white())
    with pytest.raises(wb.Refused, match="speed"):
        plan(black_of((10, 20, 30, 60)), speed=None)


# -- the written files -----------------------------------------------------------------------------

def test_a_band_file_is_one_pass_through_bitmap_on_one_image_layer(tmp_path):
    job = plan(black_of((20, 60, 100, 110), (20, 30, 110, 130)), seam=97.5, turn=33.3, power=37.5)
    files = wb.write_job(job, str(tmp_path))
    assert files == ["t_01.lbrn2", "t_plan.json", "t_preview.png"]
    assert sorted(os.listdir(str(tmp_path))) == files                   # and no scratch folder left
    root = ET.fromstring((tmp_path / "t_01.lbrn2").read_text())
    assert root.tag == "LightBurnProject" and root.get("DeviceName") == "Snapmaker 2W IR rotary via OctoPrint"
    assert root.find("GantryRotaryConfig/Diameter").get("Value") == "20.000"
    layer, = root.findall("CutSetting_Img")
    assert layer.get("type") == "Image"
    value = dict((child.tag, child.get("Value")) for child in layer)
    assert value["speed"] == "16.66667" and value["interval"] == "%.6f" % job.grid.p
    assert value["minPower"] == value["maxPower"] == "37.5" and value["passThrough"] == "1"
    assert value["ditherMode"] == "threshold" and value["negative"] == "0" and value["numPasses"] == "1"
    assert [c.get("type") for c in root.findall("CutSetting")] == ["Tool", "Tool"]
    kinds = [(s.get("Type"), s.get("CutIndex")) for s in root.findall("Shape")]
    assert kinds == [("Rect", "30"), ("Rect", "30"), ("Bitmap", "0")]   # body and art outlines never burn
    art = root.findall("Shape")[1]
    assert float(art.get("W")) == pytest.approx(30.0) and float(art.find("XForm").text.split()[4]) == 18.0
    assert "y_origin=37" in root.find("Notes").get("Notes")
    assert json.loads((tmp_path / "t_plan.json").read_text()) == job.plan
    found = wb.read_band((tmp_path / "t_01.lbrn2").read_text())
    assert (found["bitmaps"], found["image_layers"], found["device"]) == (1, 1, job.device)


def test_bitmap_rows_are_bottom_up(tmp_path):
    # data row 0 is the band's first line, which burns at the LOWEST LightBurn Y
    job = plan(black_of((20, 60, 100, 110), (20, 30, 110, 130)), seam=97.5, turn=33.3)
    g = job.grid
    wb.write_job(job, str(tmp_path))
    band, = job.plan["bands"]
    j0, j1 = band["lines"]
    rows, w, h, cx, cy = bitmap_of(tmp_path / band["file"])
    assert rows.dtype == np.uint8 and rows.shape == (j1 - j0, g.along)
    assert set(np.unique(rows)) == {0, 255}                             # 0 burns, 255 is blank
    canvas = np.where(job.design[j0:j1], 0, 255)
    assert np.array_equal(rows, canvas) and not np.array_equal(rows, canvas[::-1])
    assert np.array_equal(rows[0], canvas[0]) and (rows[0] == 0).any()
    assert cy - h / 2 == pytest.approx(j0 * g.p, abs=1e-4) and h == pytest.approx((j1 - j0) * g.p, abs=1e-4)
    assert cx - w / 2 == pytest.approx(3.0, abs=1e-4) and w == pytest.approx(g.along * g.p, abs=1e-4)
    # the L's foot is to the design's right, so it burns first: at the lower Y, in the bitmap's first rows
    foot = (rows == 0).sum(axis=1) < (rows == 0).sum(axis=1).max()
    assert foot[0] and not foot[-1]


def test_the_preview_is_laid_out_like_the_wrap_image(tmp_path):
    black = black_of((20, 60, 100, 110), (20, 30, 110, 130))
    job = plan(black, seam=97.5, turn=33.3)
    wb.write_job(job, str(tmp_path))
    pv = cv2.imdecode(np.frombuffer((tmp_path / "t_preview.png").read_bytes(), np.uint8), cv2.IMREAD_UNCHANGED)
    assert pv.shape == (job.grid.along, job.grid.n)
    small = cv2.resize(black, (pv.shape[1], pv.shape[0]), interpolation=cv2.INTER_AREA)
    assert np.mean((pv < 128) != (small < 128)) < 0.01                  # the same picture, the same way up


def test_two_runs_give_the_same_bytes(tmp_path, capsys):
    black = black_of((0, 20, 0, 360), (80, 100, 40, 200), (120, 150, 0, 360))
    tone = tone_of((85, 95, 220, 300))
    assert wb.main(cli(tmp_path, black, tone, out="a", extra=["--band-minutes", "2"])) == 0
    assert wb.main(cli(tmp_path, black, tone, out="b", extra=["--band-minutes", "2"])) == 0
    names = sorted(os.listdir(str(tmp_path / "a")))
    assert names == sorted(os.listdir(str(tmp_path / "b"))) and len(names) > 4
    for name in names:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes(), name
    before = dict((name, (tmp_path / "a" / name).read_bytes()) for name in names)
    assert wb.main(cli(tmp_path, black, tone, out="a", extra=["--band-minutes", "2"])) == 0     # over itself
    assert dict((name, (tmp_path / "a" / name).read_bytes()) for name in names) == before
    assert "Result: wrote %d band file(s)" % (len(names) - 2) in capsys.readouterr().out


def test_the_command_line_writes_the_job_and_says_what_it_did(tmp_path, capsys):
    argv = cli(tmp_path, black_of(*RINGS), extra=["--zones", "10,22", "--seam", "97.5", "--turn", "185"])
    argv[argv.index("--folder"):argv.index("--folder") + 2] = []        # the default folder is the absolute --out
    assert wb.main(argv) == 0
    text = capsys.readouterr().out
    assert "grid: 314 lines per turn, pitch 0.20010 mm; 149 pixels along" in text
    assert "Arm the bridge with y_origin 37" in text and "Z2 10 to 22:" in text and "Z3 22 to 30:" in text
    assert "busiest line:" in text and "min of burning" in text
    p = json.loads((tmp_path / "out" / "t_plan.json").read_text())
    assert p["folder"] == str(tmp_path / "out") and p["module"] == "2W IR" and p["turn"] == 185.0
    assert len(p["zones"]) == 3 and all((tmp_path / "out" / b["file"]).exists() for b in p["bands"])


def test_every_argument_is_in_the_module_docstring():
    for action in wb.build_parser()._actions:
        for flag in action.option_strings:
            if flag.startswith("--") and flag != "--help":
                assert flag in wb.__doc__, flag


# -- coverage --------------------------------------------------------------------------------------

def covered():
    return plan(black_of((0, 20, 0, 360), (80, 100, 40, 200), (120, 150, 0, 360)), band_minutes=1, zones="10,22")


def test_coverage_every_line_with_artwork_is_in_exactly_one_band():
    job = covered()
    assert len(job.plan["bands"]) > 6
    assert wb.check_coverage(job) == int(job.design.sum()) == job.plan["burn_pixels"]
    for zi, zone in enumerate(job.zones):
        cover = np.zeros(job.grid.n, int)
        for band in job.plan["bands"]:
            if band["zone"] == zone["name"]:
                cover[band["lines"][0]:band["lines"][1]] += 1
        art = (job.design & job.in_zone[zi]).any(axis=1)
        assert art.any() and (cover[art] == 1).all() and cover.max() == 1


def _renumber(p):
    for k, band in enumerate(p["bands"], 1):
        band["file"] = "t_%02d.lbrn2" % k


def _drop_a_band(p):
    del p["bands"][2]
    _renumber(p)


def _start_a_band_early(p):
    p["bands"][1]["lines"][0] -= 1


def _shift_a_band(p):
    p["bands"][1]["lines"] = [j + 1 for j in p["bands"][1]["lines"]]


def _shorten_a_band(p):
    p["bands"][1]["lines"][1] -= 1


def _repeat_a_band(p):
    p["bands"].insert(2, copy.deepcopy(p["bands"][1]))
    _renumber(p)


def _wrong_length(p):
    p["bands"][3]["expect_burn_mm"] += 5


def _wrap_a_band(p):
    p["bands"][-1]["lines"][1] = p["lines_per_turn"] + 3


def _wrong_zone(p):
    p["bands"][0]["zone"] = "Z3"


@pytest.mark.parametrize("spoil,match", [
    (_drop_a_band, "carry artwork and are in no band"),
    (_start_a_band_early, "in two bands"),
    (_shift_a_band, "in two bands|expects"),
    (_shorten_a_band, "expects|in no band"),
    (_repeat_a_band, "in two bands"),
    (_wrong_length, "expects"),
    (_wrap_a_band, "may not cross LightBurn Y 0"),
    (_wrong_zone, "zone by zone|expects|in no band"),
])
def test_coverage_catches_a_spoilt_plan(spoil, match):
    job = covered()
    spoilt = copy.deepcopy(job.plan)
    spoil(spoilt)
    with pytest.raises(wb.Refused, match=match):
        wb.check_coverage(job, spoilt)
    assert wb.check_coverage(job) == job.plan["burn_pixels"]            # the job's own plan is still good


def test_coverage_counts_the_pixels_of_the_written_bitmaps():
    job = covered()
    counts = dict((b["file"], int((job.band_rows(b) == 0).sum())) for b in job.plan["bands"])
    assert wb.check_coverage(job, pixels=counts) == job.plan["burn_pixels"]
    counts[job.plan["bands"][4]["file"]] -= 40                          # a bitmap that lost pixels
    with pytest.raises(wb.Refused, match="expects"):
        wb.check_coverage(job, pixels=counts)


# -- skip-burned -----------------------------------------------------------------------------------

def test_skip_burned_leaves_out_done_lines_and_never_plans_them_again():
    black = black_of((0, 20, 0, 360), (120, 150, 0, 360))
    first = plan(black, band_minutes=0.5)
    assert [z["name"] for z in first.plan["zones"]] == ["Z1", "Z2"]
    z1 = [b for b in first.plan["bands"] if b["zone"] == "Z1"]
    assert len(z1) >= 4
    burnt = [z1[1], z1[3]]                                              # two bands of zone 1, not neighbours
    ledger = done(first, [b["file"] for b in burnt])
    second = plan(black, band_minutes=0.5, name="again", burned=[ledger])
    assert second.plan["zones"] == first.plan["zones"]
    n = first.grid.n
    was = np.zeros(n, bool)
    for band in burnt:
        was[band["lines"][0]:band["lines"][1]] = True
    again = np.zeros(n, int)
    for band in second.plan["bands"]:
        if band["zone"] == "Z1":
            again[band["lines"][0]:band["lines"][1]] += 1
    assert not (again[was] > 0).any()                                   # no new band spans a burned line
    assert (again[~was] == 1).all()                                     # every other line once (art all round)
    # zone 2 is untouched by zone 1's ledger: the same line numbers are planned there as before
    assert ([b["lines"] for b in second.plan["bands"] if b["zone"] == "Z2"]
            == [b["lines"] for b in first.plan["bands"] if b["zone"] == "Z2"])
    left = second.plan["left_out"]
    pixels = sum(int((first.band_rows(b) == 0).sum()) for b in burnt)
    assert left == dict(lines=int(was.sum()), pixels=pixels)
    assert second.plan["burn_pixels"] + pixels == first.plan["burn_pixels"] == int(first.design.sum())
    assert wb.check_coverage(second) == second.plan["burn_pixels"]
    assert "left out as already burned: %d line(s), %d pixel(s)" % (was.sum(), pixels) in wb.summary(second)
    rows = second.preview()
    assert (rows == wb.LEFT_OUT_GREY).any()                             # the preview shows them in grey

    # all of it burned: nothing is ever planned twice
    rest = done(second)
    with pytest.raises(wb.Refused, match="every line is already burned"):
        plan(black, band_minutes=0.5, name="third", burned=[ledger, ("second run", rest)])
    # and a coverage check on a plan that takes a burned line back is refused
    stolen = copy.deepcopy(second.plan)
    target = [b for b in stolen["bands"] if b["zone"] == "Z1" and b["lines"][1] == burnt[0]["lines"][0]][0]
    target["lines"][1] += 1
    with pytest.raises(wb.Refused, match="already burned and are in a band again"):
        wb.check_coverage(second, stolen)


def test_only_a_done_band_is_burned_and_an_unsettled_one_is_refused():
    black = black_of((0, 20, 0, 360))
    first = plan(black, band_minutes=1)
    ledger = copy.deepcopy(first.plan)
    for band, state in zip(ledger["bands"], ("pending", "skipped", "rehearsed")):
        band["state"] = state                                           # none of these fired the beam
    second = plan(black, band_minutes=1, burned=[ledger])
    assert second.plan["left_out"] == dict(lines=0, pixels=0)
    assert [b["lines"] for b in second.plan["bands"]] == [b["lines"] for b in first.plan["bands"]]
    for state in ("partial", "interrupted", "failed", "running", "who knows"):
        ledger["bands"][1]["state"] = state                             # some of its lines may be burned
        with pytest.raises(wb.Refused, match='t_02.lbrn2 is "%s"' % state):
            plan(black, band_minutes=1, burned=[("ledger.json", ledger)])


def test_a_tiny_band_still_has_a_second_and_a_millimetre():
    job = plan(black_of((70, 72, 100, 101)))                            # a speck: one line, 2 pixels, 0.4 mm
    band, = job.plan["bands"]
    assert int(job.design.sum()) == 2 and band["lines"][1] - band["lines"][0] == 1
    assert band["seconds"] == 1 and band["expect_burn_mm"] == 1         # the queue takes no band with 0 of either
    assert wb.check_coverage(job) == 2


def test_a_plan_without_a_folder_gets_the_folder_it_is_written_to(tmp_path):
    job = plan(black_of((10, 20, 30, 60)), folder="")
    wb.write_job(job, str(tmp_path / "bands"))
    assert json.loads((tmp_path / "bands" / "t_plan.json").read_text())["folder"] == str(tmp_path / "bands")


def test_a_done_band_counts_in_every_zone_its_own_zone_overlaps():
    black = black_of(*RINGS)
    whole = plan(black, zones="none", band_minutes=1)
    ledger = done(whole, [whole.plan["bands"][0]["file"]])
    j0, j1 = whole.plan["bands"][0]["lines"]
    cut = plan(black, zones="10,22", band_minutes=1, burned=[ledger])   # each new zone is inside the done one
    for band in cut.plan["bands"]:
        assert band["lines"][1] <= j0 or band["lines"][0] >= j1
    assert cut.plan["left_out"]["lines"] == 3 * (j1 - j0)
    assert cut.plan["burn_pixels"] + cut.plan["left_out"]["pixels"] == int(cut.design.sum())
    # the other way round would lose artwork: a done band of one ring cannot mark the whole line as burned
    rings = plan(black, zones="10,22", band_minutes=1)
    ledger = done(rings, [rings.plan["bands"][0]["file"]])
    with pytest.raises(wb.Refused, match="covers only part of zone Z1"):
        plan(black, zones="none", band_minutes=1, burned=[ledger])


def test_a_ledger_from_another_grid_or_another_tool_is_refused():
    black = black_of((0, 20, 0, 360))
    ledger = done(plan(black))
    with pytest.raises(wb.Refused, match="another grid .lines_per_turn"):
        plan(black, pitch=0.25, burned=[ledger])
    with pytest.raises(wb.Refused, match="another grid .turn"):
        plan(black, turn=90.0, burned=[ledger])
    with pytest.raises(wb.Refused, match="another grid .y_origin"):
        plan(black, x_shift=4.0, burned=[ledger])
    with pytest.raises(wb.Refused, match="old.json is not a version 2 plan"):
        plan(black, burned=[("old.json", dict(bands=[], pitch=0.2))])


def test_skip_burned_on_the_command_line(tmp_path, capsys):
    black = black_of((0, 20, 0, 360))
    assert wb.main(cli(tmp_path, black, extra=["--band-minutes", "1"])) == 0
    path = tmp_path / "out" / "t_plan.json"
    ledger = json.loads(path.read_text())
    ledger["bands"][0]["state"] = "done"
    path.write_text(json.dumps(ledger, indent=1) + "\n")
    kept = dict((name, (tmp_path / "out" / name).read_bytes()) for name in os.listdir(str(tmp_path / "out")))
    capsys.readouterr()

    # the same name would replace the ledger, the only record of what is burned: refused, nothing touched
    assert wb.main(cli(tmp_path, black, extra=["--band-minutes", "1", "--skip-burned", str(path)])) == 2
    assert "not replaced" in capsys.readouterr().out
    assert dict((name, (tmp_path / "out" / name).read_bytes()) for name in os.listdir(str(tmp_path / "out"))) == kept

    argv = cli(tmp_path, black, extra=["--band-minutes", "1", "--skip-burned", str(path)])
    argv[argv.index("--name") + 1] = "rest"
    assert wb.main(argv) == 0
    assert "left out as already burned: %d line(s)" % (ledger["bands"][0]["lines"][1]) in capsys.readouterr().out
    rest = json.loads((tmp_path / "out" / "rest_plan.json").read_text())
    assert rest["bands"][0]["lines"][0] == ledger["bands"][0]["lines"][1]
    assert len(rest["bands"]) == len(ledger["bands"]) - 1


# -- refusals leave nothing behind -----------------------------------------------------------------

def test_a_line_too_busy_for_the_stream_is_refused(tmp_path, capsys):
    stripes = white()
    stripes[0:150:2, 100:140] = 0                                       # burn and gap change every pixel
    assert wb.busiest(np.tile([True, False], 50), 0.2, 1000) == pytest.approx(25 / 0.3)
    ok = plan(stripes, speed=1000)                                      # 25 changes in 5 mm, 0.3 s: 83 a second
    assert ok.plan["max_g1_per_s"] == 83
    with pytest.raises(wb.Refused, match="needs 100 G1 moves a second"):
        plan(stripes, speed=1200)
    argv = cli(tmp_path, stripes)
    argv[argv.index("--speed") + 1] = "1200"
    assert wb.main(argv) == 2
    text = capsys.readouterr().out
    assert "Refused: a line needs 100 G1 moves a second" in text and "nothing written" in text
    assert not (tmp_path / "out").exists()                              # not even the folder


def test_the_busiest_window_is_what_counts():
    row = np.zeros(400, bool)
    row[100:110:2] = True                                               # ten changes inside 2 mm of a quiet line
    assert wb.busiest(row, 0.2, 1000) == pytest.approx(10 / 0.3)
    assert wb.busiest(np.zeros(400, bool), 0.2, 1000) == 0.0
    assert wb.busiest(row[:20], 0.2, 1000) == 0.0 and wb.busiest(row[95:115], 0.2, 1000) == pytest.approx(10 / 0.3)


def test_the_overscan_needs_room_before_the_first_pixel():
    black = black_of((10, 20, 30, 60))
    with pytest.raises(wb.Refused, match="overscan needs 0.6 mm"):
        plan(black, x_shift=0.5)
    assert plan(black, x_shift=1.0).grid.x_left == pytest.approx(1.0)
    with pytest.raises(wb.Refused, match="overscan needs 1.25 mm"):     # 2.5% of 50 mm/s
        plan(black, x_shift=1.0, speed=3000)


@pytest.mark.parametrize("fault,match", [
    ("flip", "differs from the planned pixels"),        # rows top-down instead of bottom-up
    ("pixel", "differs from the planned pixels"),       # one pixel wrong
    ("shape", "is not .* lines of .* grey pixels"),     # a column short
])
def test_a_band_that_does_not_read_back_right_is_refused_and_nothing_is_left(tmp_path, monkeypatch, capsys, fault,
                                                                         match):
    black = black_of((20, 60, 100, 110), (20, 30, 110, 130))
    assert wb.main(cli(tmp_path, black, extra=["--turn", "33.3"])) == 0
    kept = dict((name, (tmp_path / "out" / name).read_bytes()) for name in os.listdir(str(tmp_path / "out")))
    real = wb.png_bytes

    def spoilt(a):
        a = np.array(a)
        if fault == "flip":
            a = a[::-1]
        elif fault == "pixel":
            a[0, 0] = 255 - a[0, 0]
        else:
            a = a[:, :-1]
        return real(a)

    monkeypatch.setattr(wb, "png_bytes", spoilt)
    capsys.readouterr()
    assert wb.main(cli(tmp_path, black, out="fresh", extra=["--turn", "33.3"])) == 2
    text = capsys.readouterr().out
    assert re.search("Refused: t_01.lbrn2 failed its check: .*" + match, text)
    assert not (tmp_path / "fresh").exists()
    # into a folder that holds an earlier good run: refused, and that run is as it was
    assert wb.main(cli(tmp_path, black, extra=["--turn", "33.3"])) == 2
    assert dict((name, (tmp_path / "out" / name).read_bytes()) for name in os.listdir(str(tmp_path / "out"))) == kept


def test_a_wrong_device_or_a_second_bitmap_fails_the_check(tmp_path):
    job = plan(black_of((20, 60, 100, 110)))
    band, = job.plan["bands"]
    text = job.band_text(band)
    assert wb.verify_band(job, band, text) == int(job.design.sum())
    with pytest.raises(wb.Refused, match="device name"):
        wb.verify_band(job, band, text.replace("Snapmaker 2W IR rotary", "Snapmaker 10W rotary"))
    with pytest.raises(wb.Refused, match="rotary diameter"):
        wb.verify_band(job, band, text.replace('<Diameter Value="20.000"/>', '<Diameter Value="21.000"/>'))
    shape = text[text.index('    <Shape Type="Bitmap"'):text.index("    <Notes")]
    with pytest.raises(wb.Refused, match="one Bitmap on one Image layer"):
        wb.verify_band(job, band, text.replace(shape, shape + shape))
    moved = re.sub(r"<XForm>1 0 0 1 (\S+) (\S+)</XForm>\n    </Shape>\n    <Notes",
                   lambda m: "<XForm>1 0 0 1 %s %.5f</XForm>\n    </Shape>\n    <Notes"
                   % (m.group(1), float(m.group(2)) + job.grid.p), text)
    with pytest.raises(wb.Refused, match="corner"):                     # one line too high
        wb.verify_band(job, band, moved)
    with pytest.raises(wb.Refused, match="does not read back"):
        wb.verify_band(job, band, text[:len(text) // 2])
    with pytest.raises(wb.Refused, match="does not read back|is not .* grey pixels"):
        wb.verify_band(job, band, re.sub(r'Data="[^"]+"', 'Data=""', text))


def test_older_band_files_of_the_same_name_go_and_other_files_stay(tmp_path):
    black = black_of((0, 150, 0, 360))
    wb.write_job(plan(black, band_minutes=1), str(tmp_path))
    many = sorted(os.listdir(str(tmp_path)))
    (tmp_path / "other_01.lbrn2").write_text("someone else's")
    (tmp_path / "t_notes.txt").write_text("keep")
    files = wb.write_job(plan(black, band_minutes=5), str(tmp_path))
    assert len(files) < len(many)
    assert sorted(os.listdir(str(tmp_path))) == sorted(files + ["other_01.lbrn2", "t_notes.txt"])


# -- reading images --------------------------------------------------------------------------------

def test_images_are_read_as_grey_and_transparency_is_refused(tmp_path):
    grey = black_of((10, 20, 30, 60), rows=40, cols=90)
    assert np.array_equal(wb.read_grey(save_png(tmp_path / "grey.png", grey)), grey)
    colour = cv2.cvtColor(grey, cv2.COLOR_GRAY2BGR)
    assert np.array_equal(wb.read_grey(save_png(tmp_path / "colour.png", colour)), grey)
    opaque = cv2.cvtColor(grey, cv2.COLOR_GRAY2BGRA)
    assert np.array_equal(wb.read_grey(save_png(tmp_path / "opaque.png", opaque)), grey)
    clear = opaque.copy()
    clear[0:5, 0:5] = 0                                                 # transparent black: would burn if flattened
    with pytest.raises(wb.Refused, match="transparent"):
        wb.read_grey(save_png(tmp_path / "clear.png", clear))
    (tmp_path / "text.png").write_text("not an image")
    with pytest.raises(wb.Refused, match="not an image"):
        wb.read_grey(str(tmp_path / "text.png"))
    with pytest.raises(wb.Refused, match="cannot read"):
        wb.read_grey(str(tmp_path / "missing.png"))


def test_unreadable_inputs_are_refused_on_the_command_line(tmp_path, capsys):
    argv = cli(tmp_path, black_of((10, 20, 30, 60)))
    (tmp_path / "rotary.json").write_text("{not json")
    assert wb.main(argv) == 2
    assert "Refused: cannot read the record" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


# -- the real job ----------------------------------------------------------------------------------

REAL = pathlib.Path(os.environ.get("OCTOBURN_WRAP_REAL_JOB") or "no-real-job-given")
REAL_FILES = [REAL / "rotary_mug2.json", REAL / "designs" / "05_black_x2.png", REAL / "designs" / "05_gold_x2.png",
              REAL / "job" / "fM2_plan.json", REAL / "job" / "fM2_01.lbrn2"]


@pytest.mark.skipif(not all(f.exists() for f in REAL_FILES), reason="the real job's private files are not here")
def test_the_real_job_comes_out_as_it_was_burned(tmp_path):
    """The two-mug job this tool was written from: same grid, same pixels in every band, same total."""
    record = json.loads(REAL_FILES[0].read_text())
    job = wb.plan_job(record, wb.read_grey(str(REAL_FILES[1])), wb.read_grey(str(REAL_FILES[2])), name="real",
                      folder="/lightburn/jobs", module="2W IR", focus_offset=73.95, art_from=112.0, art_to=275.5,
                      x_shift=3.0, seam=97.5, turn=185.0, speed=1000, power=100, pitch=0.05, row_mm=0.05,
                      zones="3.2,31,126,146")
    g = job.grid
    assert (g.n, g.along) == (4774, 3158) and g.y_origin == 109.0 and g.x_left == 3.0
    assert job.plan["burn_pixels"] == int(job.design.sum()) == 2980422
    assert job.plan["max_g1_per_s"] == 70                               # as the hand-built plan recorded
    # real bands, one or more from every ring: the stored bitmap is what this tool plans for those lines
    zone_of = dict(TOP=0, M1=1, M2=2, M3=3, HEEL=4)
    checked = 0
    for name in ("fM2_01", "fM2_13", "bM2_07", "heel_03", "top_02", "m1_04", "m3_01"):
        made = json.loads((REAL / "job" / ("%s_plan.json" % name.split("_")[0])).read_text())
        path = REAL / "job" / (name + ".lbrn2")
        if not path.exists():
            continue
        band, = [b for b in made["bands"] if b["file"] == name + ".lbrn2"]
        assert made["lines_per_turn"] == g.n and made["pitch"] == g.p and made["along"] == g.along
        stored = bitmap_of(path)[0]
        j0, j1 = band["lines"]
        mine = np.where(job.zone_rows(zone_of[made["zone"]], j0, j1), 0, 255).astype(np.uint8)
        assert stored.shape == mine.shape and np.array_equal(stored, mine), name
        assert band["expect_burn_mm"] == int(round((mine == 0).sum() * g.p))
        checked += 1
    assert checked >= 1
    # and the whole job passes its own checks when written (into pytest's folder, never beside the originals)
    files = wb.write_job(job, str(tmp_path))
    assert len(files) == len(job.plan["bands"]) + 2
    counts = dict((b["file"], int((bitmap_of(tmp_path / b["file"])[0] == 0).sum())) for b in job.plan["bands"][::9])
    assert all(counts[b["file"]] * g.p == pytest.approx(b["expect_burn_mm"], abs=0.5)
               for b in job.plan["bands"][::9])
