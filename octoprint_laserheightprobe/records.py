# coding=utf-8
"""Rotary measurements as things to keep: check one, back it up, name it, bring it back.

Until now a measurement lived in one file (rotary.json) that only the rotary routine wrote. Three
times in November 2026 that file was edited by hand on the printer's computer and OctoPrint
restarted to load it: to clear a stale flag after a home (25 Nov), to install a profile built from
124 probe touches (26 Nov), and to install another mug's record with its wobble measured by camera
(29 Nov). Each of those is now a command that checks the record first, keeps the one it replaces,
and needs no restart:

    check(record)            is this a record the bridge can follow? (raises RecordError)
    with_runout(record, st)  the same record with new runout stations
    Library(folder)          named copies (objects/<name>.json) and dated backups (rotary_backups/)

Plain Python: no OctoPrint, no printer.
"""
from __future__ import absolute_import, division

import copy
import json
import math
import os
import re
import time

from . import rotary_gcode

BACKUPS_KEPT = 30
MAX_RUNOUT_MM = 10.0
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()+-]{0,59}$")


class RecordError(ValueError):
    """A record the bridge must not be given."""


def _num(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) == float("inf"):
        raise RecordError("%s is not a number (%r)" % (what, value))
    return float(value)


def check(record, focus_offset=0.0):
    """Raise RecordError unless the record describes a surface the bridge can follow. Returns a
    short summary dict (diameter, body, runout, profile points, the highest and lowest top)."""
    if not isinstance(record, dict):
        raise RecordError("a rotary record is a JSON object")
    axis = record.get("axis")
    if not isinstance(axis, dict):
        raise RecordError("the record has no axis (the line through the object's top at B0)")
    for key in ("y0", "x0", "z0", "dx_dy", "dz_dy"):
        _num(axis.get(key), "axis." + key)
    if abs(axis["dx_dy"]) > 0.1 or abs(axis["dz_dy"]) > 0.1:
        raise RecordError("the axis slopes more than 10 mm in 100 mm: that is not an object held in a chuck")
    summary = record.get("summary")
    if not isinstance(summary, dict):
        raise RecordError("the record has no summary")
    y_lo, y_hi = _num(summary.get("body_from_y"), "summary.body_from_y"), _num(summary.get("body_to_y"), "summary.body_to_y")
    if not y_hi - y_lo >= 1.0:
        raise RecordError("the body runs from Y%.1f to Y%.1f: it has no length" % (y_lo, y_hi))
    diameter = summary.get("diameter") or (record.get("params") or {}).get("diameter")
    diameter = _num(diameter, "the diameter")
    if not 5.0 <= diameter <= 300.0:
        raise RecordError("a diameter of %.1f mm is not one this rotary holds" % diameter)
    runout = record.get("runout") or []
    if not isinstance(runout, list):
        raise RecordError("runout must be a list of stations")
    worst = 0.0
    for r in runout:
        if not isinstance(r, dict) or "e" not in r:
            continue
        _num(r.get("y"), "a runout station's y")
        e = _num(r.get("e"), "a runout station's e")
        _num(r.get("phase_deg", 0.0), "a runout station's phase_deg")
        if not 0.0 <= e <= MAX_RUNOUT_MM:
            raise RecordError("a runout of %.2f mm at Y%.1f is not plausible (0 to %g)" % (e, r["y"], MAX_RUNOUT_MM))
        worst = max(worst, e)
    profile = record.get("profile")
    if profile is not None:
        if not isinstance(profile, list) or len(profile) < 2:
            raise RecordError("a profile needs at least two [y, radius] points")
        last_y = None
        for point in profile:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                raise RecordError("a profile point is [y, radius]")
            y, r = _num(point[0], "a profile y"), _num(point[1], "a profile radius")
            if not 1.0 <= r <= diameter * 0.6 + 5.0:
                raise RecordError("a profile radius of %.2f mm at Y%.1f does not fit a %.1f mm object" % (r, y, diameter))
            if last_y is not None and y < last_y:
                raise RecordError("the profile's Y values must rise (Y%.2f follows Y%.2f)" % (y, last_y))
            last_y = y
    try:
        surface = rotary_gcode.Surface(record, focus_offset)
        tops = [surface.top(y_lo + (y_hi - y_lo) * i / 24.0, b) for i in range(25) for b in range(0, 360, 30)]
    except Exception as exception:                                   # noqa: BLE001
        raise RecordError("the bridge's surface model cannot be built from this record: %s" % exception)
    if any(t != t or abs(t) == float("inf") for t in tops):
        raise RecordError("the surface model gives a top that is not a number")
    if max(tops) - min(tops) > 120.0:
        raise RecordError("the top varies by %.0f mm over the body: not a surface to follow" % (max(tops) - min(tops)))
    return dict(diameter=round(diameter, 3), body_from_y=y_lo, body_to_y=y_hi, runout_max=round(worst, 3),
                runout_stations=sum(1 for r in runout if isinstance(r, dict) and "e" in r),
                profile_points=len(profile) if profile else 0,
                top_min=round(min(tops), 3), top_max=round(max(tops), 3))


def with_runout(record, stations, note=None, now=None):
    """A copy of record with its runout replaced. stations: [[y, e, phase_deg], ...] or dicts with
    those keys; e is the eccentricity in mm (half the swing) and phase_deg the B at which that
    section's top is highest. Raises RecordError."""
    out = []
    for s in stations or []:
        if isinstance(s, dict):
            y, e, phase = s.get("y"), s.get("e"), s.get("phase_deg", 0.0)
        elif isinstance(s, (list, tuple)) and len(s) == 3:
            y, e, phase = s
        else:
            raise RecordError("a runout station is [y, e, phase_deg]")
        y, e, phase = _num(y, "a station's y"), _num(e, "a station's e"), _num(phase, "a station's phase_deg")
        if not 0.0 <= e <= MAX_RUNOUT_MM:
            raise RecordError("a runout of %.2f mm at Y%.1f is not plausible (0 to %g)" % (e, y, MAX_RUNOUT_MM))
        out.append(dict(y=y, e=round(e, 4), phase_deg=round(phase % 360.0, 2), swing=round(2 * e, 4),
                        spread=round(2 * e, 4), samples=[]))
    out.sort(key=lambda r: r["y"])
    if any(b["y"] - a["y"] < 1e-6 for a, b in zip(out[:-1], out[1:])):
        raise RecordError("two runout stations share a Y")
    new = copy.deepcopy(record)
    new["runout"] = out
    summary = new.setdefault("summary", {})
    swings = [r["swing"] for r in out]
    summary["runout_swing"] = summary["runout_max_spread"] = round(max(swings), 3) if swings else 0.0
    summary["runout_swing_by_y"] = [[r["y"], r["swing"]] for r in out]
    new["runout_note"] = note or "runout set %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(now or time.time()))
    return new


def fit_runout(samples):
    """Eccentricity and phase from the top's height at several B angles: samples [(b_deg, top_z), ...],
    at least three angles spread round the turn. Returns dict(e, phase_deg, mean, residual): the top
    at B is mean + e cos(B - phase). (The least-squares fit of a first harmonic.)"""
    pts = [(math.radians(_num(b, "an angle")), _num(z, "a height")) for b, z in samples]
    if len(pts) < 3:
        raise RecordError("a runout fit needs the top at three angles or more")
    n = float(len(pts))
    # normal equations for z = m + a cos b + c sin b
    sc = sum(math.cos(b) for b, _ in pts)
    ss = sum(math.sin(b) for b, _ in pts)
    scc = sum(math.cos(b) ** 2 for b, _ in pts)
    sss = sum(math.sin(b) ** 2 for b, _ in pts)
    scs = sum(math.cos(b) * math.sin(b) for b, _ in pts)
    sz = sum(z for _, z in pts)
    szc = sum(z * math.cos(b) for b, z in pts)
    szs = sum(z * math.sin(b) for b, z in pts)
    m = [[n, sc, ss], [sc, scc, scs], [ss, scs, sss]]
    v = [sz, szc, szs]
    det = _det3(m)
    if abs(det) < 1e-9:
        raise RecordError("the angles do not spread round the turn enough to fit a runout")
    mean, a, c = [_det3([[v[r] if k == col else m[r][k] for k in range(3)] for r in range(3)]) / det for col in range(3)]
    e = math.hypot(a, c)
    phase = math.degrees(math.atan2(c, a)) % 360.0
    residual = max(abs(z - (mean + a * math.cos(b) + c * math.sin(b))) for b, z in pts)
    return dict(e=round(e, 4), phase_deg=round(phase, 2), mean=round(mean, 4), residual=round(residual, 4))


def _det3(m):
    return (m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1]) - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
            + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]))


def valid_name(name):
    return isinstance(name, str) and bool(_NAME.match(name.strip())) and ".." not in name


class Library(object):
    """Named records and dated backups under the plugin's data folder."""

    def __init__(self, folder, wall=time.time):
        self.folder, self.wall = folder, wall
        self.objects = os.path.join(folder, "objects")
        self.backups = os.path.join(folder, "rotary_backups")

    def _path(self, name):
        if not valid_name(name):
            raise RecordError("a name is 1 to 60 letters, digits, spaces and . _ - ( ) +")
        return os.path.join(self.objects, name.strip() + ".json")

    def backup(self, record, why):
        """Keep the record about to be replaced. Returns the file name (None when there is nothing to keep)."""
        if not record:
            return None
        os.makedirs(self.backups, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.wall()))
        name = "rotary-%s.json" % stamp
        n = 1
        while os.path.exists(os.path.join(self.backups, name)):
            n += 1
            name = "rotary-%s-%d.json" % (stamp, n)
        with open(os.path.join(self.backups, name), "w") as handle:
            json.dump(dict(record, backup=dict(at=self.wall(), why=why)), handle, indent=1)
        kept = sorted(f for f in os.listdir(self.backups) if f.startswith("rotary-") and f.endswith(".json"))
        for old in kept[:-BACKUPS_KEPT]:
            try:
                os.remove(os.path.join(self.backups, old))
            except OSError:
                pass
        return name

    def save(self, name, record, note=None):
        path = self._path(name)
        os.makedirs(self.objects, exist_ok=True)
        with open(path, "w") as handle:
            json.dump(dict(record, library=dict(name=name.strip(), saved=self.wall(), note=note or "")), handle, indent=1)
        return name.strip()

    def load(self, name):
        path = self._path(name)
        if not os.path.exists(path):
            raise RecordError("there is no saved object called %r" % name)
        with open(path, "r") as handle:
            return json.load(handle)

    def forget(self, name):
        path = self._path(name)
        if not os.path.exists(path):
            raise RecordError("there is no saved object called %r" % name)
        os.remove(path)

    def names(self):
        """What is saved, newest first: name, when, diameter, body length, note."""
        out = []
        if not os.path.isdir(self.objects):
            return out
        for f in os.listdir(self.objects):
            if not f.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.objects, f), "r") as handle:
                    r = json.load(handle)
                s = r.get("summary") or {}
                lib = r.get("library") or {}
                out.append(dict(name=f[:-5], saved=lib.get("saved"), note=lib.get("note") or "",
                                diameter=s.get("diameter"), measured=r.get("finished"),
                                body_length=round(s["body_to_y"] - s["body_from_y"], 1)
                                if s.get("body_to_y") is not None and s.get("body_from_y") is not None else None,
                                profile=bool(r.get("profile")), runout=s.get("runout_swing")))
            except (OSError, ValueError, KeyError, TypeError):
                out.append(dict(name=f[:-5], saved=None, note="unreadable", diameter=None, measured=None,
                                body_length=None, profile=False, runout=None))
        out.sort(key=lambda e: e.get("saved") or 0, reverse=True)
        return out
