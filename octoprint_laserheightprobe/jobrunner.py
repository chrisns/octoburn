# coding=utf-8
"""The job queue: burn a list of LightBurn files one after another, each checked before and after.

A long rotary job is cut into bands, one LightBurn file each (five minutes or so), so it can stop
between bands and carry on later. Two mugs were burned that way in November 2026 with shell scripts
watching every step (236 bands, 17 hours of beam). This module is those scripts as one tested state
machine inside the plugin. What they learned, and what the runner therefore does:

* Before every band: the printer answers, the laser is on the head (not lying beside it with its
  cable in), the door is shut, the measurement the job was built on is still the one in force,
  LightBurn answers and is idle. Anything else holds the queue with the reason.
* The laser is armed for that band only (its time and a half, plus eight minutes) and disarmed on
  every way out: done, held, failed, stopped.
* LightBurn must confirm the file is loaded before Start is sent. A Start that lands on the old
  file either does nothing or burns the last band again (2026-11-28 15:53, 2026-11-29 15:54).
  Start is sent once more only when LightBurn says it is idle and nothing has reached the bridge.
* After every band the burn the bridge recorded is compared with the plan: its length, where it
  sat round the object (to a fraction of a line) and where along it. A band that burned somewhere
  else, or burned short, holds the queue and is not marked done.
* A band is burned once. The ledger (which bands are done, and what each really burned) is kept on
  disk and tied to the measurement, so a restart, a new measurement or a moved object cannot lead
  to a second pass or a pass in the wrong place. After a restart the queue comes back held.
* Hold now (at the next band's start), hold at a time (no band is started that would end after
  it), start at a time, stop now (beam off at once; that band is marked part burned).

Pure logic: the printer, the bridge, LightBurn and the clock are handed in (`io`), so the whole
thing runs in the tests against fakes and against the logs of the real jobs.
"""
from __future__ import absolute_import, division

import re
import threading
import time

VERSION = 2
KEEP_EVENTS = 300

# what LightBurn's raster and the bridge's burn record agree to (measured over 236 bands)
IMAGE_MM_TOLERANCE = 0.01          # an image band's burn length: within 1 % (or 2 mm) of the plan
IMAGE_MM_FLOOR = 2.0
VECTOR_MM_RANGE = (0.90, 1.25)     # a vector fill: the bridge counts about 1.11 times the path length
LINE_ON_PLACE = 0.7                # lines: LightBurn sets an image on line centres or half a line lower
LINE_ONE_OFF = 1.6                 # up to here the band sat one line off (a note, not a stop)
X_TOLERANCE_MM = 0.15

ARM_FACTOR, ARM_EXTRA_MIN = 1.5, 8.0
START_WAIT_S = 48.0                # how long a Start may take to reach the bridge
LOAD_TRIES = 3
BUSY_WAIT_S = 60.0                 # LightBurn busy before a band: wait this long for it
LOADED_WAIT_S = 120.0
ENTRY_WAIT_S = 45.0                # after the bridge goes idle: the burn record follows within this
POLL_S = 2.0

BAND_STATES = ("pending", "running", "done", "failed", "partial", "interrupted", "skipped", "rehearsed")
# A plan that comes back with states (a ledger loaded again): what is settled stays settled, and what
# may be part burned stays in doubt. It never turns into "to burn" by being reloaded (a second pass).
_LOADED_STATE = dict(done="done", skipped="skipped", failed="failed", partial="partial",
                     interrupted="interrupted", running="interrupted", rehearsed="pending", pending="pending")
FINAL = ("done", "skipped")
_FILE = re.compile(r"^[^/\\:*?\"<>|\x00-\x1f]+\.lbrn2?$", re.I)


class PlanError(ValueError):
    """A plan the runner will not take."""


class JobHold(Exception):
    """Stop the queue with the laser off. needs_you: someone has to look (else a plain hold)."""

    def __init__(self, reason, needs_you=True, band_state=None, result=None):
        Exception.__init__(self, reason)
        self.reason, self.needs_you, self.band_state, self.result = reason, needs_you, band_state, result


# -- plans --------------------------------------------------------------------------------------

def _absolute(folder):
    return bool(folder) and (folder.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", folder) is not None
                             or folder.startswith("\\\\"))


def _join(folder, name):
    sep = "\\" if ("\\" in folder and "/" not in folder) else "/"
    return folder.rstrip("/\\") + sep + name


def _pair(value, what, band):
    try:
        a, b = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError):
        raise PlanError("band %s: %s must be two numbers" % (band, what))
    return [a, b]


def normalise_plan(data, folder=None):
    """A plan file's dict -> (meta, bands) as the runner keeps them. Raises PlanError.

    Version 2 is what tools/octoburn_wrap_bands.py writes. A plan without "octoburn_plan" is taken
    as version 1 (the hand-built plans of November 2026: file, seconds, expect_burn_mm and lines per
    band; lines_per_turn and y_origin for the plan), so those jobs can be replayed."""
    if not isinstance(data, dict) or not isinstance(data.get("bands"), list) or not data["bands"]:
        raise PlanError("a plan needs a list of bands")
    version = int(data.get("octoburn_plan") or 1)
    if version > VERSION:
        raise PlanError("this plan is version %d; this OctoBurn reads up to version %d" % (version, VERSION))
    folder = folder or data.get("folder")
    if not isinstance(folder, str) or not _absolute(folder):
        raise PlanError("the plan needs the folder its files are in on LightBurn's computer (a full path)")
    mode = data.get("mode") or "rotary"
    if mode not in ("rotary", "flat"):
        raise PlanError("mode must be rotary or flat")
    n_turn = data.get("lines_per_turn")
    n_turn = int(n_turn) if n_turn else None
    name = str(data.get("name") or data.get("tag") or "").strip()
    bands = []
    for i, b in enumerate(data["bands"], 1):
        if not isinstance(b, dict):
            raise PlanError("band %d is not an object" % i)
        fname = b.get("file")
        if not isinstance(fname, str) or not _FILE.match(fname) or ".." in fname:
            raise PlanError("band %d: file must be a plain .lbrn2 file name (no folders): %r" % (i, fname))
        try:
            seconds, mm = float(b["seconds"]), float(b["expect_burn_mm"])
        except (KeyError, TypeError, ValueError):
            raise PlanError("band %s needs seconds and expect_burn_mm" % fname)
        if seconds <= 0 or mm <= 0:
            raise PlanError("band %s: seconds and expect_burn_mm must be above 0" % fname)
        kind = b.get("kind") or "image"
        if kind not in ("image", "vector"):
            raise PlanError("band %s: kind must be image or vector" % fname)
        lines = None
        if b.get("lines") is not None:
            lines = [int(v) for v in _pair(b["lines"], "lines", fname)]
        y_deg = _pair(b["y_deg"], "y_deg", fname) if b.get("y_deg") is not None else None
        if y_deg is None and lines is not None and n_turn:
            y_deg = [(lines[0] + 0.5) * 360.0 / n_turn, (lines[1] - 0.5) * 360.0 / n_turn]
        state = b.get("state") or "pending"
        if state not in BAND_STATES:
            raise PlanError("band %s: unknown state %r" % (fname, state))
        bands.append(dict(
            id=fname.rsplit(".", 1)[0], file=fname, path=_join(folder, fname), plan=name or fname.rsplit("_", 1)[0],
            seconds=seconds, expect_mm=mm, kind=kind, lines=lines, y_deg=y_deg,
            line_deg=360.0 / n_turn if n_turn else None,
            x=_pair(b["x"], "x", fname) if b.get("x") is not None else None,
            zone=b.get("zone"), zone_mm=b.get("zone_mm"), content=b.get("content") or data.get("content"),
            state=_LOADED_STATE.get(state, "pending"),
            result=(b.get("burned") if isinstance(b.get("burned"), dict) else
                    dict(note="marked %s in the plan" % state)) if _LOADED_STATE.get(state, "pending") != "pending" else None,
            source=dict(b)))                                 # the plan's own band, for plan_files()
    if not name:
        name = bands[0]["plan"]
    arm = dict(mode=mode)
    if data.get("y_origin") is not None:
        arm["y_origin"] = float(data["y_origin"])
    for key in ("height", "focus_z"):
        if data.get(key) is not None:
            arm[key] = float(data[key])
    meta = dict(name=name, version=version, folder=folder, mode=mode, arm=arm, lines_per_turn=n_turn,
                speed=data.get("speed"), power=data.get("power"), module=data.get("module"),
                diameter=data.get("diameter") or (data.get("record") or {}).get("diameter"),
                record=data.get("record"), bands=len(bands), seconds=sum(b["seconds"] for b in bands),
                plan=dict((k, v) for k, v in data.items() if k != "bands"))
    return meta, bands


# -- the check after a band ---------------------------------------------------------------------

def check_band(band, entry):
    """Compare what the bridge recorded (a burns.py history entry) with the band's plan.
    Returns (problems, notes): problems hold the queue, notes go into the report."""
    problems, notes = [], []
    if entry.get("alarm"):
        problems.append("the burn ended in an alarm")
    mm, want = float(entry.get("burn_mm") or 0.0), float(band["expect_mm"])
    if band.get("kind") == "vector":
        lo, hi = VECTOR_MM_RANGE[0] * want, VECTOR_MM_RANGE[1] * want
        if not lo <= mm <= hi:
            problems.append("it burned %.0f mm; the plan is %.0f mm (a vector fill may read %.0f to %.0f)"
                            % (mm, want, lo, hi))
    elif abs(mm - want) > max(IMAGE_MM_FLOOR, IMAGE_MM_TOLERANCE * want):
        problems.append("it burned %.0f mm; the plan is %.0f mm" % (mm, want))
    box = entry.get("bounds")
    if box and band.get("y_deg"):
        d0, d1 = box[1] - band["y_deg"][0], box[3] - band["y_deg"][1]
        line = band.get("line_deg")
        if line:
            worst = max(abs(d0), abs(d1)) / line
            if worst > LINE_ONE_OFF:
                problems.append("it burned round the object at %.2f to %.2f deg; the plan is %.2f to %.2f "
                                "(%.1f lines away: not this band's place)"
                                % (box[1], box[3], band["y_deg"][0], band["y_deg"][1], worst))
            elif worst > LINE_ON_PLACE:
                way = "low" if (d0 + d1) < 0 else "high"
                note = "landed one line %s (%.2f lines)" % (way, worst)
                if band.get("lines"):
                    j0, j1 = band["lines"]
                    missed, twice = (j1 - 1, j0 - 1) if way == "low" else (j0, j1)
                    note += ": line %d not burned, line %d burned twice" % (missed, twice)
                notes.append(note)
        elif max(abs(d0), abs(d1)) > 0.25:
            problems.append("it burned round the object at %.2f to %.2f deg; the plan is %.2f to %.2f"
                            % (box[1], box[3], band["y_deg"][0], band["y_deg"][1]))
    if box and band.get("x"):
        if abs(box[0] - band["x"][0]) > X_TOLERANCE_MM or abs(box[2] - band["x"][1]) > X_TOLERANCE_MM:
            problems.append("it burned along the object at X%.2f to %.2f; the plan is X%.2f to %.2f"
                            % (box[0], box[2], band["x"][0], band["x"][1]))
    return problems, notes


def clock_time(text, now, after=None):
    """"23:00" (or "06:05:30") -> the next time the clock shows that, as a wall time. after: not
    before this moment (a hold time for a job that starts tomorrow morning). A number passes through."""
    if text is None or text == "":
        return None
    if isinstance(text, (int, float)):
        return float(text)
    m = re.match(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$", str(text))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59 or int(m.group(3) or 0) > 59:
        raise ValueError("a time looks like 23:00, not %r" % (text,))
    base = max(now, after or now)
    t = time.localtime(base)
    when = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, int(m.group(1)), int(m.group(2)), int(m.group(3) or 0),
                        0, 0, -1))
    if when <= base:
        t = time.localtime(when + 86400 + 3600)                # tomorrow, whatever the clocks do tonight
        when = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, int(m.group(1)), int(m.group(2)),
                            int(m.group(3) or 0), 0, 0, -1))
    return when


def _hm(when):
    return time.strftime("%H:%M", time.localtime(when))


def _when(stamp):
    return time.strftime("%d %b %H:%M", time.localtime(stamp))


# -- the runner ---------------------------------------------------------------------------------

class JobRunner(object):
    """io: the world outside, as an object with these methods (the plugin's glue, or a fake):

        preflight(band)      raise JobHold when the machine is not ready for a burn
        identity()           what the job is tied to (the measurement, the angle frame): any dict
        arm(arm, minutes, dry_run)   bridge mode with the laser armed for that long; raise ValueError
        disarm(why)          bridge off, laser off (must be safe to call at any time, twice)
        bridge_state()       "Idle", "Run", "Alarm", ...
        bridge_error()       the alarm's text, or None
        lightburn(command, timeout)  LightBurn's reply ("OK", "!"), or None on silence
        log(text)            a line for the plugin's log
        save(state)          keep the ledger (a JSON-able dict) on disk
        changed()            something to show has changed (optional)
        notify(kind, text)   the queue stopped by itself and someone should know (optional)
    """

    def __init__(self, io, clock=time.monotonic, wall=time.time, sleep=time.sleep, saved=None):
        self.io, self.clock, self.wall, self.sleep = io, clock, wall, sleep
        self.lock = threading.RLock()
        self.plans, self.bands = [], []
        self.state, self.reason = "empty", ""
        self.hold_at = self.start_at = None
        self.hold_requested = self.stop_requested = False
        self.dry_run = False
        self.identity = None
        self.current, self.phase = None, ""
        self.band_started = None                 # wall time the running band's burn began
        self.stats = dict(ratio=1.0, overhead=25.0, n=0)
        self.events, self.sessions = [], []
        self.working = False
        self._entries = []
        if saved:
            self._restore(saved)

    # -- keeping -----------------------------------------------------------------------------
    def export(self):
        with self.lock:
            return dict(version=VERSION, plans=self.plans, bands=self.bands, state=self.state, reason=self.reason,
                        hold_at=self.hold_at, start_at=self.start_at, dry_run=self.dry_run,
                        identity=self.identity, stats=self.stats, events=self.events[-KEEP_EVENTS:],
                        sessions=self.sessions)

    def _restore(self, saved):
        self.plans = list(saved.get("plans") or [])
        self.bands = list(saved.get("bands") or [])
        self.identity = saved.get("identity")
        self.stats = dict(self.stats, **(saved.get("stats") or {}))
        self.events = list(saved.get("events") or [])
        self.sessions = list(saved.get("sessions") or [])
        self.dry_run = bool(saved.get("dry_run"))
        state = saved.get("state") or "empty"
        self.state, self.reason = state, saved.get("reason") or ""
        for band in self.bands:
            if band.get("state") == "running":
                band["state"] = "interrupted"
                band["result"] = dict(note="OctoPrint stopped while this band was burning: it may be part burned")
                self._event("%s was burning when OctoPrint stopped: marked interrupted." % band["id"])
        if state in ("running", "waiting"):
            # never carry on by itself after a restart: nobody has looked at the machine since
            self.state = "held"
            self.reason = ("OctoPrint restarted while the queue was %s. Nothing starts again by itself: "
                           "check the object, then press Resume" % ("burning" if state == "running" else "waiting to start"))
            self._event(self.reason)
        for s in self.sessions:
            if s.get("end") is None:
                s["end"], s["why"] = saved.get("saved_at") or self.wall(), "OctoPrint restarted"
        if not self.bands:
            self.state, self.reason = "empty", ""

    def _save(self):
        try:
            self.io.save(dict(self.export(), saved_at=self.wall()))
        except Exception as exception:                             # noqa: BLE001 - a full disk must not stop a burn
            self.io.log("Job queue: could not save the ledger (%s)." % exception)
        changed = getattr(self.io, "changed", None)
        if changed is not None:
            try:
                changed()
            except Exception:                                      # noqa: BLE001
                pass

    def _event(self, text):
        self.events.append([self.wall(), text])
        del self.events[:-KEEP_EVENTS]

    def _say(self, text):
        self._event(text)
        self.io.log("Job queue: " + text)

    def _set(self, state, reason=""):
        with self.lock:
            self.state, self.reason = state, reason
            if state != "running":
                self.current, self.phase, self.band_started = None, "", None

    # -- the queue's contents ----------------------------------------------------------------
    def add_plan(self, data, folder=None):
        meta, bands = normalise_plan(data, folder)
        with self.lock:
            have = set(b["id"] for b in self.bands)
            clash = [b["id"] for b in bands if b["id"] in have]
            if clash:
                raise PlanError("already in the queue: %s" % ", ".join(clash[:5]))
            modes = set(p["mode"] for p in self.plans) | {meta["mode"]}
            if len(modes) > 1:
                raise PlanError("the queue holds a %s job: clear it before loading a %s one"
                                % (self.plans[0]["mode"], meta["mode"]))
            arms = [p["arm"] for p in self.plans] + [meta["arm"]]
            if any(a != arms[0] for a in arms):
                raise PlanError("this plan arms the bridge differently from the plans already queued (%s, not %s): "
                                "they are not one job" % (meta["arm"], arms[0]))
            self.plans.append(meta)
            self.bands.extend(bands)
            if self.state in ("empty", "finished"):
                self._set("ready", "")
            self._say("plan %s added: %d bands, about %d min (%d already done)."
                      % (meta["name"], len(bands), round(meta["seconds"] / 60.0),
                         sum(1 for b in bands if b["state"] == "done")))
        self._save()
        return meta

    def clear(self):
        with self.lock:
            if self.working:
                raise ValueError("the queue is burning: hold or stop it first")
            n = len(self.bands)
            self.plans, self.bands, self.identity = [], [], None
            self.sessions, self.hold_at, self.start_at = [], None, None
            self.stats = dict(ratio=1.0, overhead=25.0, n=0)
            self._set("empty", "")
            self._say("cleared (%d bands)." % n)
        self._save()
        return n

    def band(self, band_id):
        for b in self.bands:
            if b["id"] == band_id:
                return b
        raise ValueError("no band %r in the queue" % band_id)

    def set_band(self, band_id, action):
        """accept: count a failed, part burned or interrupted band as done. retry: burn it again
        (a second pass over what it did burn). skip: leave a pending band out."""
        with self.lock:
            if self.working:
                raise ValueError("the queue is burning: hold it first")
            b = self.band(band_id)
            if action == "accept" and b["state"] in ("failed", "partial", "interrupted"):
                b["state"] = "done"
                b["result"] = dict(b.get("result") or {}, accepted=self.wall())
            elif action == "retry" and b["state"] in ("failed", "partial", "interrupted", "skipped"):
                b["state"] = "pending"
            elif action == "skip" and b["state"] in ("pending", "failed", "partial", "interrupted"):
                b["state"] = "skipped"
            else:
                raise ValueError("%s is %s: cannot %s it" % (band_id, b["state"], action))
            self._say("%s: %s by hand, now %s." % (band_id, action, b["state"]))
            if self.state in ("needs_you", "finished") and self._next() is not None:
                self._set("held", "ready to carry on: press Resume")
            elif self._next() is None and self.bands and not self._open():
                self._set("finished", "")
        self._save()
        return b

    def rebind(self):
        """Tie the job to the measurement now in force (after someone has checked the object is as
        it was: an OctoPrint restart keeps the measurement, a new measurement does not)."""
        with self.lock:
            if self.working:
                raise ValueError("the queue is burning")
            self.identity = self.io.identity()
            self._say("tied to the measurement now in force.")
            if self.state == "needs_you" and self._next() is not None:
                self._set("held", "ready to carry on: press Resume")
        self._save()

    def _next(self):
        for b in self.bands:
            if b["state"] == "pending":
                return b
        return None

    def _open(self):
        """Bands that are neither finished nor waiting their turn: someone has to decide."""
        return [b for b in self.bands if b["state"] in ("failed", "partial", "interrupted")]

    # -- times -------------------------------------------------------------------------------
    def band_seconds(self, band):
        return band["seconds"] * self.stats["ratio"] + self.stats["overhead"]

    def remaining_seconds(self):
        left = 0.0
        for b in self.bands:
            if b["state"] == "pending":
                left += self.band_seconds(b)
            elif b["state"] == "running":
                done = (self.wall() - self.band_started) if self.band_started else 0.0
                left += max(0.0, b["seconds"] * self.stats["ratio"] - done)
        return left

    # -- controls ----------------------------------------------------------------------------
    def schedule(self, hold_at="keep", start_at="keep", dry_run=None):
        """Set the hold time and the start time ("23:00", a wall time, or None to clear)."""
        with self.lock:
            now = self.wall()
            if start_at != "keep":
                self.start_at = clock_time(start_at, now)
            if hold_at != "keep":
                self.hold_at = clock_time(hold_at, now, after=self.start_at)
            if dry_run is not None:
                if self.working:
                    raise ValueError("the queue is burning")
                self.dry_run = bool(dry_run)
        self._save()

    def ready_to_work(self):
        """Mark the queue as going (running, or waiting for its start time). Returns "running",
        "waiting", or raises ValueError when there is nothing to do. The caller then runs work()
        (now, or once start_at has come)."""
        with self.lock:
            if self.working:
                raise ValueError("the queue is already burning")
            if self._next() is None:
                raise ValueError("no band is waiting to be burned" if self.bands else "the queue is empty: load a plan")
            self.hold_requested = self.stop_requested = False
            if self.hold_at is not None and self.hold_at <= max(self.wall(), self.start_at or 0):
                self.hold_at = None                                  # a hold time already past is not a hold
            if self.start_at is not None and self.start_at > self.wall():
                self._set("waiting", "starts at %s" % _hm(self.start_at))
                self._say("waiting until %s%s." % (_hm(self.start_at),
                                                    ", then burning until %s" % _hm(self.hold_at) if self.hold_at else ""))
                state = "waiting"
            else:
                self.start_at = None
                self._set("running", "")
                state = "running"
        self._save()
        return state

    def due(self):
        """True once a waiting queue's start time has come."""
        with self.lock:
            return self.state == "waiting" and self.start_at is not None and self.wall() >= self.start_at

    def hold(self):
        """Hold at the next band's start (the band burning now finishes). A waiting queue is held at once."""
        with self.lock:
            if self.state == "waiting":
                self.start_at = None
                self._set("held", "held before it started")
                self._say("held before its start time.")
            elif self.working:
                self.hold_requested = True
                self._say("hold asked for: it stops before the next band%s."
                          % (" (%s finishes first)" % self.current if self.current else ""))
            else:
                raise ValueError("the queue is not running")
        self._save()

    def stop(self):
        """Stop now: beam off at once. The band in progress is marked part burned."""
        with self.lock:
            if not self.working:
                raise ValueError("the queue is not burning")
            self.stop_requested = True
            self._say("stop asked for: beam off now.")
        self.io.disarm("the job queue was stopped")

    def burn_finished(self, entry):
        """The bridge's burn record for a job that has just ended (from the plugin's burn history)."""
        with self.lock:
            self._entries.append(entry)

    # -- the work ----------------------------------------------------------------------------
    def work(self):
        """Burn pending bands until the queue is finished, held, or needs someone. Returns the state.
        Call from a worker thread; it sleeps (io's clock) between looks."""
        with self.lock:
            if self.working:
                return self.state
            self.working = True
            self._set("running", "")
            self.start_at = None
            session = dict(start=self.wall(), end=None, why=None, first=None, last=None, dry_run=self.dry_run)
            self.sessions.append(session)
        try:
            if self.identity is None:
                self.identity = self.io.identity()
            while True:
                band = self._next()
                if band is None:
                    self._finish(session)
                    break
                why = self._hold_before(band)
                if why:
                    self._set("held", why)
                    session["why"] = why
                    self._say("HELD: %s. Laser off." % why)
                    break
                try:
                    self._burn(band, session)
                except JobHold as hold:
                    if hold.band_state:
                        band["state"] = hold.band_state
                    elif band["state"] == "running":
                        band["state"] = "pending"                  # nothing was started: it is still to do
                    if hold.result is not None:
                        band["result"] = hold.result
                    self._set("needs_you" if hold.needs_you else "held", hold.reason)
                    session["why"] = hold.reason
                    self._say("%s at %s: %s. Laser off." % ("NEEDS YOU" if hold.needs_you else "HELD",
                                                            band["id"], hold.reason))
                    if hold.needs_you:
                        self._notify("needs_you", "%s: %s" % (band["id"], hold.reason))
                    break
        except Exception as exception:                             # noqa: BLE001 - a bug must still end with the laser off
            self._set("needs_you", "the job queue failed: %s" % exception)
            session["why"] = self.reason
            self._say("NEEDS YOU: %s. Laser off." % self.reason)
            self._notify("needs_you", self.reason)
        finally:
            try:
                self.io.disarm("the job queue %s" % ("finished" if self.state == "finished" else "stopped"))
            except Exception as exception:                         # noqa: BLE001
                self.io.log("Job queue: disarming failed (%s): CHECK THE LASER IS OFF." % exception)
            with self.lock:
                session["end"] = self.wall()
                self.working = False
                self.hold_requested = self.stop_requested = False
                for b in self.bands:
                    if b["state"] == "rehearsed":              # a rehearsal burned nothing: the band is still to do
                        b["state"] = "pending"
            self._save()
        return self.state

    def _finish(self, session):
        if self.dry_run:
            n = sum(1 for b in self.bands if b["state"] == "rehearsed")
            reason = ("the rehearsal is over: %d band%s traced with the beam off, each where its plan puts it. "
                      "Nothing is burned. Untick Rehearse and start to burn" % (n, "" if n == 1 else "s"))
            self._set("held", reason)
            session["why"] = "rehearsal finished"
            self._say("REHEARSAL FINISHED: %d bands traced, nothing burned." % n)
            self._notify("finished", "Rehearsal finished: %d bands traced, nothing burned." % n)
            return
        open_ = self._open()
        if open_:
            reason = "%d band%s not finished (%s): accept, retry or skip %s" % (
                len(open_), "" if len(open_) == 1 else "s", ", ".join(b["id"] for b in open_[:4]),
                "it" if len(open_) == 1 else "them")
            self._set("needs_you", reason)
            session["why"] = reason
            self._say("NEEDS YOU: %s." % reason)
            self._notify("needs_you", reason)
            return
        self._set("finished", "")
        session["why"] = "finished"
        r = self.report()
        text = ("FINISHED: %d bands, %.1f h of beam, every band checked against its plan%s. Laser off. Look at the "
                "work before it is unclamped." % (r["done"], r["beam_seconds"] / 3600.0,
                                                  ", %d note%s" % (len(r["notes"]), "" if len(r["notes"]) == 1 else "s")
                                                  if r["notes"] else ""))
        self._say(text)
        self._notify("finished", text)

    def _notify(self, kind, text):
        notify = getattr(self.io, "notify", None)
        if notify is None:
            return
        try:
            notify(kind, text)
        except Exception as exception:                             # noqa: BLE001
            self.io.log("Job queue: could not send the notice (%s)." % exception)

    def _hold_before(self, band):
        with self.lock:
            if self.hold_requested:
                self.hold_requested = False
                return "held at your request"
            if self.hold_at is not None:
                end = self.wall() + self.band_seconds(band)
                if end > self.hold_at:
                    return "holding for %s: %s would end about %s" % (_hm(self.hold_at), band["id"], _hm(end))
        return None

    def _wait(self, seconds, until, step=POLL_S):
        """Sleep until until() is true (True) or the time is up (False)."""
        end = self.clock() + seconds
        while True:
            if until():
                return True
            if self.clock() >= end:
                return False
            self.sleep(min(step, max(0.05, end - self.clock())))

    def _lb(self, command, timeout):
        try:
            return self.io.lightburn(command, timeout)
        except Exception as exception:                             # noqa: BLE001 - a socket error is "no answer"
            self.io.log("Job queue: LightBurn could not be asked (%s)." % exception)
            return None

    def _lightburn_idle(self, wait):
        return self._wait(wait, lambda: self._lb("STATUS", 5.0) == "OK", step=3.0)

    def _burn(self, band, session):
        io = self.io
        began = self.wall()
        with self.lock:
            band["state"] = "running"
            band["result"] = None
            self.current, self.phase, self.band_started = band["id"], "checking", None
        self._save()

        # 1. the machine, and the measurement the job belongs to
        io.preflight(band)
        now = io.identity()
        built_on = ((self._meta(band) or {}).get("record") or {}).get("finished")
        if built_on is not None and now.get("record") is not None and abs(float(built_on) - float(now["record"])) > 1e-3:
            raise JobHold("plan %s was built on another measurement of the object (made %s; the one in force was "
                          "made %s): another clamping, so its bands would land elsewhere. Build the bands again on "
                          "the measurement in force" % (band["plan"], _when(built_on), _when(now["record"])))
        if now != self.identity:
            raise JobHold("the measurement or the rotary's angle frame has changed since this job began (%s). "
                          "If the object has not moved, press \"Same object: carry on\"; if it has, the bands "
                          "left no longer fit" % _differences(self.identity, now))

        # 2. LightBurn: there, and idle
        if self._lb("PING", 5.0) != "OK" and self._lb("PING", 5.0) != "OK":
            raise JobHold("LightBurn does not answer: is it running on its computer, with its device connected?")
        if not self._lightburn_idle(BUSY_WAIT_S):
            raise JobHold("LightBurn is busy or has a box open on its screen (it answers \"!\"): close the box")

        # 3. arm for this band only, load, and have LightBurn confirm the load
        minutes = band["seconds"] / 60.0 * ARM_FACTOR + ARM_EXTRA_MIN
        self.phase = "loading"
        try:
            io.arm(self._arm(band), minutes, self.dry_run)
        except ValueError as exception:
            raise JobHold("the bridge would not arm: %s" % exception)
        loaded = False
        for attempt in range(LOAD_TRIES):
            reply = self._lb("LOADFILE:" + band["path"], 30.0)
            if reply == "OK":
                loaded = True
                break
            if reply == "!":
                raise JobHold("LightBurn refused to load %s (it answers \"!\"): a box on its screen, or the file "
                              "is not at %s" % (band["file"], band["path"]))
            self._say("%s: LightBurn has not confirmed the load yet (%s): waiting, then asking again."
                      % (band["id"], reply or "no answer"))
            self._lightburn_idle(BUSY_WAIT_S)
        if not loaded:
            raise JobHold("LightBurn did not confirm loading %s after %d tries" % (band["file"], LOAD_TRIES))
        if not self._lightburn_idle(LOADED_WAIT_S):
            raise JobHold("LightBurn stayed busy after loading %s" % band["file"])

        # 4. start, and see it reach the bridge
        self.phase = "starting"
        with self.lock:
            del self._entries[:]
        running = lambda: io.bridge_state() == "Run"                # noqa: E731
        if self._lb("START", 15.0) != "OK":
            raise JobHold("LightBurn refused to start %s" % band["file"])
        started = self._wait(START_WAIT_S, running)
        if not started and self._lb("STATUS", 5.0) == "OK" and io.bridge_state() == "Idle":
            # the right file is loaded (confirmed above) and nothing has moved: the Start was lost.
            # If the first one is only late, LightBurn answers busy and this one does nothing.
            self._say("%s: Start did not take (LightBurn idle, bridge idle): sending it once more." % band["id"])
            self._lb("START", 15.0)
            started = self._wait(START_WAIT_S, running)
        if not started:
            raise JobHold("%s did not start: LightBurn took the Start and nothing reached the bridge" % band["file"])
        with self.lock:
            self.phase, self.band_started = "burning", self.wall()
            if session["first"] is None:
                session["first"] = band["id"]
        self._say("%s burning%s: about %d min, %d mm planned."
                  % (band["id"], " (REHEARSAL, beam off)" if self.dry_run else "",
                     max(1, round(band["seconds"] / 60.0)), band["expect_mm"]))
        self._save()

        # 5. to the end: the bridge's burn record arrives a few seconds after its last move
        entry = self._follow(band)
        io.disarm("%s finished" % band["id"])
        self.phase = "verifying"

        problems, notes = check_band(band, entry)
        if self.dry_run:
            if self.stop_requested:
                raise JobHold("the rehearsal was stopped at your request during %s" % band["id"], needs_you=False,
                              band_state="pending")
            if problems:
                raise JobHold("the rehearsal of %s does not match its plan: %s. Nothing was burned"
                              % (band["id"], "; ".join(problems)), band_state="pending")
            band["state"] = "rehearsed"
            band["result"] = None
            self._say("%s rehearsed with the beam off: it would burn %.0f mm (plan %.0f), in its place%s."
                      % (band["id"], entry.get("burn_mm") or 0.0, band["expect_mm"],
                         "; NOTE: " + "; ".join(notes) if notes else ""))
            self._save()
            return
        result = dict(at=self.wall(), burn_id=entry.get("id"), burn_mm=entry.get("burn_mm"),
                      bounds=entry.get("bounds"), seconds=entry.get("duration_s"), energy_j=entry.get("energy_j"),
                      start=entry.get("time"), end=entry.get("end"), notes=notes, problems=problems)
        if self.stop_requested:
            raise JobHold("stopped at your request during %s: it burned %.0f of %.0f mm, so that band is part "
                          "burned" % (band["id"], entry.get("burn_mm") or 0.0, band["expect_mm"]),
                          band_state="partial", result=result)
        if problems:
            raise JobHold("%s does not match its plan: %s. It is NOT marked done"
                          % (band["id"], "; ".join(problems)), band_state="failed", result=result)
        with self.lock:
            band["state"], band["result"] = "done", result
            session["last"] = band["id"]
            took = float(entry.get("duration_s") or band["seconds"])
            n = self.stats["n"]
            mix = 1.0 if n == 0 else 0.3
            self.stats["ratio"] = (1 - mix) * self.stats["ratio"] + mix * took / band["seconds"]
            self.stats["overhead"] = (1 - mix) * self.stats["overhead"] + mix * max(0.0, self.wall() - began - took)
            self.stats["n"] = n + 1
        self._say("%s done: %.0f mm (plan %.0f), in its place%s."
                  % (band["id"], entry.get("burn_mm") or 0.0, band["expect_mm"],
                     "; NOTE: " + "; ".join(notes) if notes else ""))
        self._save()

    def _meta(self, band):
        for p in self.plans:
            if p["name"] == band["plan"]:
                return p
        return self.plans[0] if self.plans else None

    def _arm(self, band):
        meta = self._meta(band)
        return dict(meta["arm"]) if meta else dict(mode="rotary")

    def _incident(self):
        """Something during the band that leaves it under-burned though its moves all ran: the door
        opened (the firmware caps the beam while it is open and the stream carries on), the laser
        left the head, the arm went. Asked of io every look; None when all is well."""
        incident = getattr(self.io, "incident", None)
        if incident is None:
            return None
        try:
            return incident()
        except Exception as exception:                             # noqa: BLE001
            self.io.log("Job queue: the incident check failed (%s)." % exception)
            return None

    def _follow(self, band):
        """Wait for the band's end. Returns the bridge's burn record (a dry run has none: a dict
        with no burn). Raises JobHold when it ends badly."""
        io = self.io
        limit = self.clock() + band["seconds"] * ARM_FACTOR + ARM_EXTRA_MIN * 60.0 + 120.0   # past the arm window
        idle_since = None
        trouble = None
        while True:
            if trouble is None and not self.stop_requested:
                trouble = self._incident()
                if trouble:
                    self._say("%s: %s. Stopping the band now, beam off." % (band["id"], trouble))
                    io.disarm(trouble)
            with self.lock:
                entry = self._entries.pop(0) if self._entries else None
            if entry is not None:
                if trouble:
                    raise JobHold("%s: %s. It burned %.0f of %.0f mm before it was stopped, some of it perhaps at "
                                  "the firmware's capped power: that band is part burned"
                                  % (band["id"], trouble, entry.get("burn_mm") or 0.0, band["expect_mm"]),
                                  band_state="partial",
                                  result=dict(at=self.wall(), burn_id=entry.get("id"), burn_mm=entry.get("burn_mm"),
                                              bounds=entry.get("bounds"), seconds=entry.get("duration_s"),
                                              start=entry.get("time"), end=entry.get("end"),
                                              problems=[trouble], notes=[]))
                if entry.get("alarm") and not self.stop_requested:
                    raise JobHold("%s ended in an alarm%s: it burned %.0f of %.0f mm, so that band is part burned"
                                  % (band["id"], " (%s)" % io.bridge_error() if io.bridge_error() else "",
                                     entry.get("burn_mm") or 0.0, band["expect_mm"]),
                                  band_state="partial",
                                  result=dict(at=self.wall(), burn_id=entry.get("id"), burn_mm=entry.get("burn_mm"),
                                              bounds=entry.get("bounds"), seconds=entry.get("duration_s"),
                                              start=entry.get("time"), end=entry.get("end"),
                                              problems=["ended in an alarm"], notes=[]))
                return entry
            state = io.bridge_state()
            now = self.clock()
            if state in ("Idle", "Alarm"):
                idle_since = idle_since if idle_since is not None else now
                if now - idle_since > ENTRY_WAIT_S:
                    if trouble:
                        raise JobHold("%s: %s, before anything burned" % (band["id"], trouble), band_state="pending")
                    if self.stop_requested:
                        raise JobHold("stopped at your request during %s before anything burned" % band["id"],
                                      band_state="pending")
                    if state == "Alarm":
                        raise JobHold("%s stopped in an alarm before anything burned (%s)"
                                      % (band["id"], io.bridge_error() or "no reason given"), band_state="pending")
                    raise JobHold("LightBurn ran %s and nothing %s: is the layer's output on, and the right "
                                  "device selected?" % (band["file"], "would have burned" if self.dry_run else "burned"),
                                  band_state="pending")
            else:
                idle_since = None
            if now > limit:
                raise JobHold("%s has run far past its time (%d min planned)" % (band["id"], band["seconds"] / 60.0),
                              band_state="partial", result=dict(at=self.wall(), problems=["ran past its time"], notes=[]))
            self.sleep(POLL_S)

    # -- what to show ------------------------------------------------------------------------
    def report(self):
        """The job so far: counts, beam time, energy, the notes, and where each session ended (a
        join between sessions is where to look for a faint line)."""
        with self.lock:
            done = [b for b in self.bands if b["state"] == "done"]
            results = [b["result"] or {} for b in done]
            notes = [dict(band=b["id"], note=n) for b in done for n in (b["result"] or {}).get("notes") or []]
            joins = []
            by_id = dict((b["id"], b) for b in self.bands)
            for s in self.sessions:
                last = by_id.get(s.get("last"))
                if last is not None and s.get("end") is not None and s.get("why") != "finished" \
                        and not s.get("dry_run"):                  # a session still going has not stopped anywhere
                    joins.append(dict(after=last["id"], at=s.get("end"), why=s.get("why"),
                                      y_deg=last["y_deg"][1] if last.get("y_deg") else None,
                                      zone=last.get("zone")))
            return dict(
                total=len(self.bands), done=len(done),
                pending=sum(1 for b in self.bands if b["state"] == "pending"),
                open=[dict(band=b["id"], state=b["state"]) for b in self._open()],
                skipped=sum(1 for b in self.bands if b["state"] == "skipped"),
                beam_seconds=round(sum(float(r.get("seconds") or 0.0) for r in results), 1),
                energy_j=round(sum(float(r.get("energy_j") or 0.0) for r in results), 1),
                burn_mm=round(sum(float(r.get("burn_mm") or 0.0) for r in results), 1),
                plan_mm=round(sum(b["expect_mm"] for b in done), 1),
                notes=notes, joins=joins,
                sessions=[dict(start=s["start"], end=s.get("end"), first=s.get("first"), last=s.get("last"),
                               why=s.get("why")) for s in self.sessions if s.get("first")])

    def plan_files(self):
        """The queue as plan files again, each band with its state now and what it burned: what
        the band builder's --skip-burned reads, so a rebuilt job leaves out every line already burned.
        A band that is neither done nor untouched keeps its own state (the builder refuses those:
        nobody knows which of its lines burned)."""
        with self.lock:
            out = []
            for meta in self.plans:
                bands = []
                for b in self.bands:
                    if b["plan"] != meta["name"]:
                        continue
                    band = dict(b.get("source") or dict(file=b["file"], seconds=b["seconds"],
                                                        expect_burn_mm=b["expect_mm"], lines=b.get("lines")))
                    band["state"] = b["state"]
                    if b.get("result"):
                        band["burned"] = b["result"]
                    bands.append(band)
                out.append(dict(meta.get("plan") or dict(name=meta["name"], folder=meta["folder"]), bands=bands))
            return out

    def status(self):
        """What the tab shows."""
        with self.lock:
            now = self.wall()
            left = self.remaining_seconds()
            current = None
            if self.current:
                b = self.band(self.current)
                elapsed = (now - self.band_started) if self.band_started else None
                current = dict(id=b["id"], phase=self.phase, seconds=b["seconds"], elapsed=elapsed,
                               zone=b.get("zone"), expect_mm=b["expect_mm"])
            last = None
            for b in reversed(self.bands):
                if b["state"] in ("done", "failed", "partial") and b.get("result"):
                    r = b["result"]
                    last = dict(id=b["id"], state=b["state"], burn_mm=r.get("burn_mm"), expect_mm=b["expect_mm"],
                                notes=r.get("notes") or [], problems=r.get("problems") or [], at=r.get("at"))
                    break
            return dict(
                state=self.state, reason=self.reason, working=self.working, dry_run=self.dry_run,
                plans=[dict(name=p["name"], bands=p["bands"], mode=p["mode"], folder=p["folder"]) for p in self.plans],
                bands=[dict(id=b["id"], state=b["state"], seconds=b["seconds"], plan=b["plan"], zone=b.get("zone"),
                            note=((b.get("result") or {}).get("notes") or (b.get("result") or {}).get("problems")
                                  or [None])[0]) for b in self.bands],
                current=current, last=last, report=self.report(),
                remaining_seconds=round(left), eta=now + left if self.state == "running" else None,
                hold_at=self.hold_at, start_at=self.start_at, hold_requested=self.hold_requested,
                events=[e for e in self.events[-12:]])


def _differences(a, b):
    a, b = a or {}, b or {}
    out = []
    for key in sorted(set(a) | set(b)):
        if a.get(key) != b.get(key):
            out.append("%s was %s, is %s" % (key, a.get(key), b.get(key)))
    return "; ".join(out) or "no difference found"
