# coding=utf-8
"""The serial link guard: a burn line whose "ok" never comes.

Seen three times on 2026-11-23 during dense rotary burns: the Snapmaker stops answering one
line with "ok" but stays alive (its temperature reports keep arriving every 2 s, so OctoPrint
never times out). OctoPrint then waits for that "ok" for ever, nothing more is sent, and the
firmware finishes its queued moves and leaves the laser at the last line's power on one spot
(28 minutes, the first time).

The guard watches every line sent and every line received. When a burn line (G1 with S > 0)
has waited `ok_s` for its "ok" while the printer still talks, the "ok" was lost: it fakes it
(OctoPrint's fake_ack) and the job carries on. A second loss before any real "ok", or a printer
that has gone silent, stops the burn (drop the queue, quickstop, M5). If no real "ok" follows
within `power_s`, it cuts the power (when a Home Assistant switch is configured).

A slow queue is not a lost ok: the firmware holds back the "ok" while its planner is full, so with
long moves queued (a 148 deg turn at the 1500 deg/min B ceiling takes 6 s) an ok can be seconds late
and then arrive. Seen at 21:34 on 2026-11-23: the guard faked two oks that were only late, and stopped
the burn; all three arrived the moment it quickstopped. So the guard estimates when the queued motion
ends (each G0/G1's length over its feed, X/Y/Z in mm and B in degrees) and waits `ok_s` past that.

A total hang is a different fault (2026-11-25 13:20:48, mid-band): the firmware stops everything,
oks and temperature reports alike, with the beam wherever it was. The lost-ok rule needs a burn
line to be the one waiting, and M410 and M5 mean nothing to a dead firmware, so there is a second
rule: while a bridge job runs (`running()`), nothing at all received for `hang_s` (the reports come
every 2 s), looked at again a second later, cuts the power straight away. The last B sent is kept:
every move of a raster line has the same B, so after the power is back the rotary's angle is known
(plain G28, then G92 B<that angle>). For 17 hours of burns in November 2026 this ran as a shell
script beside the plugin; it is the same rule. Its margin, measured over the serial logs of 25 to 30
November 2026 (33.7 hours with motion lines streaming, 2.2 million lines received): the longest
silence while streaming was 2.1 s, the reports' own interval. 8 s is four of those.

Pure logic with an injected clock and actions, so it can be replayed against real serial logs.
"""
from __future__ import absolute_import, division

import collections
import re
import time

PLANNER_MOVES = 32     # at most this many moves sit in the firmware's queue (Marlin's block buffer is 16;
                       # doubled for the serial buffer), so only the last 32 sent can still hold an ok back

_POWER_RE = re.compile(r"\bS(\d+(?:\.\d+)?)")
UNKNOWN_MM = 350.0     # a move from a place nobody knows (after a start, a stop, a relative jog) may be this long
UNKNOWN_FEED = 600.0   # and at a feed nobody set, this slow

_WORD_RE = re.compile(r"([XYZBF])\s*(-?\d+(?:\.\d+)?)")


MOTION_OK_S = 15.0     # past the estimated end of the motion, an M5's or M400's ok is not late but lost


TALKING_S = 5.0        # its reports come every 2 s: quiet for longer than this, the printer has gone silent


def _word(cmd):
    return ((cmd or "").split(";", 1)[0].split() or [""])[0].upper()


def waits_for_motion(cmd):
    """Lines whose ok comes once the head has arrived, and M410, which must never block the M5 behind it.
    An M3 only when it lights by itself (Fire): behind any other nothing is lit, and it can wait."""
    m = _POWER_RE.search((cmd or "").split(";", 1)[0].upper())
    return _word(cmd) in ("M5", "M400", "M410") or (
        _word(cmd) in ("M3", "M4") and m is not None and float(m.group(1)) > 0)


def is_burn(cmd):
    """A G1 that fires: S above 0 (the bridge writes power inline on each G1)."""
    if not cmd:
        return False
    c = cmd.strip().upper()
    if not (c.startswith("G1 ") or c.startswith("G01 ")):
        return False
    m = _POWER_RE.search(c)
    return m is not None and float(m.group(1)) > 0


# a report the printer sent by itself: "T:..." with no ok in front (an answer to M105 is "ok T:...")
_REPORT_RE = re.compile(r"^\s*T\d?:")


def angle_text(hang):
    """How to get the rotary's angle back after a power cut. The B sent last may not have been reached:
    the firmware holds some moves. Along a raster line they all have the same B, and then it is sure."""
    if hang.get("angle"):
        return hang["angle"]                     # as worked out when it was kept
    b = hang.get("last_b")
    if b is None:
        return ""
    lo, hi = hang.get("b_from"), hang.get("b_to")
    if not hang.get("b_sure", True):
        return ("the rotary was on its way to B%.3f, or there. After power-on, home (G28) with the same head on as before, "
                "find the real angle against the work, then send G92 B<that angle>" % b)
    if lo is None or hi is None or hi - lo < 0.01:
        return "the rotary was at B%.3f. After power-on, home (G28) with the same head on as before, then send G92 B%.3f" % (b, b)
    return ("the rotary was turning, somewhere between B%.3f and B%.3f (the last B sent was B%.3f). After power-on, home "
            "(G28) with the same head on as before, find the real angle against the work, then send G92 B<that angle>"
            % (lo, hi, b))


class LinkGuard(object):
    HANG_CONFIRM_S = 1.0     # a silence is looked at again this much later before the power goes

    def __init__(self, fake_ack, stop, power_off=None, log=None, clock=time.monotonic,
                 ok_s=2.0, power_s=3.0, hang_s=0.0, running=None):
        self.fake_ack, self.stop, self.power_off = fake_ack, stop, power_off
        self.log = log or (lambda text: None)
        self.clock = clock
        self.ok_s, self.power_s = float(ok_s), float(power_s)
        self.hang_s = float(hang_s or 0.0)   # 0: no hang rule
        self.running = running               # fn() -> True while a bridge job is being sent
        self.heard_at = None                 # the last line of any kind from the printer
        self.run_since = None                # when running() last turned true
        self.silent_since = None             # a silence past hang_s, waiting for its second look
        self.last_sent = None                # the last line sent (for the hang report)
        self.last_burn_line = None           # ... before the guard's own stop
        self.hang = None                     # dict(at, silent_s, last_b, b_from, b_to, last_line) once the power was cut
        self.report_at = None                # the last temperature report the printer sent by itself (not in an ok)
        self.recent_b = collections.deque(maxlen=PLANNER_MOVES)  # the last B places sent: the head may be at any of them
        self.stop_b = None                   # (last B, lowest, highest) when the guard stopped the burn
        self.waiting = None          # (since, cmd) of the line sent after the last ok
        self.alive_at = None         # the last line received that was not an ok
        self.faked = 0               # oks of burn lines faked since the last real one
        self.faked_waits = 0         # and of M5s, M400s and the like: those may only have been late
        self.stopped_at = None       # when the guard stopped a burn and is waiting for a real ok
        self.powered_off = False
        self.stopping = False        # an M410 went out and no move since: the planner is empty
        self.lit = False             # the beam may be on: no ok since the M5 that ends it
        self.dark_sent = False       # that M5 is on its way
        self.events = []             # what the guard did, for the status and the tests
        self.pos = {}                # last commanded X/Y/Z/B (absolute mode), for the motion estimate
        self.feed = None             # modal F (mm/min, or deg/min for a B-only move)
        self.relative = False
        self.unsure = False          # the next move starts from a place, or at a feed, nobody knows
        self.far_until = None        # when such a move should have ended at the latest
        self.busy_until = None       # when the motion queued so far should end
        self.recent = collections.deque(maxlen=PLANNER_MOVES)   # durations of the last moves sent

    def move_seconds(self, cmd):
        """Estimated duration of a G0/G1 (0 for anything else or when it cannot be told)."""
        c = (cmd or "").split(";", 1)[0].strip().upper()
        head = c.split(" ", 1)[0] if c else ""
        if head in ("G90",):
            self.relative = False
        elif head in ("G91",):
            self.relative = True
        if head == "G92":
            for axis, value in _WORD_RE.findall(c):
                if axis != "F":
                    self.pos[axis] = float(value)
            return 0.0
        if head not in ("G0", "G00", "G1", "G01"):
            return 0.0
        words = dict(_WORD_RE.findall(c[len(head):]))
        if "F" in words:
            self.feed = float(words["F"])
        d2 = 0.0
        for axis in "XYZB":
            if axis not in words:
                continue
            v = float(words[axis])
            if self.relative:
                d2 += v * v
                self.pos.pop(axis, None)
            else:
                if axis in self.pos:
                    d2 += (v - self.pos[axis]) ** 2
                else:
                    self.unsure = True
                self.pos[axis] = v
        if "B" in self.pos:
            self.recent_b.append(self.pos["B"])      # (after every move, turning or not)
        if not self.feed or self.feed <= 0:
            self.unsure = True
            return 0.0
        return 60.0 * d2 ** 0.5 / self.feed

    # -- the hooks ---------------------------------------------------------------------------
    def sent(self, cmd):
        now = self.clock()
        self.last_sent = cmd
        if (cmd or "").strip().upper().startswith("M410"):
            self.busy_until = None                    # the queued motion it was waiting out is gone
            self.recent.clear()
            self.far_until = None
            self.stopping = self.unsure = True        # the head stopped somewhere on the way
        elif _word(cmd).startswith("G"):
            self.stopping = False
        if is_burn(cmd) or _word(cmd) in ("M3", "M4"):
            self.lit, self.dark_sent = True, False
        elif _word(cmd) == "M5":
            self.dark_sent = True
        seconds = self.move_seconds(cmd)
        if self.unsure and _word(cmd) in ("G0", "G00", "G1", "G01"):
            # only for the lines that wait for the head: too long a wait there is harmless, too short a
            # one fakes the ok of a line that was only waiting. A burn line's own wait stays short.
            self.unsure = False
            self.far_until = max(self.far_until or now, now + 60.0 * UNKNOWN_MM / (self.feed or UNKNOWN_FEED))
        if seconds > 0:
            self.recent.append(seconds)
            # the queue cannot hold more than the last PLANNER_MOVES moves: a long run of short
            # moves must not push the deadline out (23:54 on 2026-11-23: a real lost ok waited 6 s)
            self.busy_until = min(max(now, self.busy_until or now) + seconds, now + sum(self.recent))
        if self.waiting is None:
            self.waiting = (now, cmd)

    def received(self, line):
        if line is None:
            return
        if line.strip():
            self.heard_at = self.clock()
            self.silent_since = None
            if _REPORT_RE.match(line):
                self.report_at = self.heard_at
        if line.strip().lower().startswith("ok"):
            self.waiting = None
            self.faked = self.faked_waits = 0
            self.stopped_at = None
            self.powered_off = False                  # it answers: the next fault may cut the power again
            if self.dark_sent:
                self.lit = self.dark_sent = False
        elif line.strip():
            self.alive_at = self.clock()

    # -- the check (called a few times a second) ---------------------------------------------
    def _hang_step(self, now):
        """The total hang: True when the power was cut for it."""
        if not self.hang_s or self.running is None or self.powered_off:
            return False
        if self.report_at is None or self.heard_at - self.report_at > self.hang_s:
            return False                     # it was not reporting by itself: silent through every long move, not hung
        try:
            running = bool(self.running())
        except Exception:                                          # noqa: BLE001
            running = False
        if not running:
            self.run_since = self.silent_since = None
            return False
        if self.run_since is None:
            self.run_since = now
        heard = max(self.heard_at if self.heard_at is not None else self.run_since, self.run_since)
        if now - heard <= self.hang_s:
            self.silent_since = None
            return False
        if self.silent_since is None:
            self.silent_since = now                                # look again before acting
            return False
        if now - self.silent_since < self.HANG_CONFIRM_S:
            return False
        last = (self.last_sent or "").strip()
        self.last_burn_line = None
        self._note_hang(now, now - heard, self._b_now())
        self._act("hang", "the printer has sent nothing for %.1f s while a burn runs (its reports come every 2 s): "
                          "the firmware has hung. Cutting its power. Last line sent: %s%s"
                  % (now - heard, last or "none",
                     "; " + angle_text(self.hang) if "B" in self.pos else ""))
        if self.power_off is not None:
            try:
                self.power_off()
            except Exception as exception:                         # noqa: BLE001
                self.log("Link guard: cutting the power failed: %s. SWITCH THE PRINTER OFF BY HAND." % exception)
        self.powered_off = True
        self.waiting = None
        try:
            self.stop()                                            # the bridge alarms, so LightBurn's job ends
        except Exception as exception:                             # noqa: BLE001
            self.log("Link guard: stopping the bridge failed: %s" % exception)
        return True

    def _b_now(self):
        """(the last B sent, the lowest and the highest of the moves the firmware may still have held)."""
        if "B" not in self.pos:
            return None
        return self.pos["B"], min(self.recent_b or [self.pos["B"]]), max(self.recent_b or [self.pos["B"]])

    def _note_hang(self, now, silent_s, b):
        """The power goes: whatever the reason, the firmware forgets the rotary's angle. Keep it."""
        self.hang = dict(at=now, silent_s=round(silent_s, 1), last_b=b[0] if b else None,
                         b_from=b[1] if b else None, b_to=b[2] if b else None,
                         b_sure=len(self.recent_b) >= PLANNER_MOVES,
                         last_line=(self.last_burn_line or self.last_sent or "").strip())

    def step(self):
        now = self.clock()
        if self._hang_step(now):
            return
        if self.stopped_at is not None and not self.powered_off and now - self.stopped_at > self.power_s:
            self._note_hang(now, now - max(self.heard_at or self.stopped_at, self.run_since or 0.0), self.stop_b)
            self._act("power", "no real ok %.1f s after stopping the burn: cutting the power%s"
                      % (now - self.stopped_at, ". " + angle_text(self.hang) if self.stop_b else ""))
            if self.power_off is not None:
                try:
                    self.power_off()
                except Exception as exception:                     # noqa: BLE001
                    self.log("Link guard: cutting the power failed: %s" % exception)
            self.powered_off = True
            return
        if self.waiting is None or (self.stopped_at is not None and not self.powered_off):
            return                                    # (after a stop: a real ok, or the power goes)
        since, cmd = self.waiting
        start = max(since, self.busy_until or since)      # the ok may wait for the queued motion
        alive = self.alive_at is not None and self.alive_at > since and now - self.alive_at <= TALKING_S
        if waits_for_motion(cmd):
            # Its ok comes when the head has arrived. Long after that, with the printer talking, it was
            # lost: without this nothing is ever sent again, and not even LightBurn's Stop gets through.
            # After an M410 there is no motion to wait for, and the M5 behind it must go out now. A second
            # one in a row gets longer: the first may only have been late.
            start = max(start, self.far_until or start)
            wait = self.ok_s if self.stopping else MOTION_OK_S * (4 if self.faked_waits else 1)
            if now - start <= wait:
                return
            if alive:
                self._act("fake_ack", "%s waited %.1f s for its ok, %.1f s after the head should have arrived, while "
                                      "the printer kept talking: the ok was lost, faking it"
                          % (cmd.strip(), now - since, now - start))
                self.faked_waits += 1
                self.waiting = None
                self.fake_ack()
            elif self.lit and self.stopped_at is None and now - max(self.alive_at or since, since) > TALKING_S:
                self._stop(now, "%s waited %.1f s for its ok and the printer has gone silent with the beam "
                                "perhaps on: stopping" % (cmd.strip(), now - since))
            return
        if not is_burn(cmd) or now - start <= self.ok_s:
            return
        if alive and self.faked == 0:
            self._act("fake_ack", "a burn line waited %.1f s for its ok while the printer kept talking: "
                                  "the ok was lost, faking it (%s)" % (now - since, cmd.strip()))
            self.faked += 1
            self.waiting = None
            self.fake_ack()
            return
        why = ("the printer has gone silent" if not alive else
               "another ok was lost before any real one")
        self._stop(now, "a burn line waited %.1f s for its ok and %s: stopping the burn, beam off (%s)"
                   % (now - since, why, cmd.strip()))

    def _stop(self, now, text):
        self._act("stop", text)
        self.waiting = None
        self.stopped_at = now
        self.stop_b = self._b_now()
        self.last_burn_line = self.last_sent          # before the stop's own M410 and M5
        self.stop()

    def _act(self, kind, text):
        self.events.append((self.clock(), kind))
        self.log("Link guard: " + text)
