#!/usr/bin/env python3
"""Raster bands for LightBurn from a wrap image, for a round object in the rotary.

A wrap image is the design unrolled. Its columns are one full turn round the object. Its rows are
surface length, from the end of the art at the higher machine Y (row 0, at --art-to, the chuck's
side) towards the other end (--art-from). The tool cuts the design into bands that LightBurn burns one after another
through OctoBurn's bridge:

    <name>_NN.lbrn2     one band: ONE pass-through bitmap on one Image layer
    <name>_plan.json    the plan for all the bands (format below)
    <name>_preview.png  the planned job, laid out like the wrap image

The canvas is the bridge's. LightBurn X is surface length along the object's crest from machine
Y y_origin (X = arc(y) - arc(y_origin), from the measured profile). LightBurn Y is millimetres
round the object at the record's nominal diameter, and the bridge turns the chuck to B = -Y in
degrees. Seen on the object standing with row 0 at the top, design "right" is LightBurn -Y and
"down" is LightBurn -X. A pixel is square on the canvas: one line of the job is one bitmap row,
and nothing is resampled by LightBurn.

Arguments

    --record FILE       the rotary measurement (the plugin's rotary.json). Required. A file only:
                        this tool never talks to a printer or to the network.
    --module NAME       the laser module, for LightBurn's device name ("Snapmaker NAME rotary via
                        OctoPrint"). Default: the record's "module".
    --focus-offset MM   the module's focus offset, given to the surface model. Default: the
                        record's "focus_offset". The bands do not depend on it.
    --black FILE        the wrap image. Pixels darker than 128 burn at full power.
    --tone FILE         optional second image, same size. Pixels LIGHTER than 127 in this image
                        (white marks the area, the opposite of --black) burn as a 50% chequer.
                        The two images must not claim the same pixel.
    --tone-cell N       the chequer's cell, in job pixels (default 6). The phase comes from the
                        job grid, ((pixel // N) + (line // N)) % 2 == 0, so bands always join.
    --row-mm MM         surface length of one image row (default: art length / rows).
    --art-from Y        machine Y of the art's far end (the last image row). Default: the body's
                        start in the record.
    --art-to Y          machine Y of the art's row 0 end. Default: the body's end in the record.
    --x-shift MM        room before the art for LightBurn's overscan (default 3.0). The bridge is
                        armed with y_origin = art-from - x-shift.
    --seam DEG          the design angle of image column 0 (default 0). Only names angles.
    --turn DEG          turns the whole design round the object: image column 0 is on top at
                        B = turn (default 0).
    --speed MM_MIN      burn speed. Required.
    --power PERCENT     burn power. Required.
    --overscan-percent P  LightBurn's overscan at each end of a line, P percent of the speed in mm/s, in mm
                        (default 2.5). More gives the axis room to reach speed: raise --x-shift to match.
    --pitch MM          line pitch at the widest radius of the art (default 0.05). Lines per turn
                        = round(circumference / (pitch * nominal radius / widest radius)).
    --band-minutes MIN  the longest band (default 5).
    --real FACTOR       real time over the line model (default 0.92). A line takes
                        ((extent * 1.05 + 1) / (speed / 60) * 1.09 + 0.35) * real seconds.
    --zones SPEC        rings of the object burned as separate passes, so that no line sweeps
                        blank surface between two parts of the art. "auto" (default) cuts in the
                        middle of every ring that is blank all the way round and at least
                        --zone-gap wide. "none" is one zone. "3.2,31,126" gives the cuts in mm of
                        surface from the row 0 end. Every cut must lie in a blank ring.
    --zone-gap MM       the narrowest blank ring "auto" cuts in (default 5).
    --skip-burned FILE  a plan file of this tool whose bands carry "state": "done", or the ledger
                        the plugin's Job tab downloads (every plan of the queue). Lines those
                        bands burned are left out, so nothing is burned twice (a second pass burns
                        lighter). Repeatable. A done band counts in every zone its own zone
                        overlaps. A band left "partial", "failed", "interrupted" or "running"
                        is refused until it is settled as done or pending.
    --out DIR           where the files go.
    --name TAG          the first part of every file name.
    --folder PATH       the folder as the LightBurn computer sees it, for the plan (default: the
                        absolute --out).

The plan (version 2)

    {"octoburn_plan": 2, "name", "folder", "mode": "rotary", "module", "y_origin", "diameter",
     "record": {"finished", "diameter"}, "lines_per_turn", "pitch", "x_shift", "along", "speed",
     "power", "seam", "turn", "tone_cell", "zones": [{"name", "from_mm", "to_mm"}],
     "total_seconds", "bands": [{"file", "zone", "zone_mm", "kind": "image", "lines": [j0, j1],
     "seconds", "expect_burn_mm", "y_deg", "x", "b_deg", "max_runs", "state": "pending"}]}

"lines" is a half-open range of job lines. "y_deg" is LightBurn Y, in degrees, of the first and
last line centres. "x" is LightBurn X of the outer edges of the first and last burned pixels.
"expect_burn_mm" is the band's burned pixels times the pitch. It and "seconds" are whole numbers
and never below 1.
"x_shift" is LightBurn X of the bitmap's left edge: --x-shift, or a little more where the surface
slopes between y_origin and --art-from. Also written: "art_from", "art_to", "row_mm",
"max_g1_per_s", "burn_pixels" and "left_out" (lines and pixels left out as already burned).

Checks. The tool leaves nothing behind unless all of them pass:

1. every band file is opened again: one Bitmap, one Image layer, the device name and diameter,
   the bitmap's size and place, and every row equal to the planned pixels;
2. every (zone, line) with artwork is in exactly one band, and the bands together hold exactly the
   design's pixels, less the ones left out as already burned;
3. the busiest 5 mm of any line needs no more than 95 G1 moves a second;
4. the overscan before the first pixel stays on the canvas;
5. no band crosses LightBurn Y 0.

Exit codes: 0 written; 2 refused (the reason is printed, and no file of this run is left).

Needs numpy and OpenCV. The plugin modules come from this checkout.
"""
import argparse
import base64
import json
import math
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

import cv2
import numpy as np

_PLUGIN_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir,
                                            "octoprint_laserheightprobe"))
sys.path.insert(0, _PLUGIN_DIR)
try:
    import lbrn             # noqa: E402
    import rotary_gcode     # noqa: E402
finally:
    sys.path.remove(_PLUGIN_DIR)

PLAN_VERSION = 2
BURNED = ("done",)                                   # band states of a --skip-burned plan: burned,
NOT_BURNED = ("pending", "skipped", "rehearsed")     # not burned (a rehearsal runs with the beam off),
#                                                      and anything else may have burned part of its lines
G1_LIMIT = 95.0              # G1 moves a second: the stream to the printer holds about 90
G1_WINDOW_MM = 5.0           # the rate is judged over the busiest stretch of this length
OVERSCAN_PERCENT = 2.5       # the Image layer's overscan: this percentage of the speed in mm/s, in mm
OVERSCAN_ROOM_MM = 0.6       # the least room kept before the first pixel
CUT_MARGIN_MM = 0.3          # a zone cut needs this much blank ring on each side
STUB_SECONDS = 90.0          # a last band shorter than this joins the band before it
STUB_SHARE = 0.3             # ... but never one longer than this share of --band-minutes
PREVIEW_LONGEST = 2000       # pixels along the preview's longer side
LEFT_OUT_GREY = 160          # the preview's grey for artwork left out as already burned

EXIT_OK, EXIT_REFUSED = 0, 2


class Refused(Exception):
    """The job cannot be built, or a check failed. Nothing is written."""


def _attr(text):
    return escape(str(text), {'"': "&quot;", "\n": "&#10;"})


def _num(value, places=4):
    """A number as short text: 100, 37.5, 109."""
    text = ("%.*f" % (places, float(value))).rstrip("0").rstrip(".")
    return text if text not in ("-0", "") else "0"


def _tidy(value):
    """A whole number as an int, anything else as a float (for the plan)."""
    value = float(value)
    return int(value) if value.is_integer() else value


# -- images ---------------------------------------------------------------------------------------

def read_grey(path):
    """An image file as 8-bit grey, (rows, columns).

    An image with any transparency is refused. Flattened to grey, a transparent pixel is usually
    black, and black burns.
    """
    try:
        raw = np.fromfile(path, np.uint8)
    except OSError as exc:
        raise Refused("cannot read %s (%s)" % (path, exc))
    img = cv2.imdecode(raw, cv2.IMREAD_UNCHANGED) if raw.size else None
    if img is None:
        raise Refused("%s is not an image that OpenCV can read" % path)
    if img.dtype == np.uint16:
        img = (img >> 8).astype(np.uint8)
    if img.dtype != np.uint8:
        raise Refused("%s is not an 8 or 16 bit image" % path)
    if img.ndim == 3 and img.shape[2] in (2, 4):
        if (img[:, :, -1] != 255).any():
            raise Refused("%s has transparent pixels: flatten it onto a plain background first" % path)
        img = img[:, :, :-1]
    if img.ndim == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.shape[2] == 3 else img[:, :, 0]
    return np.ascontiguousarray(img)


def png_bytes(a):
    """An 8-bit grey array as PNG bytes. The same array always gives the same bytes."""
    ok, buf = cv2.imencode(".png", np.ascontiguousarray(a, np.uint8), [cv2.IMWRITE_PNG_COMPRESSION, 9])
    if not ok:
        raise Refused("OpenCV could not encode a PNG")
    return buf.tobytes()


def png_array(data):
    """PNG bytes as an array, exactly as stored."""
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)


# -- the job grid on the object --------------------------------------------------------------------

class Grid(object):
    """Where the job's lines and pixels sit: on the object, on LightBurn's canvas and in the image.

    Line j (0 to n - 1) is LightBurn Y (j + 0.5) * p, burned with the chuck at B = -Y in degrees.
    Pixel i (0 to along - 1) is LightBurn X x_left + (i + 0.5) * p. Pixel 0 is at art_from.
    """

    def __init__(self, record, focus_offset=None, art_from=None, art_to=None, x_shift=3.0, pitch=0.05,
                 seam=0.0, turn=0.0):
        if not isinstance(record, dict):
            raise Refused("the record is not a rotary measurement")
        summary = record.get("summary") or {}
        diameter = summary.get("diameter") or (record.get("params") or {}).get("diameter")
        if not diameter:
            raise Refused("the record has no diameter")
        try:
            surface = rotary_gcode.Surface(record, focus_offset)
        except (KeyError, TypeError, ValueError) as exc:
            raise Refused("the record is not a finished rotary measurement (%s: %s)" % (type(exc).__name__, exc))
        if surface.y_lo is None or surface.y_hi is None:
            raise Refused("the record has no measured body")
        if not pitch > 0:
            raise Refused("the pitch must be more than 0")
        self.surface = surface
        self.diameter = float(diameter)
        self.r_lb = self.diameter / 2.0
        self.circ = math.pi * self.diameter
        self.x_shift, self.seam, self.turn = float(x_shift), float(seam), float(turn)
        self.art_from = float(surface.y_lo if art_from is None else art_from)
        self.art_to = float(surface.y_hi if art_to is None else art_to)
        if not self.art_from < self.art_to:
            raise Refused("art-from (Y%s) must be below art-to (Y%s): LightBurn X grows with machine Y. To burn "
                          "the design the other way up, turn the image by 180 degrees"
                          % (_num(self.art_from), _num(self.art_to)))
        lo, hi = sorted((surface.y_lo, surface.y_hi))
        if self.art_from < lo - 1e-9 or self.art_to > hi + 1e-9:
            raise Refused("the art (machine Y%s to Y%s) leaves the measured body (Y%s to Y%s)"
                          % (_num(self.art_from), _num(self.art_to), _num(lo), _num(hi)))
        self.y_origin = self.art_from - self.x_shift
        self.art_len = self.arc(self.art_to) - self.arc(self.art_from)
        self.x_left = self.lbx_of_y(self.art_from)
        radii = [surface.radius(self.art_from), surface.radius(self.art_to)]
        radii += [r for y, r in (surface.profile or []) if self.art_from <= y <= self.art_to]
        self.r_max = max(radii)
        self.n = int(round(self.circ / (pitch * self.r_lb / self.r_max)))
        if self.n < 1:
            raise Refused("the pitch is wider than the object")
        self.p = self.circ / self.n                 # LightBurn's line interval and the pixel size
        self.along = int(self.art_len // self.p)
        if self.along < 1:
            raise Refused("the art is shorter than one pixel")

    def arc(self, y):
        """Surface length along the crest to machine Y (plain Y without a profile, as the bridge)."""
        return self.surface.arc_at(y) if self.surface.profile else float(y)

    def y_at_arc(self, s):
        return self.surface.y_at_arc(s) if self.surface.profile else float(s)

    def lbx_of_y(self, y):
        """LightBurn X of machine Y: surface length from y_origin."""
        return self.arc(y) - self.arc(self.y_origin)

    def y_of_lbx(self, x):
        """Machine Y of LightBurn X, as the bridge works it out."""
        return self.y_at_arc(self.arc(self.y_origin) + x)

    def phi_of_line(self, j):
        """The design angle of line j, in degrees (the angle of image column 0 is the seam)."""
        a = (-360.0 * (j + 0.5) * self.p / self.circ) % 360.0      # object angle: on top at B = a
        return (a - self.turn + self.seam) % 360.0

    def col_of_line(self, j, columns):
        """The image column that line j burns, for an image of that many columns per turn."""
        return int(((self.phi_of_line(j) - self.seam) % 360.0) / 360.0 * columns) % columns

    def from_row0(self):
        """Each pixel centre's distance along the surface from the row 0 end of the art, in mm."""
        return self.art_len - (np.arange(self.along) + 0.5) * self.p

    def rows_of_pixels(self, rows, row_mm):
        """The image row that each pixel burns."""
        return np.clip((self.from_row0() / row_mm).astype(int), 0, rows - 1)

    def y_deg(self, j):
        """LightBurn Y of the centre of line j, in degrees."""
        return (j + 0.5) * 360.0 / self.n


def design_pixels(grid, black, tone, row_mm, tone_cell=6):
    """The whole job as booleans, [line, pixel]: True burns.

    black and tone are boolean images (rows, columns per turn). A tone area burns as a chequer of
    tone_cell job pixels whose phase comes from the job grid, so it is the same in every band.
    """
    rows, columns = black.shape
    r = grid.rows_of_pixels(rows, row_mm)
    c = np.array([grid.col_of_line(j, columns) for j in range(grid.n)], dtype=np.intp)
    design = black[np.ix_(r, c)].T
    if tone is not None and tone.any():
        i, j = np.arange(grid.along), np.arange(grid.n)
        chequer = ((i[None, :] // tone_cell) + (j[:, None] // tone_cell)) % 2 == 0
        design = design | (tone[np.ix_(r, c)].T & chequer)
    return np.ascontiguousarray(design)


# -- zones -----------------------------------------------------------------------------------------

def blank_rings(art, row_mm, art_len):
    """Runs of image rows that are blank all the way round, as (first row, one past the last), and
    the number of image rows inside the art's length (only those count).

    art is the boolean image of everything that burns.
    """
    rows = min(art.shape[0], int(math.ceil(art_len / row_mm - 1e-9)))
    blank = np.concatenate(([0], (~art[:rows].any(axis=1)).astype(np.int8), [0]))
    edges = np.flatnonzero(np.diff(blank))
    return [(int(a), int(b)) for a, b in zip(edges[::2], edges[1::2])], rows


def parse_zones(spec):
    """--zones as "auto", "none" or a list of cuts in mm."""
    if spec is None:
        return "auto"
    if isinstance(spec, str):
        word = spec.strip().lower()
        if word in ("auto", "none"):
            return word
        try:
            return [float(v) for v in word.split(",") if v.strip()]
        except ValueError:
            raise Refused('--zones is "auto", "none" or cuts in mm such as "3.2,31,126", not "%s"' % spec)
    return [float(v) for v in spec]


def find_zones(art, row_mm, art_len, spec="auto", zone_gap=5.0):
    """The zones as [{"name", "from_mm", "to_mm"}], in mm of surface from the row 0 end.

    Every cut must lie in a ring that is blank all the way round, with CUT_MARGIN_MM to spare on
    each side: a cut through artwork would burn one mark in two passes.
    """
    spec = parse_zones(spec)
    rings, rows = blank_rings(art, row_mm, art_len)
    if spec == "none":
        cuts = []
    elif spec == "auto":                           # never in the blank ring before or after all the art
        cuts = [round((a + b) / 2.0 * row_mm, 3) for a, b in rings
                if a > 0 and b < rows and (b - a) * row_mm >= zone_gap]
    else:
        cuts = list(spec)
        for before, cut in zip([0.0] + cuts, cuts):
            if not before < cut < art_len:
                raise Refused("zone cuts must rise from 0 to the art's length (%s mm): %s mm does not fit"
                              % (_num(art_len, 2), _num(cut)))
    margin = int(math.ceil(CUT_MARGIN_MM / row_mm - 1e-9))
    for cut in cuts:
        row = int(cut / row_mm)
        if art[max(0, row - margin):min(rows, row + margin + 1)].any():
            raise Refused("the zone cut at %s mm goes through artwork: a cut must lie in a ring that is blank "
                          "all the way round, with %s mm clear on each side" % (_num(cut), _num(CUT_MARGIN_MM)))
    edges = [0.0] + cuts + [art_len]
    return [dict(name="Z%d" % (k + 1), from_mm=edges[k], to_mm=edges[k + 1]) for k in range(len(edges) - 1)]


# -- lines and bands -------------------------------------------------------------------------------

def busiest(rows, pitch, speed, window_mm=G1_WINDOW_MM):
    """The most burn/gap changes in any window_mm of any line, as G1 moves a second at speed.

    rows is boolean, one line or [line, pixel].
    """
    on = np.atleast_2d(np.asarray(rows, bool))
    width = on.shape[1]
    w = max(1, int(round(window_mm / pitch)))
    most = 0
    for k in range(0, on.shape[0], 1024):
        part = on[k:k + 1024]
        changes = np.zeros(part.shape, np.int32)
        changes[:, 1:] = part[:, 1:] != part[:, :-1]
        total = np.cumsum(changes, axis=1)
        if w >= width:
            best = total[:, -1]
        else:
            window = total[:, w - 1:].copy()
            window[:, 1:] -= total[:, :-w]
            best = window.max(axis=1)
        most = max(most, int(best.max()) if best.size else 0)
    return most / (window_mm / (speed / 60.0))


def line_seconds(rows, pitch, speed, real=0.92):
    """The seconds each line takes: the head sweeps from its first burned pixel to its last.

    rows is boolean, [line, pixel]. A blank line takes nothing.
    """
    on = np.atleast_2d(np.asarray(rows, bool))
    any_on = on.any(axis=1)
    first = on.argmax(axis=1)
    last = on.shape[1] - 1 - on[:, ::-1].argmax(axis=1)
    ext = (last - first + 1) * pitch
    return np.where(any_on, ((ext * 1.05 + 1.0) / (speed / 60.0) * 1.09 + 0.35) * real, 0.0)


def line_runs(rows):
    """Burn and gap runs in each line: its changes, plus one, plus one more if it starts burning
    (the plan's max_runs is the most in a band)."""
    on = np.atleast_2d(np.asarray(rows, bool))
    return np.count_nonzero(on[:, 1:] != on[:, :-1], axis=1) + on[:, 0].astype(int) + 1


def burn_mm(pixels, pitch):
    """A band's expect_burn_mm: its burned pixels times the pitch, in whole mm and never below 1
    (the queue that runs the plan takes no band with 0 mm)."""
    return max(1, int(round(float(pixels * pitch))))


def overscan_room(speed):
    """The room LightBurn's overscan needs before the first pixel, in mm, at speed in mm/min."""
    return max(OVERSCAN_ROOM_MM, OVERSCAN_PERCENT / 100.0 * speed / 60.0)


def split_bands(lines, seconds, limit, breaks=None):
    """Lines with artwork (ascending) and their seconds -> bands as (first line, one past the last, seconds).

    A band ends before the line that would take it over limit seconds. Blank lines inside a band
    cost nothing, and blank lines between two bands belong to neither. breaks marks lines that no
    band may span (they are already burned). A short last band joins the one before it when the
    two touch.
    """
    bands, start, acc, prev = [], lines[0], 0.0, lines[0] - 1
    for j, t in zip(lines, seconds):
        barred = breaks is not None and j > start and bool(np.any(breaks[prev + 1:j]))
        if j > start and (acc + t > limit or barred):
            bands.append((start, prev + 1, acc))
            start, acc = j, 0.0
        acc += t
        prev = j
    bands.append((start, lines[-1] + 1, acc))
    stub = min(STUB_SECONDS, STUB_SHARE * limit)
    if len(bands) > 1 and bands[-1][2] < stub and bands[-2][1] == bands[-1][0]:
        (s0, _, t0), (_, e1, t1) = bands[-2], bands[-1]
        bands[-2:] = [(s0, e1, t0 + t1)]
    return bands


# -- the job ---------------------------------------------------------------------------------------

class Job(object):
    """A planned job: the grid, every line's pixels, the zones and the plan. No files yet."""

    def __init__(self, grid, design, zones, in_zone, burned, plan, head, tools, device):
        self.grid, self.design, self.zones, self.in_zone, self.burned = grid, design, zones, in_zone, burned
        self.plan, self.head, self.tools, self.device = plan, head, tools, device
        self.name = plan["name"]
        self.zone_report = []                      # per zone: lines, bands, seconds, left out

    def zone_index(self, name):
        names = [z["name"] for z in self.zones]
        if name not in names:
            raise Refused("the plan names zone %r, which the job does not have" % (name,))
        return names.index(name)

    def zone_rows(self, zi, j0, j1):
        """What lines j0 to j1 - 1 burn in zone zi, as booleans [line, pixel]: the design inside
        the zone, with lines that are already burned there left blank."""
        rows = self.design[j0:j1] & self.in_zone[zi]
        rows[self.burned[zi][j0:j1]] = False
        return rows

    def band_rows(self, band):
        """A band's bitmap: 8-bit grey, 0 burns, 255 is blank. Row 0 is the band's first line, which
        burns at the LOWEST LightBurn Y; columns run along +X."""
        j0, j1 = band["lines"]
        return np.where(self.zone_rows(self.zone_index(band["zone"]), j0, j1), 0, 255).astype(np.uint8)

    def band_text(self, band):
        """The .lbrn2 text of one band."""
        g, plan = self.grid, self.plan
        data = self.band_rows(band)
        j0, j1 = band["lines"]
        number = [b["file"] for b in plan["bands"]].index(band["file"]) + 1
        speed, power = plan["speed"], plan["power"]
        layer = ('    <CutSetting_Img type="Image"><index Value="0"/><name Value="%s"/>'
                 '<minPower Value="%s"/><maxPower Value="%s"/><minPower2 Value="%s"/><maxPower2 Value="%s"/>'
                 '<speed Value="%.5f"/><numPasses Value="1"/><interval Value="%.6f"/>'
                 '<angle Value="0"/><bidir Value="1"/><crossHatch Value="0"/><overscan Value="1"/>'
                 '<overscanPercent Value="%s"/><priority Value="0"/><doOutput Value="1"/><runBlower Value="0"/>'
                 '<ditherMode Value="threshold"/><passThrough Value="1"/><negative Value="0"/></CutSetting_Img>'
                 % (_attr("%s %s%% %s" % (self.name, _num(power), _num(speed))), _num(power), _num(power),
                    _num(power), _num(power), speed / 60.0, g.p, _num(OVERSCAN_PERCENT)))
        s = g.surface
        outline = "\n".join([lbrn.rect(lbrn.T1, g.lbx_of_y(s.y_lo), 0.0, g.lbx_of_y(s.y_hi), g.circ),
                             lbrn.rect(lbrn.T1, g.lbx_of_y(g.art_from), 0.0, g.lbx_of_y(g.art_to), g.circ)])
        h, w = data.shape
        width, height = w * g.p, h * g.p
        bitmap = ('    <Shape Type="Bitmap" CutIndex="0" W="%.5f" H="%.5f" Gamma="1" Contrast="0" Brightness="0" '
                  'EnhanceAmount="0" EnhanceRadius="0" EnhanceDenoise="0" File="" SourceHash="0" Data="%s">\n'
                  '        <XForm>1 0 0 1 %.5f %.5f</XForm>\n    </Shape>'
                  % (width, height, base64.b64encode(png_bytes(data)).decode("ascii"),
                     g.x_left + width / 2, j0 * g.p + height / 2))
        note = ("%s %d/%d, zone %s (%s to %s mm from the row 0 end): lines %d-%d of %d (design angle %.1f to "
                "%.1f), about %.0f min. Arm the bridge with y_origin=%s. %s%% at %s mm/min, pre-thresholded: "
                "Pass-Through."
                % (self.name, number, len(plan["bands"]), band["zone"], _num(band["zone_mm"][0], 3),
                   _num(band["zone_mm"][1], 3), j0, j1 - 1, g.n, g.phi_of_line(j0), g.phi_of_line(j1 - 1),
                   band["seconds"] / 60.0, _num(g.y_origin), _num(power), _num(speed)))
        return (self.head + layer + "\n" + self.tools + outline + "\n" + bitmap
                + '\n    <Notes ShowOnLoad="0" Notes="%s"/>\n</LightBurnProject>\n' % _attr(note))

    def preview(self, longest=PREVIEW_LONGEST):
        """The planned job laid out like the wrap image: row 0 end at the top, image columns left to
        right. Black burns; grey is artwork left out as already burned."""
        g = self.grid
        picture = np.full((g.n, g.along), 255, np.uint8)
        for zi in range(len(self.zones)):
            art = self.design & self.in_zone[zi]
            done = self.burned[zi]
            picture[art & ~done[:, None]] = 0
            picture[art & done[:, None]] = LEFT_OUT_GREY
        order = np.argsort([(g.phi_of_line(j) - g.seam) % 360.0 for j in range(g.n)], kind="stable")
        picture = np.ascontiguousarray(picture[order][:, ::-1].T)
        scale = float(longest) / max(picture.shape)
        if scale < 1.0:
            size = (max(1, int(round(picture.shape[1] * scale))), max(1, int(round(picture.shape[0] * scale))))
            picture = cv2.resize(picture, size, interpolation=cv2.INTER_AREA)
        return picture


def _template_parts(record, y_origin, module):
    """The template's text before its tool layers, the tool layers themselves, and the device name."""
    try:
        text, _info = lbrn.rotary_template(record, y_origin=y_origin, module=module)
    except ValueError as exc:
        raise Refused(str(exc))
    a = text.index('    <CutSetting type="Tool">')
    b = text.index("    <Shape") if "    <Shape" in text else text.index("    <Notes")
    return text[:a], text[a:b], ET.fromstring(text).get("DeviceName")


def expand_ledgers(ledgers):
    """The plans to read burned bands from. OctoBurn's ledger download (the Job tab's Ledger button)
    holds every plan of the queue under "plans": it is taken apart into those plans."""
    out = []
    for entry in ledgers or []:
        label, ledger = entry if isinstance(entry, (tuple, list)) else (None, entry)
        if isinstance(ledger, dict) and "bands" not in ledger and isinstance(ledger.get("plans"), list):
            for i, inner in enumerate(ledger["plans"], 1):
                name = inner.get("name") if isinstance(inner, dict) else None
                out.append(("%s, plan %s" % (label or "the ledger", name or i), inner))
        else:
            out.append((label, ledger) if label is not None else ledger)
    return out


def _burned_lines(ledgers, grid, design, zones, in_zone, plan_fields):
    """For each zone, the lines that done bands of the ledgers have burned there.

    A ledger is a plan of this tool, or (label, plan). It must be on this job's grid: a line number
    means nothing on another. A band that is neither done nor plainly not burned (running, failed,
    partial, interrupted) is refused: nobody knows which of its lines are burned.
    A done band counts in every zone its own zone overlaps. If such a zone
    reaches beyond the done band's zone and holds artwork there on the done lines, the job is
    refused: marking those lines as burned would leave that artwork out for good.
    """
    burned = [np.zeros(grid.n, bool) for _ in zones]
    from_row0 = grid.from_row0()
    for entry in expand_ledgers(ledgers):
        label, ledger = entry if isinstance(entry, (tuple, list)) else (None, entry)
        if not isinstance(ledger, dict) or ledger.get("octoburn_plan") != PLAN_VERSION:
            raise Refused("%s is not a version %d plan of this tool" % (label or "a --skip-burned file", PLAN_VERSION))
        label = label or "plan %s" % ledger.get("name")
        there_record = (ledger.get("record") or {}).get("finished")
        here_record = (plan_fields.get("record") or {}).get("finished")
        if there_record is not None and here_record is not None and abs(float(there_record) - float(here_record)) > 1e-3:
            raise Refused("%s was burned on another measurement of the object (not the --record given): another "
                          "clamping, so its burned lines are not where this job's lines are" % label)
        for key in ("lines_per_turn", "pitch", "turn", "y_origin", "x_shift", "along"):
            here, there = plan_fields[key], ledger.get(key)
            if isinstance(there, bool) or not isinstance(there, (int, float)) or abs(there - here) > 1e-9:
                raise Refused("%s was made on another grid (%s is %s there, %s here): its line numbers do not fit "
                              "this job" % (label, key, there, here))
        for band in ledger.get("bands") or []:
            state = band.get("state") or "pending"
            if state in NOT_BURNED:
                continue
            if state not in BURNED:
                raise Refused("%s: band %s is \"%s\": it may have burned some of its lines. Settle it as done or "
                              "pending first, so that no line is burned twice or left out"
                              % (label, band.get("file"), state))
            try:
                j0, j1 = int(band["lines"][0]), int(band["lines"][1])
                a, b = float(band["zone_mm"][0]), float(band["zone_mm"][1])
            except (KeyError, IndexError, TypeError, ValueError):
                raise Refused("%s: band %s has no lines or zone_mm" % (label, band.get("file")))
            if not 0 <= j0 < j1 <= grid.n:
                raise Refused("%s: band %s has lines outside the turn" % (label, band.get("file")))
            its_zone = (from_row0 >= a) & (from_row0 < b)
            for zi, zone in enumerate(zones):
                if not (a < zone["to_mm"] and zone["from_mm"] < b):
                    continue
                beyond = in_zone[zi] & ~its_zone
                if beyond.any() and design[j0:j1][:, beyond].any():
                    raise Refused("%s: done band %s burned zone %s to %s mm, which covers only part of zone %s "
                                  "(%s to %s mm). Use the same zone cuts as that plan"
                                  % (label, band.get("file"), _num(a, 3), _num(b, 3), zone["name"],
                                     _num(zone["from_mm"], 3), _num(zone["to_mm"], 3)))
                burned[zi][j0:j1] = True
    return burned


def plan_job(record, black, tone=None, name="wrap", folder="", module=None, focus_offset=None, art_from=None,
             art_to=None, x_shift=3.0, row_mm=None, seam=0.0, turn=0.0, speed=None, power=None, pitch=0.05,
             band_minutes=5.0, real=0.92, tone_cell=6, zones="auto", zone_gap=5.0, burned=()):
    """Plan the whole job in memory and run every check that needs no file. Returns a Job.

    record is the measurement as a dict. black and tone are 8-bit grey images (rows, columns):
    black burns where it is darker than 128, tone marks the chequer where it is lighter than 127.
    burned is a list of earlier plans (dicts, or (label, dict)) whose done bands are left out.
    The other arguments are the command line's (see the module docstring).
    """
    if speed is None or power is None or not speed > 0 or not 0 < power <= 100:
        raise Refused("give a speed above 0 mm/min and a power between 0 and 100 percent")
    if not band_minutes > 0 or not real > 0 or int(tone_cell) < 1 or not zone_gap > 0:
        raise Refused("band-minutes, real and zone-gap must be more than 0, and tone-cell at least 1")
    if not name or re.search(r"[^A-Za-z0-9._-]", name) or name.startswith("."):
        raise Refused("the name may hold letters, digits, dot, dash and underscore only, and not start with a dot")
    module = module or (record.get("module") if isinstance(record, dict) else None)
    if not module:
        raise Refused("no module: give --module (the record does not name one)")
    if focus_offset is None and isinstance(record, dict):
        focus_offset = record.get("focus_offset")
    tone_cell = int(tone_cell)

    black = np.asarray(black)
    if black.ndim != 2 or black.dtype != np.uint8 or (tone is not None and np.asarray(tone).dtype != np.uint8):
        raise Refused("the images must be 8-bit grey: rows by columns")
    black_mask = black < 128
    if tone is None:
        tone_mask = np.zeros(black_mask.shape, bool)
    else:
        tone = np.asarray(tone)
        if tone.shape != black.shape:
            raise Refused("the tone image is %d x %d (columns x rows) and the black image is %d x %d: they must match"
                          % (tone.shape[1], tone.shape[0], black.shape[1], black.shape[0]))
        tone_mask = tone > 127
        both = int((tone_mask & black_mask).sum())
        if both:
            raise Refused("the black and tone images overlap on %d pixel(s): a pixel is black or tone, not both"
                          % both)
    art = black_mask | tone_mask
    rows = art.shape[0]

    grid = Grid(record, focus_offset, art_from, art_to, x_shift, pitch, seam, turn)
    row_mm = grid.art_len / rows if row_mm is None else float(row_mm)
    if not row_mm > 0:
        raise Refused("row-mm must be more than 0")
    if rows * row_mm < grid.art_len - 1e-6:
        raise Refused("the image is too short: %d rows of %s mm are %s mm, and the art is %s mm long"
                      % (rows, _num(row_mm, 6), _num(rows * row_mm, 3), _num(grid.art_len, 3)))
    room = overscan_room(speed)
    if grid.x_left - room <= 0:
        raise Refused("the art starts at LightBurn X %s mm and the overscan needs %s mm before it: the head would "
                      "leave the canvas. Raise --x-shift" % (_num(grid.x_left, 3), _num(room, 3)))
    head, tools, device = _template_parts(record, grid.y_origin, module)

    design = design_pixels(grid, black_mask, tone_mask, row_mm, tone_cell)
    zone_list = find_zones(art, row_mm, grid.art_len, zones, zone_gap)
    from_row0 = grid.from_row0()
    in_zone = []
    for k, zone in enumerate(zone_list):          # the first and last zone are open-ended: every pixel is in one
        inside = np.ones(grid.along, bool)
        if k > 0:
            inside &= from_row0 >= zone["from_mm"]
        if k < len(zone_list) - 1:
            inside &= from_row0 < zone["to_mm"]
        in_zone.append(inside)
    if not (np.sum(in_zone, axis=0) == 1).all():
        raise Refused("the zones do not share the pixels out one each (a fault in this tool)")

    plan = dict([
        ("octoburn_plan", PLAN_VERSION), ("name", name), ("folder", folder), ("mode", "rotary"), ("module", module),
        ("y_origin", grid.y_origin), ("diameter", grid.diameter),
        ("record", dict(finished=record.get("finished"), diameter=grid.diameter)),
        ("lines_per_turn", grid.n), ("pitch", grid.p), ("x_shift", grid.x_left), ("along", grid.along),
        ("speed", _tidy(speed)), ("power", _tidy(power)), ("seam", grid.seam), ("turn", grid.turn),
        ("tone_cell", tone_cell), ("zones", zone_list), ("total_seconds", 0),
        ("art_from", grid.art_from), ("art_to", grid.art_to), ("row_mm", row_mm), ("max_g1_per_s", 0),
        ("burn_pixels", 0), ("left_out", dict(lines=0, pixels=0)), ("bands", [])])
    burned_by_zone = _burned_lines(burned, grid, design, zone_list, in_zone, plan)
    job = Job(grid, design, zone_list, in_zone, burned_by_zone, plan, head, tools, device)

    rate, bands = 0.0, plan["bands"]
    for zi, zone in enumerate(zone_list):
        pixels = design & in_zone[zi]
        has_art = pixels.any(axis=1)
        done = has_art & burned_by_zone[zi]
        chosen = np.flatnonzero(has_art & ~burned_by_zone[zi])
        report = dict(name=zone["name"], lines=int(len(chosen)), bands=0, seconds=0,
                      left_out_lines=int(done.sum()), left_out_pixels=int(pixels[done].sum()))
        job.zone_report.append(report)
        plan["left_out"]["lines"] += report["left_out_lines"]
        plan["left_out"]["pixels"] += report["left_out_pixels"]
        if not len(chosen):
            continue
        lines = pixels[chosen]
        rate = max(rate, busiest(lines, grid.p, speed))
        seconds = line_seconds(lines, grid.p, speed, real)
        for j0, j1, secs in split_bands(chosen.tolist(), seconds.tolist(), band_minutes * 60.0,
                                        breaks=burned_by_zone[zi]):
            data = pixels[j0:j1]
            used = np.flatnonzero(data.any(axis=0))
            with_art = data[data.any(axis=1)]
            band = dict([
                ("file", "%s_%02d.lbrn2" % (name, len(bands) + 1)), ("zone", zone["name"]),
                ("zone_mm", [zone["from_mm"], zone["to_mm"]]), ("kind", "image"), ("lines", [int(j0), int(j1)]),
                ("seconds", max(1, int(round(secs)))), ("expect_burn_mm", burn_mm(int(data.sum()), grid.p)),
                ("y_deg", [round(grid.y_deg(j0), 4), round(grid.y_deg(j1 - 1), 4)]),
                ("x", [round(grid.x_left + int(used[0]) * grid.p, 4),
                       round(grid.x_left + (int(used[-1]) + 1) * grid.p, 4)]),
                ("b_deg", [round(-360.0 * j1 / grid.n, 4) + 0.0, round(-360.0 * j0 / grid.n, 4) + 0.0]),
                ("max_runs", int(line_runs(with_art).max())), ("state", "pending")])
            bands.append(band)
            plan["burn_pixels"] += int(data.sum())
            report["bands"] += 1
            report["seconds"] += band["seconds"]
    if not bands:
        raise Refused("nothing to burn: the image is blank%s"
                      % (", or every line is already burned" if plan["left_out"]["lines"] else ""))
    if rate > G1_LIMIT:
        raise Refused("a line needs %.0f G1 moves a second at %s mm/min, and the stream holds %.0f: burn slower, "
                      "or use a coarser pattern" % (rate, _num(speed), G1_LIMIT))
    plan["max_g1_per_s"] = int(round(rate))
    plan["total_seconds"] = sum(b["seconds"] for b in bands)
    check_coverage(job)
    return job


# -- checks ----------------------------------------------------------------------------------------

def check_coverage(job, plan=None, pixels=None):
    """Refuse a plan that misses a line, burns one twice or does not hold exactly the design.

    Over the whole plan, every (zone, line) that carries artwork must be in exactly one band, no
    line that is already burned may be in any, no band may leave the turn (a bitmap cannot cross
    LightBurn Y 0), and the bands' pixels must add up to the design's, less the pixels left out as
    already burned. pixels maps each band's file to the burned pixels counted in the written
    bitmap; without it they are counted from the job. Returns the number of pixels.
    """
    plan = job.plan if plan is None else plan
    g = job.grid
    cover = [np.zeros(g.n, np.int32) for _ in job.zones]
    ends, total = {}, 0
    for number, band in enumerate(plan["bands"], 1):
        zi = job.zone_index(band.get("zone"))
        j0, j1 = band["lines"]
        if band["file"] != "%s_%02d.lbrn2" % (plan["name"], number):
            raise Refused("band %d is called %s: the files must be numbered in order" % (number, band["file"]))
        if not 0 <= j0 < j1 <= g.n:
            raise Refused("%s: lines %d to %d leave the turn (0 to %d). A band may not cross LightBurn Y 0"
                          % (band["file"], j0, j1, g.n))
        if ends and zi < max(ends):
            raise Refused("%s: the bands must go zone by zone" % band["file"])
        if j0 < ends.get(zi, 0):
            raise Refused("%s: line %d is in two bands of zone %s, or the bands are out of order"
                          % (band["file"], j0, band["zone"]))
        ends[zi] = j1
        cover[zi][j0:j1] += 1
        count = int(job.zone_rows(zi, j0, j1).sum()) if pixels is None else int(pixels[band["file"]])
        if band["expect_burn_mm"] != burn_mm(count, g.p):
            raise Refused("%s: the plan expects %s mm of burn and its pixels make %d mm"
                          % (band["file"], band["expect_burn_mm"], burn_mm(count, g.p)))
        total += count
    design_total, left_out = 0, 0
    for zi, zone in enumerate(job.zones):
        art = job.design & job.in_zone[zi]
        has_art = art.any(axis=1)
        done = job.burned[zi]
        design_total += int(art.sum())
        left_out += int(art[done].sum())
        missing = np.flatnonzero(has_art & ~done & (cover[zi] == 0))
        double = np.flatnonzero(cover[zi] > 1)
        again = np.flatnonzero(done & (cover[zi] > 0))
        for lines, what in ((missing, "carry artwork and are in no band"), (double, "are in two bands"),
                            (again, "are already burned and are in a band again")):
            if len(lines):
                raise Refused("zone %s: %d line(s) %s (first: %s)"
                              % (zone["name"], len(lines), what, ", ".join(str(j) for j in lines[:6])))
    if design_total != int(job.design.sum()):
        raise Refused("the zones hold %d pixels and the design %d (a fault in this tool)"
                      % (design_total, int(job.design.sum())))
    if total != design_total - left_out:
        raise Refused("the bands hold %d pixels; the design has %d, less %d left out as already burned"
                      % (total, design_total, left_out))
    return total


def read_band(text):
    """What a band file holds, for the checks: the device, the diameter, how many bitmaps and Image
    layers, and the first bitmap's size, centre and rows."""
    root = ET.fromstring(text)
    bitmaps = [s for s in root.iter("Shape") if s.get("Type") == "Bitmap"]
    diameter = root.find("GantryRotaryConfig/Diameter")
    found = dict(device=root.get("DeviceName"), diameter=None if diameter is None else diameter.get("Value"),
                 bitmaps=len(bitmaps), image_layers=len(list(root.iter("CutSetting_Img"))),
                 other_layers=[c.get("type") for c in root.iter("CutSetting")])
    if bitmaps:
        shape = bitmaps[0]
        xform = (shape.findtext("XForm") or "").split()
        found.update(w=float(shape.get("W")), h=float(shape.get("H")), xform=[float(v) for v in xform],
                     rows=png_array(base64.b64decode(shape.get("Data") or "")))
    return found


def verify_band(job, band, text):
    """Check one written band against the job. Returns its burned pixel count."""
    g = job.grid

    def bad(why):
        return Refused("%s failed its check: %s" % (band["file"], why))

    try:
        found = read_band(text)
    except (ET.ParseError, ValueError, TypeError, cv2.error) as exc:
        raise bad("it does not read back as a LightBurn project (%s)" % exc)
    if not job.device or found["device"] != job.device:
        raise bad("the device name is %r, not %r" % (found["device"], job.device))
    if found["diameter"] != "%.3f" % g.diameter:
        raise bad("the rotary diameter is %s, not %.3f" % (found["diameter"], g.diameter))
    if found["bitmaps"] != 1 or found["image_layers"] != 1 or set(found["other_layers"]) - {"Tool"}:
        raise bad("it must hold one Bitmap on one Image layer, and tool layers besides (found %d bitmap(s), %d "
                  "Image layer(s))" % (found["bitmaps"], found["image_layers"]))
    j0, j1 = band["lines"]
    rows, want = found["rows"], job.band_rows(band)
    if rows is None or rows.dtype != np.uint8 or rows.ndim != 2 or rows.shape != (j1 - j0, g.along):
        raise bad("the bitmap is not %d lines of %d grey pixels" % (j1 - j0, g.along))
    if not np.array_equal(rows, want):
        line = j0 + int(np.flatnonzero((rows != want).any(axis=1))[0])
        raise bad("line %d of the bitmap differs from the planned pixels" % line)
    xform = found["xform"]
    if len(xform) != 6 or xform[:4] != [1.0, 0.0, 0.0, 1.0]:
        raise bad("the bitmap is scaled or turned")
    w, h, cx, cy = found["w"], found["h"], xform[4], xform[5]
    if abs(w - g.along * g.p) > 1e-3 or abs(h - (j1 - j0) * g.p) > 1e-3:
        raise bad("the bitmap is %.4f x %.4f mm, not %.4f x %.4f" % (w, h, g.along * g.p, (j1 - j0) * g.p))
    x0, x1, y0 = cx - w / 2, cx + w / 2, cy - h / 2
    if abs(y0 - j0 * g.p) > 1e-3 or abs(x0 - g.x_left) > 1e-3:
        raise bad("the bitmap's corner is at X%.4f Y%.4f, not X%.4f Y%.4f" % (x0, y0, g.x_left, j0 * g.p))
    if abs(g.y_of_lbx(x0) - g.art_from) > 1e-3 or g.y_of_lbx(x1) > g.art_to + 1e-3:
        raise bad("the bitmap spans machine Y%.3f to Y%.3f, not the art's Y%.3f to Y%.3f"
                  % (g.y_of_lbx(x0), g.y_of_lbx(x1), g.art_from, g.art_to))
    if y0 < -1e-3 or y0 + h > g.circ + 1e-3:
        raise bad("the bitmap crosses LightBurn Y 0")
    if x0 - overscan_room(job.plan["speed"]) <= 0:
        raise bad("the overscan would leave the canvas")
    return int((rows == 0).sum())


# -- files -----------------------------------------------------------------------------------------

def plan_text(plan):
    return json.dumps(plan, indent=1) + "\n"


def _band_files(folder, name):
    pattern = re.compile(r"^%s_\d{2,}\.lbrn2$" % re.escape(name))
    return sorted(f for f in os.listdir(folder) if pattern.match(f))


def write_job(job, out_dir):
    """Write the bands, the plan and the preview into out_dir, and return the file names.

    A plan without a folder gets the absolute out_dir as its folder.
    Everything is written to a scratch folder inside out_dir first and checked there: every band is
    opened again and the coverage is counted from the written bitmaps. Only then do the files move
    into place, and older band files of the same name go. If a check fails, the scratch folder is
    removed and out_dir is as it was. A plan of the same name with bands that are not pending is
    never replaced: it is the record of what has been burned.
    """
    name, plan = job.name, job.plan
    out_dir = os.path.abspath(out_dir)
    plan_name = "%s_plan.json" % name
    if not plan.get("folder"):
        plan["folder"] = out_dir
    made = not os.path.isdir(out_dir)
    try:
        if made:
            os.makedirs(out_dir)
        old = os.path.join(out_dir, plan_name)
        if os.path.exists(old):
            try:
                with open(old, encoding="utf-8") as handle:
                    states = set(b.get("state") for b in json.load(handle).get("bands") or [])
            except (OSError, ValueError, AttributeError):
                raise Refused("%s exists and is not a plan this tool can read: it is not replaced" % old)
            if states - {"pending"}:
                raise Refused("%s has bands that are not pending: it is the record of what is burned and is not "
                              "replaced. Use another --name, and give that plan to --skip-burned" % old)
        stage = tempfile.mkdtemp(prefix=".%s_" % name, dir=out_dir)
    except (Refused, OSError) as exc:
        if made and os.path.isdir(out_dir) and not os.listdir(out_dir):
            os.rmdir(out_dir)
        raise exc if isinstance(exc, Refused) else Refused("cannot write to %s (%s)" % (out_dir, exc))
    placed = []
    try:
        files = []
        for band in plan["bands"]:
            with open(os.path.join(stage, band["file"]), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(job.band_text(band))
            files.append(band["file"])
        with open(os.path.join(stage, plan_name), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(plan_text(plan))
        with open(os.path.join(stage, "%s_preview.png" % name), "wb") as handle:
            handle.write(png_bytes(job.preview()))
        files += [plan_name, "%s_preview.png" % name]

        pixels = {}
        for band in plan["bands"]:                 # open every band again
            with open(os.path.join(stage, band["file"]), encoding="utf-8") as handle:
                pixels[band["file"]] = verify_band(job, band, handle.read())
        with open(os.path.join(stage, plan_name), encoding="utf-8") as handle:
            check_coverage(job, json.load(handle), pixels)

        for stale in _band_files(out_dir, name):
            if stale not in files:
                os.remove(os.path.join(out_dir, stale))
        for f in files:
            os.replace(os.path.join(stage, f), os.path.join(out_dir, f))
            placed.append(f)
        return files
    except (Refused, OSError, ValueError) as exc:
        for f in placed:
            try:
                os.remove(os.path.join(out_dir, f))
            except OSError:
                pass
        raise exc if isinstance(exc, Refused) else Refused("could not write the job (%s)" % exc)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if made and os.path.isdir(out_dir) and not os.listdir(out_dir):
            os.rmdir(out_dir)


def summary(job):
    """A short account of the job for a person."""
    g, plan = job.grid, job.plan
    out = ["grid: %d lines per turn, pitch %.5f mm; %d pixels along (%.2f mm, machine Y%.2f to Y%.2f)"
           % (g.n, g.p, g.along, g.along * g.p, g.art_from, g.y_of_lbx(g.x_left + g.along * g.p)),
           'LightBurn: X %.2f to %.2f, device "%s", diameter %.3f. Arm the bridge with y_origin %s'
           % (g.x_left, g.x_left + g.along * g.p, job.device, g.diameter, _num(g.y_origin)),
           "zones (mm of surface from the row 0 end):"]
    for zone, rep in zip(job.zones, job.zone_report):
        line = ("  %s %s to %s: %d line(s), %d band(s), %.1f min"
                % (zone["name"], _num(zone["from_mm"], 3), _num(zone["to_mm"], 3), rep["lines"], rep["bands"],
                   rep["seconds"] / 60.0))
        if rep["left_out_lines"]:
            line += "; left out as already burned: %d line(s), %d pixel(s)" % (rep["left_out_lines"],
                                                                               rep["left_out_pixels"])
        out.append(line)
    if plan["left_out"]["lines"]:
        out.append("left out as already burned: %d line(s), %d pixel(s) in all"
                   % (plan["left_out"]["lines"], plan["left_out"]["pixels"]))
    out.append("busiest line: %d G1 moves a second (the limit is %.0f)" % (plan["max_g1_per_s"], G1_LIMIT))
    out.append("%d band(s), %.1f min of burning, %.1f m of burn, %d pixels: %s at %s%%, %s mm/min"
               % (len(plan["bands"]), plan["total_seconds"] / 60.0, plan["burn_pixels"] * g.p / 1000.0,
                  plan["burn_pixels"], plan["module"], _num(plan["power"]), _num(plan["speed"])))
    return "\n".join(out)


# -- main ------------------------------------------------------------------------------------------

def _load_json(path, what):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise Refused("cannot read the %s %s (%s)" % (what, path, exc))


def build_parser():
    parser = argparse.ArgumentParser(
        description="Cut a wrap image into LightBurn raster bands for a round object in the rotary, with one plan "
                    "file for all of them. Every band is checked before anything is left in --out.")
    parser.add_argument("--record", required=True, help="the rotary measurement (the plugin's rotary.json)")
    parser.add_argument("--module", help='the laser module, for the LightBurn device name, such as "2W IR" '
                        "(default: the record's module)")
    parser.add_argument("--focus-offset", type=float, help="the module's focus offset in mm, for the surface model "
                        "(default: the record's; the bands do not depend on it)")
    parser.add_argument("--black", required=True, help="the wrap image: columns are one turn, rows are surface "
                        "length from the --art-to end; pixels darker than 128 burn at full power")
    parser.add_argument("--tone", help="a second image of the same size: pixels LIGHTER than 127 (white marks the "
                        "area, the opposite of --black) burn as a 50%% chequer; it may not overlap --black")
    parser.add_argument("--tone-cell", type=int, default=6, help="the chequer's cell in job pixels, phase from the "
                        "job grid (default: %(default)s)")
    parser.add_argument("--row-mm", type=float, help="mm of surface per image row (default: art length / rows)")
    parser.add_argument("--art-from", type=float, help="machine Y of the art's far end, the last image row "
                        "(default: the start of the body in the record)")
    parser.add_argument("--art-to", type=float, help="machine Y of the art's row 0 end "
                        "(default: the end of the body in the record)")
    parser.add_argument("--x-shift", type=float, default=3.0, help="room before the art for LightBurn's overscan, "
                        "in mm; y_origin = art-from - x-shift (default: %(default)s)")
    parser.add_argument("--seam", type=float, default=0.0, help="the design angle of image column 0, in degrees "
                        "(default: %(default)s)")
    parser.add_argument("--turn", type=float, default=0.0, help="turn the whole design round the object: image "
                        "column 0 is on top at B = turn, in degrees (default: %(default)s)")
    parser.add_argument("--speed", type=float, required=True, help="burn speed in mm/min")
    parser.add_argument("--overscan-percent", type=float, default=OVERSCAN_PERCENT, help="LightBurn's overscan, "
                        "this percentage of the speed in mm/s, in mm, at each end of a line; more room to reach speed "
                        "(default: %(default)s)")
    parser.add_argument("--power", type=float, required=True, help="burn power in percent")
    parser.add_argument("--pitch", type=float, default=0.05, help="line pitch in mm at the widest radius of the "
                        "art (default: %(default)s)")
    parser.add_argument("--band-minutes", type=float, default=5.0, help="the longest band, in minutes "
                        "(default: %(default)s)")
    parser.add_argument("--real", type=float, default=0.92, help="real time over the line time model "
                        "(default: %(default)s)")
    parser.add_argument("--zones", default="auto", help='rings burned as separate passes: "auto" cuts in the middle '
                        'of every blank ring at least --zone-gap wide, "none" is one zone, or cuts in mm of surface '
                        'from the row 0 end such as "3.2,31,126" (default: %(default)s)')
    parser.add_argument("--zone-gap", type=float, default=5.0, help="the narrowest blank ring that --zones auto "
                        "cuts in, in mm (default: %(default)s)")
    parser.add_argument("--skip-burned", action="append", default=[], metavar="PLAN", help="a plan file of this "
                        'tool: lines in its bands with "state": "done" are left out, so nothing burns twice '
                        "(repeatable)")
    parser.add_argument("--out", required=True, help="the folder for the band files, the plan and the preview")
    parser.add_argument("--name", required=True, help="the first part of every file name: NAME_01.lbrn2, "
                        "NAME_plan.json, NAME_preview.png")
    parser.add_argument("--folder", help="the folder as the LightBurn computer sees it, recorded in the plan "
                        "(default: the absolute --out)")
    return parser


def main(argv=None):
    global OVERSCAN_PERCENT
    args = build_parser().parse_args(argv)
    if not 0 < args.overscan_percent <= 50:
        print("Refused: --overscan-percent must be above 0 and at most 50"); return 2
    OVERSCAN_PERCENT = args.overscan_percent
    out_dir = os.path.abspath(args.out)
    try:
        record = _load_json(args.record, "record")
        black = read_grey(args.black)
        tone = read_grey(args.tone) if args.tone else None
        burned = [(path, _load_json(path, "plan")) for path in args.skip_burned]
        job = plan_job(record, black, tone, name=args.name, folder=args.folder or out_dir, module=args.module,
                       focus_offset=args.focus_offset, art_from=args.art_from, art_to=args.art_to,
                       x_shift=args.x_shift, row_mm=args.row_mm, seam=args.seam, turn=args.turn, speed=args.speed,
                       power=args.power, pitch=args.pitch, band_minutes=args.band_minutes, real=args.real,
                       tone_cell=args.tone_cell, zones=args.zones, zone_gap=args.zone_gap, burned=burned)
        files = write_job(job, out_dir)
    except Refused as exc:
        print("Refused: %s" % exc)
        print("Result: nothing written.")
        return EXIT_REFUSED
    print(summary(job))
    print("Result: wrote %d band file(s), %s and %s in %s" % (len(files) - 2, files[-2], files[-1], out_dir))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
