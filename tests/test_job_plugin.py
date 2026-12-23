"""The job queue wired into the plugin (jobio.py and the job_* commands): the real arm path, the
real pre-flight, the ledger on disk. LightBurn and the bridge's motion are faked."""
import json
import time

import pytest

from helpers import Rig
from test_plugin import BridgeSender, make_plugin, module, rotary_result  # noqa: F401 - module is a fixture

N = 4774
LINE = 360.0 / N


def plan(n=2):
    bands = []
    for i in range(n):
        j0, j1 = 100 + i * 60, 160 + i * 60
        bands.append(dict(file="t_%02d.lbrn2" % (i + 1), seconds=300, expect_burn_mm=2500, kind="image",
                          lines=[j0, j1], y_deg=[(j0 + 0.5) * LINE, (j1 - 0.5) * LINE]))
    return dict(octoburn_plan=2, name="t", folder="/jobs/mug", mode="rotary", y_origin=30.0, lines_per_turn=N,
                bands=bands)


class FakeLightBurn(object):
    """Answers like LightBurn; a Start makes the fake bridge run for a while, then hands the plugin
    the burn record the real bridge would have written."""

    def __init__(self, world):
        self.w = world

    def ask(self, command, timeout=None):
        w = self.w
        w.sent.append(command)
        if command == "PING":
            return "OK"
        if command == "STATUS":
            return "!" if w.run_until else "OK"
        if command.startswith("LOADFILE:"):
            w.loaded = command[9:]
            return "OK"
        if command == "START":
            band = next(b for b in w.p._queue.bands if b["path"] == w.loaded)
            w.armed_at_start.append(w.p._grbl.context.laser_armed()[0] if w.p._grbl.context else None)
            w.arm_left.append(w.p._grbl.context.laser_until - time.monotonic() if w.p._grbl.context else None)
            w.run_until = w.t + 3 + 270
            w.entry_at = (w.run_until + 10, dict(id="b%d" % len(w.sent), time=0, end=0, duration_s=270.0,
                                                 burn_mm=band["expect_mm"], energy_j=280.0, alarm=False,
                                                 bounds=[3.0, band["y_deg"][0], 120.0, band["y_deg"][1]]))
            return "OK"


class World(object):
    def __init__(self, p):
        self.p, self.t = p, 5000.0
        self.sent, self.armed_at_start, self.arm_left = [], [], []
        self.loaded = self.run_until = self.entry_at = None

    def clock(self):
        return self.t

    def wall(self):
        return 1796000000.0 + self.t

    def sleep(self, s):
        self.t += s
        if self.run_until and self.t >= self.run_until:
            self.run_until = None
        if self.entry_at and self.t >= self.entry_at[0]:
            entry, self.entry_at = self.entry_at[1], None
            self.p._queue.burn_finished(entry)


def ready(module, tmp_path, seated=True, client="192.0.2.7"):
    from lhp_pkg import grbl_bridge, jobio
    rig = Rig()
    p = make_plugin(module, rig, tmp_path)
    p._grbl = grbl_bridge.Bridge(BridgeSender())
    p._rotary = dict(rotary_result(), finished=1795975858.1)
    p._settings.values["laser_modules"] = "10W = 5.75, 0, 0"
    p._settings.values["selected_module"] = "10W"
    p._grbl_client = client
    if seated:
        p._printer.machine.security, p._printer.machine.roll = 0, 1
    w = World(p)
    p._queue = jobio.new_runner(p, clock=w.clock, wall=w.wall, sleep=w.sleep)
    p._queue.io.sleep = w.sleep
    p._queue.io.make_lightburn = lambda host: FakeLightBurn(w)
    real_state = p._grbl.state
    p._queue.io.bridge_state = lambda: "Run" if w.run_until else real_state()
    p._queue_go = lambda: p._queue.work()               # in this thread, on the fake clock
    return p, w


def test_two_bands_through_the_plugins_own_arm_and_disarm(module, tmp_path):
    p, w = ready(module, tmp_path)
    out = p._api_job_load(dict(plan=plan(2)))
    assert out["added"] == ["t"] and out["job"]["state"] == "ready"
    out = p._api_job_start({})
    q = p._queue
    assert q.state == "finished" and [b["state"] for b in q.bands] == ["done", "done"]
    assert w.armed_at_start == [True, True]                         # really armed when Start was pressed
    assert all(abs(left - (300 / 60.0 * 1.5 + 8) * 60) < 5 for left in w.arm_left)   # for the band, not 30 min
    assert p._grbl.context is None                                    # and really off afterwards
    assert [c for c in w.sent if c.startswith("LOADFILE:")] == ["LOADFILE:/jobs/mug/t_01.lbrn2",
                                                                "LOADFILE:/jobs/mug/t_02.lbrn2"]
    st = p._status()["job"]
    assert st["state"] == "finished" and st["safe_to_open"] is True and st["lightburn"] == "192.0.2.7"
    assert st["report"]["done"] == 2
    led = p._api_job_report({})
    assert [b["state"] for b in led["ledger"]["bands"]] == ["done", "done"]
    assert any("FINISHED" in line for line in p._log)
    assert {"type": "job"} in p._plugin_manager.sent


def test_the_bridge_is_armed_at_the_plans_origin(module, tmp_path):
    p, w = ready(module, tmp_path)
    seen = []
    real = p._api_bridge_mode

    def spy(data):
        seen.append(dict(data))
        return real(data)
    p._api_bridge_mode = spy
    p._api_job_load(dict(plan=plan(1)))
    p._api_job_start({})
    assert seen == [dict(mode="rotary", y_origin=30.0, laser=True, arm_minutes=300 / 60.0 * 1.5 + 8, dry_run=False)]


def test_a_laser_lying_beside_the_machine_is_not_fitted_27_nov(module, tmp_path):
    # M1006 names it (its cable is in); its own report says state 0x4, roll -86: on its side.
    p, w = ready(module, tmp_path, seated=False)
    p._api_job_load(dict(plan=plan(2)))
    p._api_job_start({})
    q = p._queue
    assert q.state == "needs_you" and "not on the head" in q.reason and "roll -86" in q.reason
    assert w.sent == [] and p._grbl.context is None
    assert [b["state"] for b in q.bands] == ["pending", "pending"]


def test_a_printer_that_does_not_answer_is_nudged_then_asked_again_28_nov(module, tmp_path):
    from lhp_pkg import gcode
    p, w = ready(module, tmp_path)
    real, calls = p._detect, []

    def detect():
        calls.append(1)
        if len(calls) == 1:
            raise gcode.Timeout("the printer did not reach marker 1368 in 30 s")
        return real()
    p._detect = detect
    p._api_job_load(dict(plan=plan(1)))
    p._api_job_start({})
    assert p._queue.state == "finished"
    assert p._printer.inner.fake_acks == 1
    assert any("Nudging" in line for line in p._log)


def test_a_printer_that_never_answers_holds_after_two_nudges(module, tmp_path):
    from lhp_pkg import gcode
    p, w = ready(module, tmp_path)

    def detect():
        raise gcode.Timeout("the printer did not reach marker 1 in 30 s")
    p._detect = detect
    p._api_job_load(dict(plan=plan(1)))
    p._api_job_start({})
    assert p._queue.state == "needs_you" and "does not answer" in p._queue.reason
    assert p._printer.inner.fake_acks == 2 and w.sent == []


def test_lightburn_is_asked_only_where_its_connection_came_from_or_the_setting(module, tmp_path):
    from lhp_pkg import jobio
    p, w = ready(module, tmp_path, client=None)
    p._api_job_load(dict(plan=plan(1)))
    p._api_job_start({})
    assert p._queue.state == "needs_you" and "not connected to the bridge" in p._queue.reason
    assert w.sent == []
    io = jobio.JobIO(p)
    assert io.host() is None
    p._grbl_client = "192.0.2.7"
    assert io.host() == "192.0.2.7"
    p._settings.values["lightburn_host"] = "studio-mac.test"
    assert io.host() == "studio-mac.test"
    p._settings.values["lightburn_host"] = "bad host; rm"
    with pytest.raises(Exception, match="not a host name"):
        io.host()
    # an address in an API call is not used
    p._settings.values["lightburn_host"] = ""
    p._api_job_load(dict(plan=dict(plan(1), name="u", bands=[dict(plan(1)["bands"][0], file="u_01.lbrn2")]),
                         host="203.0.113.9", replace=True))
    assert io.host() == "192.0.2.7"


def test_the_ledger_survives_a_restart_and_comes_back_held(module, tmp_path):
    p, w = ready(module, tmp_path)
    p._api_job_load(dict(plan=plan(3)))
    real_sleep = w.sleep
    snapshot = []

    def sleep(s):
        real_sleep(s)
        if p._queue.current == "t_02" and p._queue.phase == "burning" and not snapshot:
            snapshot.append((tmp_path / "job.json").read_text())
    p._queue.sleep = sleep
    p._api_job_start({})
    assert snapshot
    (tmp_path / "job.json").write_text(snapshot[0])                 # as the disk was when OctoPrint died
    p2, _ = ready(module, tmp_path)
    p2._queue = None
    p2._queue_start()
    p2._queue_watching = False
    q = p2._queue
    assert q.state == "held" and "restarted" in q.reason
    assert [b["state"] for b in q.bands] == ["done", "interrupted", "pending"]
    assert any("from before the restart" in line for line in p2._log)


def test_a_damaged_ledger_is_kept_aside_and_said(module, tmp_path):
    from lhp_pkg import jobio
    jobio.save_ledger(str(tmp_path), dict(state="held", bands=[], plans=[]))
    jobio.save_ledger(str(tmp_path), dict(state="held", bands=[dict(id="a")], plans=[]))
    assert (tmp_path / "job.json.bak").exists() and not (tmp_path / "job.json.new").exists()
    (tmp_path / "job.json").write_text("{ half a file")
    data, problem = jobio.load_ledger(str(tmp_path))
    assert data["bands"] == [] and "copy before it" in problem
    (tmp_path / "job.json.bak").write_text("also broken")
    data, problem = jobio.load_ledger(str(tmp_path))
    assert data is None and "job.json.damaged" in problem and (tmp_path / "job.json.damaged").exists()
    assert jobio.load_ledger(str(tmp_path / "nowhere")) == (None, None)


def test_the_automatic_mode_keeps_its_hands_off_while_the_queue_runs(module, tmp_path):
    p, w = ready(module, tmp_path)
    p._settings.values["auto_mode"] = True
    p._homed, p._homed_at = True, 0.0
    p._detected = dict(laser=True, rotary=True)
    p._api_job_load(dict(plan=plan(1)))
    p._queue.schedule(start_at=w.wall() + 3600)
    p._queue.ready_to_work()
    assert p._queue_busy() and p._auto_mode_step() is None and p._grbl.context is None
    p._queue.hold()
    assert not p._queue_busy()
    assert p._auto_mode_step() is not None and p._grbl.context is not None


def test_arm_minutes_is_checked(module, tmp_path):
    p, w = ready(module, tmp_path)
    with pytest.raises(ValueError, match="arm_minutes"):
        p._api_bridge_mode(dict(mode="rotary", laser=True, arm_minutes=0.2))
    with pytest.raises(ValueError, match="arm_minutes"):
        p._api_bridge_mode(dict(mode="rotary", laser=True, arm_minutes=900))
    p._api_bridge_mode(dict(mode="rotary", laser=True, arm_minutes=12.5))
    left = p._grbl.context.laser_until - time.monotonic()
    assert 12.3 * 60 < left <= 12.5 * 60


def test_hold_stop_band_and_clear_commands(module, tmp_path):
    p, w = ready(module, tmp_path)
    p._api_job_load(dict(plan=plan(3)))
    with pytest.raises(ValueError, match="not running"):
        p._api_job_hold({})
    with pytest.raises(ValueError, match="not burning"):
        p._api_job_stop({})
    p._api_job_hold(dict(at="23:00"))
    assert p._queue.hold_at is not None
    p._api_job_hold(dict(clear=True))
    assert p._queue.hold_at is None
    with pytest.raises(ValueError, match="accept, retry or skip"):
        p._api_job_band(dict(id="t_01", action="burn"))
    p._api_job_band(dict(id="t_03", action="skip"))
    p._api_job_start({})
    assert [b["state"] for b in p._queue.bands] == ["done", "done", "skipped"] and p._queue.state == "finished"
    assert p._api_job_clear({})["cleared"] == 3 and p._status()["job"]["state"] == "empty"
    with pytest.raises(ValueError, match="give a plan"):
        p._api_job_load({})


def test_the_record_fingerprint_follows_the_shape_only():
    from lhp_pkg import jobio
    r = dict(rotary_result(), finished=1.0)
    a = jobio.record_digest(r)
    assert a == jobio.record_digest(dict(r, stale=dict(reason="x"), last_check=dict(ok=True), profile_note="n"))
    assert a != jobio.record_digest(dict(r, runout=[dict(y=60.0, e=1.2, phase_deg=270.0)]))
    assert a != jobio.record_digest(dict(r, profile=[[25.0, 39.0], [216.0, 30.0]]))
    assert jobio.record_digest(None) is None


def test_seated_problem_wording():
    from lhp_pkg import jobio
    ok = dict(laser=True, module="2W IR", toolhead="2W RED LASER", security=dict(state=0, roll=0, pitch=0, temp=30))
    assert jobio.seated_problem(ok) is None
    parked = dict(ok, security=dict(state=4, roll=-89, pitch=2, temp=24))
    assert "2W IR is plugged in but not on the head" in jobio.seated_problem(parked)
    hot = dict(ok, security=dict(state=2, roll=0, pitch=0, temp=70))
    assert "safety state is 0x2" in jobio.seated_problem(hot)
    assert "no laser" in jobio.seated_problem(dict(laser=False, toolhead="unknown"))
    assert "did not report" in jobio.seated_problem(dict(ok, security=None))


def test_the_hang_rule_asks_whether_a_bridge_job_is_being_sent(module, tmp_path):
    p, w = ready(module, tmp_path)
    p._link_start()
    p._link_running = False
    assert p._link.hang_s == 8.0 and p._link.running == p._link_burning
    assert p._link_burning() is False                      # no mode: nothing is being sent
    p._api_bridge_mode(dict(mode="rotary", laser=True))
    assert p._link_burning() is False                      # armed and idle is not burning
    p._grbl.busy_until = p._grbl.clock() + 30.0
    assert p._link_burning() is True
    p._printer.inner.operational = False
    try:
        p._printer.is_operational = lambda: False
        assert p._link_burning() is False                  # a closed connection is the disconnect handler's business
    finally:
        del p._printer.is_operational
    p._settings.values["link_hang_s"] = 2.0                # shorter than two of the printer's reports: refused
    p._link_start()
    p._link_running = False
    assert any("bad settings" in line for line in p._log)


def test_detect_says_whether_the_laser_is_on_the_head_not_just_whose_cable_is_in(module, tmp_path):
    p, w = ready(module, tmp_path, seated=False)
    d = p._detect()
    assert d["module"] == "10W" and d["laser"] is True          # the cable is in
    assert d["on_head"] is False and d["will_fire"] is False
    assert "plugged in but not on the head" in d["problem"]
    p._printer.machine.security, p._printer.machine.roll = 0, 1
    d = p._detect()
    assert d["on_head"] is True and d["problem"] is None and d["will_fire"] is True
    p._printer.machine.security = 0x8                              # level, but the door bit is set
    d = p._detect()
    assert d["on_head"] is True and "safety state is 0x8" in d["problem"]


def test_the_door_opened_mid_band_is_an_incident_even_if_it_is_shut_again(module, tmp_path):
    from lhp_pkg import jobio
    p, w = ready(module, tmp_path)
    io = p._queue.io
    assert io.incident() is None                              # nothing armed: nothing to say
    io.arm(dict(mode="rotary", y_origin=30.0), 12.0, False)
    assert io.incident() is None and p._grbl.context.laser_armed()[0]
    p._door_seen("open")
    p._door_seen("closed")                                    # opened and shut again within the band
    assert "door was opened during the band" in io.incident()
    io.disarm("test")
    assert io.incident() is None
    # a door opened BEFORE the band is not this band's incident
    io.arm(dict(mode="rotary", y_origin=30.0), 12.0, False)
    assert io.incident() is None
    # someone disarms by hand, or switches the mode
    p._api_bridge_laser(dict(laser=False))
    assert "disarmed during the band" in io.incident()
    io.arm(dict(mode="rotary", y_origin=30.0), 12.0, False)
    p._api_bridge_mode(dict(mode="rotary"))
    assert "mode was changed" in io.incident()
    # a rehearsal is never "disarmed": it has no arm
    io.arm(dict(mode="rotary", y_origin=30.0), 12.0, True)
    assert io.incident() is None
    # the laser itself reports trouble mid-band
    io.arm(dict(mode="rotary", y_origin=30.0), 12.0, False)
    p._security_seen = (time.time() + 1, dict(state=2, roll=0, pitch=0, temp=71))
    assert "safety state 0x2" in io.incident()


def test_a_band_with_the_door_opened_is_stopped_and_left_part_burned(module, tmp_path):
    p, w = ready(module, tmp_path)
    p._api_job_load(dict(plan=plan(2)))
    real_sleep = w.sleep

    def sleep(s):
        real_sleep(s)
        if p._queue.phase == "burning" and w.run_until and w.t > w.run_until - 150 and not getattr(w, "opened", False):
            w.opened = True
            p._door_seen("open")
            # the bridge's real record of what burned so far arrives ten seconds after the stop
            w.run_until = None
            w.entry_at = (w.t + 10, dict(w.entry_at[1], burn_mm=1200.0))
    p._queue.sleep = sleep
    p._api_job_start({})
    q = p._queue
    assert q.state == "needs_you" and "door was opened" in q.reason
    assert [b["state"] for b in q.bands] == ["partial", "pending"]
    assert p._grbl.context is None                            # stopped and off
    assert q.bands[0]["result"]["burn_mm"] == 1200.0


def test_a_rehearsal_hands_the_queue_what_would_have_burned_and_keeps_out_of_the_burn_history(module, tmp_path):
    p, w = ready(module, tmp_path)
    from lhp_pkg import burns
    tracker = p._rehearsal_tracker()
    assert tracker is p._rehearsal_tracker() and tracker is not p._burns_tracker()
    ctx = types_ctx = type("Ctx", (), dict(mode="rotary", module="10W", focus_z=None))()
    tracker.move(dict(u=10.0, v=100.0, fire=True, power=255.0, minutes=0.01), (3.0, 100.0), ctx)
    tracker.move(dict(u=3.0, v=100.08, fire=True, power=255.0, minutes=0.01), (10.0, 100.08), ctx)
    job = None
    tracker.clock = lambda: 0.0
    tracker.step("Idle")
    tracker.clock = lambda: 60.0
    job = tracker.step("Idle")
    assert job is not None
    got = []
    p._queue.burn_finished = got.append
    entry = p._rehearsal_record(job)
    assert entry["dry_run"] is True and entry["burn_mm"] == 14.0 and entry["bounds"] == [3.0, 100.0, 10.0, 100.08]
    assert got == [entry] and p._burns().entries() == []
    assert any("Rehearsal finished (beam off): it would burn 14 mm" in line for line in p._log)


def test_after_a_hang_power_cut_nothing_burns_until_the_angle_is_acknowledged(module, tmp_path):
    p, w = ready(module, tmp_path)
    p._link_start()
    p._link_running = False
    p._api_job_load(dict(plan=plan(2)))
    # the hang rule fires mid-band
    p._link.hang = dict(at=1.0, silent_s=9.1, last_b=-127.82, last_line="G1 X166.2 Y140.1 B-127.820 S255 F1000")
    p._link.powered_off = True
    p._link_hang_keep()
    assert json.loads((tmp_path / "hang.json").read_text())["last_b"] == -127.82
    # OctoPrint is restarted with the printer: the block is still there
    p2, w2 = ready(module, tmp_path)
    saved = p._queue.export()
    p2._queue = None
    (tmp_path / "job.json").write_text(json.dumps(dict(saved, saved_at=1.0)))
    p2._queue_start()
    p2._queue_watching = False
    from lhp_pkg import jobio
    p2._queue = jobio.new_runner(p2, clock=w2.clock, wall=w2.wall, sleep=w2.sleep, saved=json.loads((tmp_path / "job.json").read_text()))
    p2._queue.io.sleep = w2.sleep
    p2._queue.io.make_lightburn = lambda host: FakeLightBurn(w2)
    real_state = p2._grbl.state
    p2._queue.io.bridge_state = lambda: "Run" if w2.run_until else real_state()
    p2._queue_go = lambda: p2._queue.work()
    assert p2._hang["last_b"] == -127.82 and p2._status()["job"]["hang"]["last_b"] == -127.82
    p2._api_job_start({})
    assert p2._queue.state == "needs_you"
    assert "power was cut" in p2._queue.reason and "G92 B-127.820" in p2._queue.reason
    assert w2.sent == [] and p2._grbl.context is None
    with pytest.raises(ValueError, match="angle_restored"):
        p2._api_job_hang_ack({})
    p2._link_start()
    p2._link_running = False
    p2._link.powered_off = True
    p2._api_job_hang_ack(dict(angle_restored=True))
    assert p2._hang is None and not (tmp_path / "hang.json").exists() and p2._link.powered_off is False
    assert p2._status()["job"]["hang"] is None
    with pytest.raises(ValueError, match="no hang"):
        p2._api_job_hang_ack(dict(angle_restored=True))
    p2._api_job_start({})
    assert p2._queue.state == "finished"


def test_the_queue_moves_nothing_with_the_door_open_not_even_a_rehearsal(module, tmp_path):
    # 2026-11-30 12:27: a beam-off rehearsal ran while the enclosure door stood open
    p, w = ready(module, tmp_path)
    p._api_job_load(dict(plan=plan(2)))
    p._printer.machine.door = "open" if hasattr(p._printer.machine, "door") else None
    real_detect = p._detect

    def detect():
        d = real_detect()
        p._door = (time.time(), "open")          # as M1010 reports it
        return d
    p._detect = detect
    for dry in (True, False):
        p._api_job_start(dict(dry_run=dry))
        q = p._queue
        assert q.state == "needs_you" and "door is open" in q.reason and "rehearsal or not" in q.reason
        assert w.sent == [] and p._grbl.context is None
        assert [b["state"] for b in q.bands] == ["pending", "pending"]
    p._detect = real_detect
    p._door = (time.time(), "closed")
    p._api_job_start(dict(dry_run=False))
    assert p._queue.state == "finished"
