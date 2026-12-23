"""The job queue (jobrunner.py) against a fake LightBurn, bridge and clock, and against the two real
jobs of November 2026 (236 bands: what each plan said and what the bridge recorded)."""
import json
import pathlib
import time

import pytest

from lhp_pkg import jobrunner
from lhp_pkg.jobrunner import JobHold, JobRunner, PlanError, check_band, clock_time, normalise_plan

DATA = pathlib.Path(__file__).parent / "data"
N = 4774
LINE = 360.0 / N


def plan(n=3, name="t", folder="/jobs/mug", seconds=300, version=2, first_line=100, per=60):
    bands = []
    for i in range(n):
        j0, j1 = first_line + i * per, first_line + (i + 1) * per
        bands.append(dict(file="%s_%02d.lbrn2" % (name, i + 1), seconds=seconds, expect_burn_mm=2500, kind="image",
                          lines=[j0, j1], y_deg=[(j0 + 0.5) * LINE, (j1 - 0.5) * LINE], x=[3.0, 120.0], zone="Z1"))
    data = dict(name=name, folder=folder, mode="rotary", y_origin=109.0, lines_per_turn=N, bands=bands)
    if version == 2:
        data["octoburn_plan"] = 2
    return data


class World(object):
    """LightBurn, the bridge, the printer and the clock, in one fake. A started band keeps the bridge
    in Run for its planned time, then the burn record follows ten seconds later."""

    def __init__(self):
        self.t = 1000.0                     # monotonic
        self.wall0 = time.mktime((2026, 11, 29, 18, 0, 0, 0, 0, -1)) - self.t
        self.armed = False
        self.arms, self.disarms, self.sent, self.logs, self.notices = [], [], [], [], []
        self.saved = None
        self.loaded = None
        self.run_until = None
        self.pending_entry = None           # (deliver_at, entry)
        self.runner = None
        self.ident = dict(record=1796000000.0, diameter=78.897, b_shift=0.0)
        self.preflight_error = None
        self.trouble = None                 # what io.incident() says (the door opened mid-band, ...)
        self.bridge_alarm = None
        # behaviour switches
        self.ping = "OK"
        self.status_reply = None            # None: by state; a text: always that
        self.load_replies = []              # replies handed out before the default "OK"
        self.lose_starts = 0                # this many Starts are answered OK and start nothing
        self.start_reply = "OK"
        self.shift_lines = 0.0              # burn this many lines off the plan
        self.short = 1.0                    # burn this fraction of the plan
        self.burn_other = None              # burn this band's place instead (a stale file)
        self.alarm_after = None             # seconds into the band: the bridge alarms
        self.plans = {}

    # -- time
    def clock(self):
        return self.t

    def wall(self):
        return self.wall0 + self.t

    def sleep(self, seconds):
        self.t += seconds
        self.tick()

    def tick(self):
        if self.run_until is not None and self.t >= self.run_until:
            self.run_until = None
        if self.pending_entry is not None and self.t >= self.pending_entry[0]:
            entry, self.pending_entry = self.pending_entry[1], None
            self.runner.burn_finished(entry)

    # -- io
    def preflight(self, band):
        if self.preflight_error:
            raise JobHold(self.preflight_error)

    def identity(self):
        return dict(self.ident)

    def arm(self, arm, minutes, dry_run):
        self.arms.append((dict(arm), minutes, dry_run))
        self.armed = True

    def disarm(self, why):
        self.disarms.append(why)
        if self.armed and self.run_until is not None:
            # stopped mid-band: what burned so far is recorded
            done = 1.0 - (self.run_until - self.t) / self.band_seconds
            self.run_until = None
            self.pending_entry = (self.t + 10.0, self._entry(self.band, fraction=max(0.0, done)))
        self.armed = False

    def bridge_state(self):
        if self.bridge_alarm:
            return "Alarm"
        return "Run" if self.run_until is not None else "Idle"

    def bridge_error(self):
        return self.bridge_alarm

    def log(self, text):
        self.logs.append(text)

    def save(self, state):
        self.saved = json.loads(json.dumps(state))

    def notify(self, kind, text):
        self.notices.append((kind, text))

    def incident(self):
        return self.trouble

    def _entry(self, band, fraction=1.0, alarm=False):
        want = self.burn_other or band
        y0, y1 = want["y_deg"]
        x0, x1 = want.get("x") or (3.0, 120.0)
        d = self.shift_lines * LINE
        return dict(id="20261129-%06d" % int(self.t), time=self.wall() - band["seconds"] * fraction, end=self.wall(),
                    duration_s=band["seconds"] * fraction * 0.9, burn_mm=want["expect_mm"] * fraction * self.short,
                    bounds=[x0, y0 + d, x1, y1 + d], energy_j=280.0 * fraction, alarm=alarm)

    def lightburn(self, command, timeout):
        self.sent.append(command)
        if command == "PING":
            return self.ping
        if command == "STATUS":
            if self.status_reply is not None:
                return self.status_reply
            return "!" if self.run_until is not None else "OK"
        if command.startswith("LOADFILE:"):
            if self.load_replies:
                reply = self.load_replies.pop(0)
                if reply != "OK":
                    return reply
            self.loaded = command[len("LOADFILE:"):]
            return "OK"
        if command == "START":
            if self.start_reply != "OK":
                return self.start_reply
            if self.lose_starts > 0:
                self.lose_starts -= 1
                return "OK"
            band = next(b for b in self.runner.bands if b["path"] == self.loaded)
            self.band, self.band_seconds = band, band["seconds"] * 0.9
            if self.runner.dry_run:
                # beam off: the bridge hands over what WOULD have burned (its rehearsal record)
                self.run_until = self.t + 3.0 + self.band_seconds
                self.pending_entry = (self.run_until + 10.0, dict(self._entry(band), dry_run=True))
                return "OK"
            if self.alarm_after is not None:
                self.run_until = self.t + 3.0 + self.alarm_after
                frac = self.alarm_after / self.band_seconds
                self.pending_entry = (self.run_until + 10.0, self._entry(band, fraction=frac, alarm=True))
            else:
                self.run_until = self.t + 3.0 + self.band_seconds
                self.pending_entry = (self.run_until + 10.0, self._entry(band))
            return "OK"
        return None


def make(n=3, **kwargs):
    w = World()
    r = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep)
    w.runner = r
    r.add_plan(plan(n, **kwargs))
    return w, r


def states(r):
    return [b["state"] for b in r.bands]


# -- the happy path ----------------------------------------------------------------------------

def test_three_bands_burn_in_order_each_armed_for_itself_and_disarmed_after():
    w, r = make(3)
    assert r.ready_to_work() == "running"
    assert r.work() == "finished"
    assert states(r) == ["done", "done", "done"]
    loads = [c for c in w.sent if c.startswith("LOADFILE:")]
    assert loads == ["LOADFILE:/jobs/mug/t_01.lbrn2", "LOADFILE:/jobs/mug/t_02.lbrn2", "LOADFILE:/jobs/mug/t_03.lbrn2"]
    assert w.sent.count("START") == 3
    assert len(w.arms) == 3 and all(a[0] == dict(mode="rotary", y_origin=109.0) for a in w.arms)
    assert all(abs(a[1] - (300 / 60.0 * 1.5 + 8.0)) < 1e-9 and a[2] is False for a in w.arms)
    assert not w.armed and len(w.disarms) >= 4          # after every band, and once more at the end
    assert w.notices and w.notices[-1][0] == "finished"
    assert w.saved["state"] == "finished" and [b["state"] for b in w.saved["bands"]] == ["done"] * 3
    rep = r.report()
    assert rep["done"] == 3 and rep["burn_mm"] == 7500.0 and rep["notes"] == [] and rep["joins"] == []


def test_a_done_band_is_never_burned_again():
    w, r = make(3)
    r.ready_to_work()
    r.work()
    n = w.sent.count("START")
    with pytest.raises(ValueError, match="no band is waiting"):
        r.ready_to_work()
    assert w.sent.count("START") == n
    # and a queue restored from disk keeps them done
    w2 = World()
    r2 = JobRunner(w2, clock=w2.clock, wall=w2.wall, sleep=w2.sleep, saved=w.saved)
    assert states(r2) == ["done"] * 3 and r2.state == "finished"


def test_load_is_confirmed_before_start_and_start_follows_only_an_ok():
    w, r = make(1)
    r.ready_to_work()
    r.work()
    i_load = w.sent.index("LOADFILE:/jobs/mug/t_01.lbrn2")
    i_start = w.sent.index("START")
    assert i_load < i_start and "STATUS" in w.sent[i_load:i_start]   # idle confirmed between the two


# -- holds ------------------------------------------------------------------------------------

def test_hold_at_a_time_starts_no_band_that_would_end_after_it():
    w, r = make(4)
    r.schedule(hold_at=w.wall() + 2 * 300 + 150)          # room for two bands and a bit
    r.ready_to_work()
    assert r.work() == "held"
    assert states(r) == ["done", "done", "pending", "pending"]
    assert "holding for" in r.reason and "t_03" in r.reason
    assert not w.armed
    rep = r.report()
    assert rep["joins"] and rep["joins"][0]["after"] == "t_02"       # where to look for a join


def test_hold_now_lets_the_band_finish_and_stops_before_the_next():
    w, r = make(3)
    r.ready_to_work()
    real_sleep = w.sleep
    asked = []

    def sleep(seconds):
        real_sleep(seconds)
        if r.phase == "burning" and not asked:
            asked.append(1)
            r.hold()
    r.sleep = sleep
    assert r.work() == "held"
    assert states(r) == ["done", "pending", "pending"] and r.reason == "held at your request"
    assert not w.armed
    # resume carries on with the second band
    r.sleep = real_sleep
    r.ready_to_work()
    assert r.work() == "finished" and states(r) == ["done"] * 3


def test_stop_now_cuts_the_beam_and_marks_the_band_part_burned():
    w, r = make(2)
    r.ready_to_work()
    real_sleep = w.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if r.phase == "burning" and w.run_until is not None and w.t > w.run_until - 150 and not r.stop_requested:
            r.stop()
    r.sleep = sleep
    assert r.work() == "needs_you"
    assert states(r) == ["partial", "pending"]
    assert "part burned" in r.reason and not w.armed
    assert 0 < r.bands[0]["result"]["burn_mm"] < 2500
    # the part-burned band is not burned again by a plain resume
    r.sleep = real_sleep
    r.ready_to_work()
    assert r.work() == "needs_you" and states(r) == ["partial", "done"]
    r.set_band("t_01", "accept")
    assert r.state == "finished"


def test_a_start_time_waits_and_a_restart_never_starts_it_by_itself():
    w, r = make(2)
    r.schedule(start_at=w.wall() + 3600, hold_at=w.wall() + 3600 + 400)
    assert r.ready_to_work() == "waiting" and not r.due()
    assert w.sent == [] and not w.armed
    restored = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep, saved=w.saved)
    assert restored.state == "held" and "restarted" in restored.reason and restored.start_at is None or not restored.due()
    w.t += 3601
    assert r.due()
    assert r.work() == "held" and states(r) == ["done", "pending"]


def test_a_hold_before_the_start_time():
    w, r = make(2)
    r.schedule(start_at=w.wall() + 3600)
    r.ready_to_work()
    r.hold()
    assert r.state == "held" and r.start_at is None and not r.due()


# -- LightBurn's quirks, as they happened ---------------------------------------------------

def test_a_lost_start_is_sent_once_more_29_nov_15_54():
    # gB_02: LightBurn answered OK to START and nothing reached the bridge; LightBurn idle, no box.
    w, r = make(2)
    w.lose_starts = 1
    r.ready_to_work()
    assert r.work() == "finished"
    assert w.sent.count("START") == 3 and states(r) == ["done", "done"]
    assert any("once more" in line for line in w.logs)


def test_a_start_lost_twice_holds_with_nothing_burned_and_the_laser_off():
    w, r = make(2)
    w.lose_starts = 2
    r.ready_to_work()
    assert r.work() == "needs_you"
    assert states(r) == ["pending", "pending"] and "did not start" in r.reason
    assert w.sent.count("START") == 2 and not w.armed
    assert w.notices[-1][0] == "needs_you"


def test_a_box_on_lightburns_screen_28_nov_15_53():
    # the wedge: START answered OK, nothing streamed, STATUS answered "!" ever after (PING still OK).
    # No second Start is sent at a LightBurn that is not idle.
    w, r = make(1)
    w.lose_starts = 1
    r.ready_to_work()
    real = w.lightburn

    def lightburn(command, timeout):
        reply = real(command, timeout)
        if command == "START":
            w.status_reply = "!"
        return reply
    w.lightburn = lightburn
    assert r.work() == "needs_you"
    assert w.sent.count("START") == 1 and states(r) == ["pending"] and not w.armed


def test_lightburn_behind_a_box_before_a_band_is_not_armed_at():
    w, r = make(1)
    w.status_reply = "!"
    r.ready_to_work()
    assert r.work() == "needs_you"
    assert "box" in r.reason and w.arms == [] and "START" not in w.sent


def test_lightburn_not_running():
    w, r = make(1)
    w.ping = None
    r.ready_to_work()
    assert r.work() == "needs_you"
    assert "does not answer" in r.reason and w.arms == []


def test_an_unanswered_load_is_asked_again_and_a_refused_one_holds():
    w, r = make(1)
    w.load_replies = [None]
    r.ready_to_work()
    assert r.work() == "finished"
    assert len([c for c in w.sent if c.startswith("LOADFILE:")]) == 2
    w, r = make(1)
    w.load_replies = ["!"]
    r.ready_to_work()
    assert r.work() == "needs_you" and "refused to load" in r.reason
    assert "START" not in w.sent and not w.armed
    w, r = make(1)
    w.load_replies = [None, None, None]
    r.ready_to_work()
    assert r.work() == "needs_you" and "did not confirm" in r.reason and "START" not in w.sent


# -- the check after a band -------------------------------------------------------------------

def test_a_band_that_burned_the_previous_bands_place_is_not_marked_done():
    w, r = make(3)
    r.ready_to_work()
    real = w.lightburn

    def lightburn(command, timeout):
        if command == "START" and w.loaded.endswith("t_02.lbrn2"):
            w.burn_other = r.bands[0]                 # LightBurn still had band 1 on screen
        return real(command, timeout)
    w.lightburn = lightburn
    assert r.work() == "needs_you"
    assert states(r) == ["done", "failed", "pending"]
    assert "does not match its plan" in r.reason and "NOT marked done" in r.reason
    assert r.bands[1]["result"]["problems"]


def test_a_short_burn_is_not_marked_done():
    w, r = make(2)
    w.short = 0.8
    r.ready_to_work()
    assert r.work() == "needs_you" and states(r) == ["failed", "pending"]
    assert "2000 mm" in r.reason and "2500 mm" in r.reason


def test_a_band_half_a_line_low_is_in_place_and_one_line_low_is_a_note():
    w, r = make(1)
    w.shift_lines = -0.5
    r.ready_to_work()
    assert r.work() == "finished" and r.report()["notes"] == []
    w, r = make(1)
    w.shift_lines = -1.0
    r.ready_to_work()
    assert r.work() == "finished"
    notes = r.report()["notes"]
    assert len(notes) == 1 and "one line low" in notes[0]["note"]
    assert "line 159 not burned" in notes[0]["note"] and "line 99 burned twice" in notes[0]["note"]
    w, r = make(1)
    w.shift_lines = -3.0
    r.ready_to_work()
    assert r.work() == "needs_you" and states(r) == ["failed"]


def test_the_ring_along_the_object_is_checked():
    band = normalise_plan(plan(1))[1][0]
    good = dict(burn_mm=2500, bounds=[3.02, band["y_deg"][0], 119.95, band["y_deg"][1]])
    assert check_band(band, good) == ([], [])
    wrong = dict(good, bounds=[3.0, band["y_deg"][0], 21.0, band["y_deg"][1]])
    problems, _ = check_band(band, wrong)
    assert problems and "along the object" in problems[0]


def test_vector_fills_read_long_and_images_do_not():
    band = dict(normalise_plan(plan(1))[1][0], kind="vector")
    y = band["y_deg"]
    assert check_band(band, dict(burn_mm=2500 * 1.11, bounds=[3, y[0], 120, y[1]]))[0] == []
    assert check_band(band, dict(burn_mm=2500 * 0.8, bounds=[3, y[0], 120, y[1]]))[0]
    image = dict(band, kind="image")
    assert check_band(image, dict(burn_mm=2500 * 1.11, bounds=[3, y[0], 120, y[1]]))[0]


def test_an_alarm_mid_band_marks_it_part_burned():
    w, r = make(2)
    w.alarm_after = 100.0
    w.bridge_alarm = None
    r.ready_to_work()
    assert r.work() == "needs_you"
    assert states(r) == ["partial", "pending"] and "alarm" in r.reason and not w.armed


def test_lightburn_ran_the_file_and_nothing_burned():
    w, r = make(1)
    r.ready_to_work()
    real = w.lightburn

    def lightburn(command, timeout):
        reply = real(command, timeout)
        if command == "START":
            w.pending_entry = None            # moves, but no burn (the layer's output off)
        return reply
    w.lightburn = lightburn
    assert r.work() == "needs_you"
    assert "nothing burned" in r.reason and states(r) == ["pending"]


# -- tied to the measurement -------------------------------------------------------------------

def test_a_changed_measurement_holds_before_lightburn_is_touched():
    w, r = make(2)
    r.ready_to_work()
    real_sleep = w.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if r.current == "t_01" and r.phase == "burning":
            w.ident["record"] = 1796099999.0          # a new measurement while band 1 burns
    r.sleep = sleep
    r.work()
    # band 1 was already going; the second must not start
    assert states(r) == ["done", "pending"] and r.state == "needs_you"
    assert "measurement" in r.reason and "record was" in r.reason
    assert w.sent.count("START") == 1 and not w.armed
    r.sleep = real_sleep
    r.rebind()
    assert r.state == "held"
    r.ready_to_work()
    assert r.work() == "finished"


def test_preflight_failure_holds_with_the_reason_and_nothing_armed():
    w, r = make(2)
    w.preflight_error = "the 2W IR is not on the head: it is lying on its side (roll -89)"
    r.ready_to_work()
    assert r.work() == "needs_you"
    assert "lying on its side" in r.reason and w.arms == [] and w.sent == []
    assert states(r) == ["pending", "pending"]


def test_after_a_restart_the_queue_is_held_and_a_burning_band_is_interrupted():
    w, r = make(3)
    r.ready_to_work()
    snap = []
    real_sleep = w.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if r.phase == "burning" and r.current == "t_02" and not snap:
            snap.append(json.loads(json.dumps(dict(r.export(), saved_at=w.wall()))))
    r.sleep = sleep
    r.work()
    assert snap
    w2 = World()
    r2 = JobRunner(w2, clock=w2.clock, wall=w2.wall, sleep=w2.sleep, saved=snap[0])
    w2.runner = r2
    assert r2.state == "held" and "restarted" in r2.reason
    assert states(r2) == ["done", "interrupted", "pending"]
    # a resume burns the third band only; the interrupted one waits for a decision
    r2.ready_to_work()
    assert r2.work() == "needs_you" and states(r2) == ["done", "interrupted", "done"]
    assert "t_02" in r2.reason
    assert [c for c in w2.sent if c.startswith("LOADFILE:")] == ["LOADFILE:/jobs/mug/t_03.lbrn2"]
    r2.set_band("t_02", "retry")
    assert r2.state == "held"
    r2.ready_to_work()
    assert r2.work() == "finished"


def test_a_rehearsal_burns_nothing_and_every_band_is_still_to_do_afterwards():
    w, r = make(2)
    r.schedule(dry_run=True)
    r.ready_to_work()
    assert r.work() == "held" and "rehearsal is over" in r.reason
    assert states(r) == ["pending", "pending"]          # nothing is done, nothing waits for a decision
    assert all(a[2] is True for a in w.arms) and not w.armed
    assert r.report()["done"] == 0 and r.report()["open"] == [] and r.report()["joins"] == []
    assert any("rehearsed with the beam off: it would burn 2500 mm" in line for line in w.logs)
    # the real run then burns BOTH bands, the rehearsed first one included
    r.schedule(dry_run=False)
    r.ready_to_work()
    assert r.work() == "finished" and states(r) == ["done", "done"]
    assert [c for c in w.sent if c.startswith("LOADFILE:")].count("LOADFILE:/jobs/mug/t_01.lbrn2") == 2


def test_rehearse_one_band_then_burn_starts_at_that_band():
    # the first live use: rehearse band 1 only (a hold time), then burn from band 1
    w, r = make(3)
    r.schedule(dry_run=True, hold_at=w.wall() + 400)
    r.ready_to_work()
    assert r.work() == "held" and states(r) == ["pending"] * 3
    r.schedule(dry_run=False, hold_at=None)
    r.ready_to_work()
    assert r.work() == "finished"
    burns = [a for a in w.arms if a[2] is False]
    assert len(burns) == 3 and states(r) == ["done"] * 3


def test_a_rehearsal_that_traces_the_wrong_place_stops_before_anything_burns():
    w, r = make(2)
    w.shift_lines = -40.0
    r.schedule(dry_run=True)
    r.ready_to_work()
    assert r.work() == "needs_you" and "rehearsal of t_01 does not match its plan" in r.reason
    assert states(r) == ["pending", "pending"] and all(a[2] is True for a in w.arms)


def test_a_rehearsed_band_can_never_be_accepted_as_burned():
    w, r = make(1)
    r.bands[0]["state"] = "rehearsed"
    with pytest.raises(ValueError, match="cannot accept"):
        r.set_band("t_01", "accept")


def test_the_door_opened_mid_band_stops_it_and_marks_it_part_burned():
    # the bridge holds its arm through a job, and the firmware only caps the beam while the door is
    # open: the moves all run, so length and place alone would pass an under-burned band
    w, r = make(2)
    r.ready_to_work()
    real_sleep = w.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if r.phase == "burning" and w.run_until is not None and w.t > w.run_until - 150:
            w.trouble = "the enclosure door was opened during the band"
    r.sleep = sleep
    assert r.work() == "needs_you"
    assert states(r) == ["partial", "pending"] and "door was opened" in r.reason and "part burned" in r.reason
    assert not w.armed and r.bands[0]["result"]["problems"] == ["the enclosure door was opened during the band"]
    assert 0 < r.bands[0]["result"]["burn_mm"] < 2500


def test_a_plan_built_on_another_measurement_is_not_burned():
    data = plan(2)
    data["record"] = dict(finished=1795000000.0, diameter=78.897)      # a like mug, measured another day
    w = World()
    r = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep)
    w.runner = r
    r.add_plan(data)
    r.ready_to_work()
    assert r.work() == "needs_you"
    assert "built on another measurement" in r.reason and "Build the bands again" in r.reason
    assert w.arms == [] and w.sent == [] and states(r) == ["pending", "pending"]
    # the same measurement: burns
    data = plan(2, name="u")
    data["record"] = dict(finished=w.ident["record"], diameter=78.897)
    w, r = World(), None
    r = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep)
    w.runner = r
    r.add_plan(data)
    r.ready_to_work()
    assert r.work() == "finished"


def test_a_ledger_loaded_again_keeps_what_is_in_doubt():
    data = plan(5)
    for band, state in zip(data["bands"], ("done", "partial", "failed", "interrupted", "rehearsed")):
        band["state"] = state
    data["bands"][1]["burned"] = dict(burn_mm=900.0, problems=["ended in an alarm"], notes=[])
    w = World()
    r = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep)
    w.runner = r
    r.add_plan(data)
    assert states(r) == ["done", "partial", "failed", "interrupted", "pending"]
    assert r.bands[1]["result"]["burn_mm"] == 900.0
    r.ready_to_work()
    assert r.work() == "needs_you"                       # the fifth burns; three wait for a decision
    assert states(r) == ["done", "partial", "failed", "interrupted", "done"]
    assert [c for c in w.sent if c.startswith("LOADFILE:")] == ["LOADFILE:/jobs/mug/t_05.lbrn2"]
    # and it goes out again the same way
    again = r.plan_files()[0]["bands"]
    assert [b["state"] for b in again] == ["done", "partial", "failed", "interrupted", "done"]


def test_a_crash_inside_the_runner_still_ends_with_the_laser_off():
    w, r = make(1)

    def boom(command, timeout):
        if command == "START":
            raise RuntimeError("socket gone")
        return World.lightburn(w, command, timeout)
    w.lightburn = boom
    r.ready_to_work()
    assert r.work() == "needs_you"
    assert not w.armed and w.disarms


def test_a_session_still_burning_is_not_reported_as_a_join():
    w, r = make(3)
    r.ready_to_work()
    seen = []
    real_sleep = w.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if r.current == "t_03" and r.phase == "burning" and not seen:
            seen.append(r.report()["joins"])
    r.sleep = sleep
    r.work()
    assert seen == [[]] and r.report()["joins"] == []


def test_the_eta_learns_from_the_bands_done():
    w, r = make(4)
    before = r.remaining_seconds()
    r.schedule(hold_at=w.wall() + 700)
    r.ready_to_work()
    r.work()
    assert r.stats["n"] == 2 and 0.85 < r.stats["ratio"] < 0.95
    assert r.remaining_seconds() < before / 2.0 + 60
    st = r.status()
    assert st["state"] == "held" and st["report"]["done"] == 2 and len(st["bands"]) == 4
    assert st["last"]["id"] == "t_02" and st["last"]["problems"] == []


# -- plans -------------------------------------------------------------------------------------

def test_plan_checks():
    with pytest.raises(PlanError, match="list of bands"):
        normalise_plan(dict(bands=[]))
    with pytest.raises(PlanError, match="full path"):
        normalise_plan(dict(plan(1), folder="jobs"))
    bad = plan(1)
    bad["bands"][0]["file"] = "../other/x.lbrn2"
    with pytest.raises(PlanError, match="plain"):
        normalise_plan(bad)
    bad = plan(1)
    bad["bands"][0]["file"] = "x.gcode"
    with pytest.raises(PlanError, match="plain"):
        normalise_plan(bad)
    bad = plan(1)
    del bad["bands"][0]["expect_burn_mm"]
    with pytest.raises(PlanError, match="expect_burn_mm"):
        normalise_plan(bad)
    with pytest.raises(PlanError, match="version"):
        normalise_plan(dict(plan(1), octoburn_plan=9))
    meta, bands = normalise_plan(dict(plan(2), folder="C:\\jobs\\mug"))
    assert bands[0]["path"] == "C:\\jobs\\mug\\t_01.lbrn2"


def test_a_version_1_plan_gets_its_angles_from_its_lines():
    data = plan(2, version=1)
    for b in data["bands"]:
        del b["y_deg"], b["x"], b["kind"]
    meta, bands = normalise_plan(data)
    assert meta["version"] == 1 and bands[0]["kind"] == "image" and bands[0]["x"] is None
    assert abs(bands[0]["y_deg"][0] - 100.5 * LINE) < 1e-9 and abs(bands[0]["y_deg"][1] - 159.5 * LINE) < 1e-9


def test_bands_marked_done_in_a_plan_are_not_burned():
    data = plan(3)
    data["bands"][0]["state"] = "done"
    w = World()
    r = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep)
    w.runner = r
    r.add_plan(data)
    r.ready_to_work()
    assert r.work() == "finished"
    assert [c for c in w.sent if c.startswith("LOADFILE:")] == ["LOADFILE:/jobs/mug/t_02.lbrn2",
                                                                "LOADFILE:/jobs/mug/t_03.lbrn2"]


def test_the_same_band_cannot_be_queued_twice_and_plans_must_arm_alike():
    w, r = make(2)
    with pytest.raises(PlanError, match="already in the queue"):
        r.add_plan(plan(2))
    other = plan(2, name="u")
    other["y_origin"] = 53.75
    with pytest.raises(PlanError, match="not one job"):
        r.add_plan(other)
    r.add_plan(plan(2, name="v", first_line=500))
    assert len(r.bands) == 4
    assert r.clear() == 4 and r.state == "empty"


def test_clock_times():
    now = time.mktime((2026, 11, 29, 18, 0, 0, 0, 0, -1))
    assert time.localtime(clock_time("23:00", now))[:5] == (2026, 11, 29, 23, 0)
    assert time.localtime(clock_time("06:05", now))[:5] == (2026, 11, 30, 6, 5)
    start = clock_time("06:05", now)
    assert time.localtime(clock_time("07:20", now, after=start))[:5] == (2026, 11, 30, 7, 20)
    assert clock_time(None, now) is None and clock_time(123.0, now) == 123.0
    with pytest.raises(ValueError):
        clock_time("25:00", now)
    with pytest.raises(ValueError):
        clock_time("soon", now)


# -- the real jobs -----------------------------------------------------------------------------

def _real(mug):
    return json.loads((DATA / "wrap_job_2026_11.json").read_text())[mug]


def _as_plan(rows):
    bands = [dict(file=b["file"], seconds=b["seconds"], expect_burn_mm=b["expect_burn_mm"], lines=b["lines"])
             for b in rows]
    return dict(folder="/jobs/mug", y_origin=rows[0]["y_origin"], lines_per_turn=rows[0]["lines_per_turn"], bands=bands)


@pytest.mark.parametrize("mug,count", [("mug1", 143), ("mug2", 93)])
def test_every_band_of_the_real_jobs_passes_its_own_check(mug, count):
    rows = _real(mug)
    assert len(rows) == count
    _, bands = normalise_plan(_as_plan(rows))
    notes = {}
    for band, row in zip(bands, rows):
        problems, n = check_band(band, row["burned"])
        assert problems == [], (band["id"], problems)
        if n:
            notes[band["id"]] = n[0]
    if mug == "mug1":
        # the audit of 29 Nov found exactly these two a whole line low (line 2475 was never burned)
        assert sorted(notes) == ["b2_04", "l1_05"]
        assert "line 2475 not burned" in notes["l1_05"] and "line 2437 burned twice" in notes["l1_05"]
    else:
        assert notes == {}


@pytest.mark.parametrize("mug", ["mug1", "mug2"])
def test_no_band_of_the_real_jobs_passes_as_its_neighbour(mug):
    # the fault the check exists for: Start pressed while the previous file was still loaded
    rows = _real(mug)
    _, bands = normalise_plan(_as_plan(rows))
    by_plan = {}
    for band, row in zip(bands, rows):
        by_plan.setdefault(row["plan"], []).append((band, row))
    tested = 0
    for pairs in by_plan.values():
        for (band, _), (_, prev_row) in zip(pairs[1:], pairs[:-1]):
            problems, _ = check_band(band, prev_row["burned"])
            assert problems, band["id"]
            tested += 1
    assert tested > 50


def test_mug_2_replayed_through_the_runner_with_its_three_sessions():
    """29 Nov 18:26 to 22:20 (held at Chris's word), 30 Nov 06:05 to 07:16 (held for 07:20),
    08:17 to 10:17 (finished): the same holds fall out, every band is burned once, and the report
    names the two joins."""
    rows = _real("mug2")
    w = World()
    r = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep)
    w.runner = r
    r.add_plan(_as_plan(rows))
    real = dict((row["file"][:-6], row["burned"]) for row in rows)
    w._entry = lambda band, fraction=1.0, alarm=False: dict(
        real[band["id"]], id="x", time=w.wall() - real[band["id"]]["duration_s"], end=w.wall(), alarm=alarm)
    w.wall0 = time.mktime((2026, 11, 29, 18, 26, 0, 0, 0, -1)) - w.t
    # session 1: he asks for a pause during bM2_21
    real_sleep = w.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if r.current == "bM2_21" and r.phase == "burning" and not r.hold_requested:
            r.hold()
    r.sleep = sleep
    r.schedule(hold_at="23:00")
    r.ready_to_work()
    assert r.work() == "held" and r.reason == "held at your request"
    assert r.report()["done"] == 45
    # session 2: 06:05 until 07:20
    r.sleep = real_sleep
    w.t += time.mktime((2026, 11, 29, 22, 30, 0, 0, 0, -1)) - w.wall()
    r.schedule(start_at="06:05", hold_at="07:20")
    assert r.ready_to_work() == "waiting"
    assert time.localtime(r.start_at)[:5] == (2026, 11, 30, 6, 5) and time.localtime(r.hold_at)[:5] == (2026, 11, 30, 7, 20)
    w.t += r.start_at - w.wall() + 1
    assert r.due()
    assert r.work() == "held" and "holding for 07:20" in r.reason
    done = r.report()["done"]
    assert 60 <= done <= 64                      # the real run stopped after 62
    assert time.localtime(w.wall())[:4] == (2026, 11, 30, 7)
    # session 3: to the end
    w.t += 3600
    r.schedule(hold_at=None)
    r.ready_to_work()
    assert r.work() == "finished"
    rep = r.report()
    assert rep["done"] == 93 and rep["notes"] == [] and rep["open"] == []
    assert abs(rep["burn_mm"] - rep["plan_mm"]) < 93 * 2
    assert [j["after"] for j in rep["joins"]] == ["bM2_21", r.bands[done - 1]["id"]]
    assert w.sent.count("START") == 93
    assert len(set(c for c in w.sent if c.startswith("LOADFILE:"))) == 93
    assert not w.armed
