"""What a mutation run found untested in the beam-safety work: each of these fails when one fix is
taken out again (2026-12-22)."""
import socket

import pytest

from lhp_pkg import grbl_bridge as gb
from lhp_pkg import rotary_gcode as rg

import test_grbl_bridge as tb
import test_plugin as tp
import test_closeup_plugin as tc
from test_plugin import module                                   # noqa: F401 - the fixture

NAN = float("nan")


def pointer_rig(**kw):
    clock, ctx, sender, bridge, session = tb.flat_rig(armed=False, **kw)
    bridge.set_pointer(dict(kind="spot", s_max=10, until=clock.t + 60))
    return clock, ctx, sender, bridge, session


def burning_rig(*more):
    """An armed flat burn part-way out: the M3 and some burn lines sent, more queued."""
    clock, ctx, sender, bridge, session = tb.flat_rig()
    sender.instant = False
    for l in tb.HEAD + ("G0 X10 Y10", "G1 X300 S200 F1200") + more:
        assert session.handle(l) == "ok"
    tb.printer(sender, bridge, 12)
    assert tb.laser(sender).power == 200
    return clock, ctx, sender, bridge, session


def m3s(sender):
    return [l for l, c in sender.lines if l.startswith("M3")]


# -- the Fire button ---------------------------------------------------------------------------------

@pytest.mark.parametrize("press", [("M3 S10",), ("M3", "G1 F100 S10")])
def test_fire_pressed_while_the_plugin_moves_the_head_lights_nothing(press):
    clock, ctx, sender, bridge, session = pointer_rig()
    bridge.lock_out("taking a photo")
    for l in press:
        session.handle(l)
    tb.printer(sender, bridge)
    assert tb.laser(sender).power == 0 and not bridge.pointer_lit
    bridge.lock_release()
    tb.printer(sender, bridge)
    assert tb.laser(sender).power == 0


@pytest.mark.parametrize("press", [("M3 S10",), ("M3", "G1 F100 S10")])
def test_fire_pressed_during_a_pause_is_not_lit_by_the_resume(press):
    clock, ctx, sender, bridge, session = pointer_rig()
    bridge.hold()
    for l in press:
        session.handle(l)
    tb.printer(sender, bridge)
    bridge.resume()
    tb.printer(sender, bridge)
    assert tb.laser(sender).power == 0 and not bridge.pointer_lit


def test_an_s_word_with_the_laser_switched_off_lights_nothing():
    clock, ctx, sender, bridge, session = pointer_rig()
    for l in ("M3 S10", "M5"):
        assert session.handle(l) == "ok"
    tb.printer(sender, bridge)
    assert tb.laser(sender).power == 0
    session.handle("G1 F100 S10")                        # an S word, but no M3 since the M5
    tb.printer(sender, bridge)
    assert tb.laser(sender).power == 0 and not bridge.pointer_lit


def test_fire_while_the_laser_is_armed_is_not_the_pointer():
    clock, ctx, sender, bridge, session = tb.flat_rig(armed=True)
    bridge.set_pointer(dict(kind="spot", s_max=10, until=clock.t + 60))
    session.handle("M3 S40")
    tb.printer(sender, bridge)
    assert tb.laser(sender).power == 0 and not bridge.pointer_lit


@pytest.mark.parametrize("release", ["S0", "M5"])
def test_a_released_fire_button_is_no_longer_held(release):
    clock, ctx, sender, bridge, session = pointer_rig()
    session.handle("M3 S10")
    tb.printer(sender, bridge)
    assert bridge.pointer_lit and tb.laser(sender).power == 10
    session.handle(release)
    tb.printer(sender, bridge)
    assert tb.laser(sender).power == 0 and not bridge.pointer_lit
    sent = len(sender.lines)
    bridge.set_pointer(None)                             # nothing is lit: nothing more to switch off
    assert len(sender.lines) == sent


def test_a_resume_never_relights_after_the_pointer():
    clock, ctx, sender, bridge, session = pointer_rig()
    session.handle("M3 S10")
    tb.printer(sender, bridge)
    bridge.window = 0
    session.handle("S0")                                 # released: its M5 is still in the queue
    bridge.hold()
    bridge.window = 2
    sender.lines[:] = []
    bridge.resume()
    tb.printer(sender, bridge)
    assert m3s(sender) == []


def test_a_refused_line_ends_a_held_fire_button_for_good():
    clock, ctx, sender, bridge, session = pointer_rig()
    session.handle("M3 S10")
    tb.printer(sender, bridge)
    assert bridge.pointer_lit
    assert "error" in session.handle("G2 X10 Y10 I5")    # refused: an alarm
    assert bridge.state() == "Alarm" and tb.laser(sender).power == 0 and not bridge.pointer_lit


# -- the door, the stops and the bookkeeping behind them ---------------------------------------------

def test_the_door_stops_a_burn_that_is_all_sent_while_the_beam_is_still_on():
    clock, ctx, sender, bridge, session = tb.flat_rig()
    for l in tb.HEAD + ("G0 X10 Y10", "G1 X300 S200 F1200"):                        # LightBurn's M5 has not come
        assert session.handle(l) == "ok"
    tb.printer(sender, bridge)
    clock.t = bridge.busy_until + 0.1                    # done by the estimate; the firmware still holds S200
    bridge.last_input = clock.t                          # LightBurn is still talking: no starvation M5
    bridge.pump()
    assert bridge.state() == "Idle" and tb.laser(sender).power == 200
    ctx.laser_until = None
    assert bridge.door_opened("the enclosure door opened") is True
    assert sender.urgent_lines == ["M410"] and tb.laser(sender).power == 0 and bridge.state() == "Alarm"


def test_a_burn_the_starvation_guard_ended_is_over():
    clock, ctx, sender, bridge, session = tb.flat_rig()
    for l in tb.HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200"):                         # LightBurn goes away, no M5
        assert session.handle(l) == "ok"
    tb.printer(sender, bridge)
    clock.t = bridge.busy_until + 60
    bridge.pump()
    bridge.pump()
    assert tb.laser(sender).power == 0
    assert bridge.door_opened("door") is False and not bridge.error                 # nothing burning: no alarm
    sender.lines[:] = []
    bridge.hold()
    bridge.resume()
    tb.printer(sender, bridge)
    assert m3s(sender) == []                             # and no laser-on for a pause to bring back


def test_a_stop_mid_burn_leaves_nothing_burning_and_nothing_to_relight():
    clock, ctx, sender, bridge, session = burning_rig()
    bridge.reset()                                       # LightBurn's Stop
    assert tb.laser(sender).power == 0
    assert bridge.door_opened("door") is False and bridge.state() == "Idle"
    sender.lines[:] = []
    bridge.hold()
    bridge.resume()
    tb.printer(sender, bridge)
    assert m3s(sender) == []


def test_a_mode_change_after_the_last_burn_line_stops_the_burn():
    clock, ctx, sender, bridge, session = tb.flat_rig()
    for l in tb.HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200"):
        assert session.handle(l) == "ok"
    tb.printer(sender, bridge)                           # all sent, the beam still on
    assert tb.laser(sender).power == 200
    bridge.set_context(gb.FlatContext(20.5, laser_until=None, clock=clock, module="10W"))
    assert tb.laser(sender).power == 0 and sender.urgent_lines == ["M410"]
    assert bridge.door_opened("door") is False and not bridge.error
    sender.lines[:] = []
    bridge.hold()
    bridge.resume()
    tb.printer(sender, bridge)
    assert m3s(sender) == []


@pytest.mark.parametrize("end", ["stop", "resume"])
def test_a_pause_that_is_over_leaves_no_laser_on_behind(end):
    clock, ctx, sender, bridge, session = burning_rig("M5")
    bridge.hold()
    if end == "stop":
        bridge.reset()
    else:
        bridge.resume()
        tb.printer(sender, bridge)
    bridge.set_context(None)                             # the mode is turned off in OctoPrint
    sender.lines[:] = []
    bridge.hold()                                        # LightBurn's "!" and "~" with no mode picked
    bridge.resume()
    tb.printer(sender, bridge)
    assert m3s(sender) == []


def test_the_door_stopping_a_burn_switches_the_pointer_off_too():
    clock, ctx, sender, bridge, session = tb.flat_rig()
    sender.instant = False
    bridge.set_pointer(dict(kind="cross", dx=1.0, dy=2.0, until=clock.t + 600))
    for l in tb.HEAD + ("G0 X10 Y10", "G1 X300 S200 F1200"):
        assert session.handle(l) == "ok"
    tb.printer(sender, bridge, 12)
    assert bridge.door_opened("door") is True
    assert bridge.pointer is None and ("M2002 T3 P0", False) in sender.lines


def test_fail_switches_the_crosshair_off_and_keeps_the_first_alarm():
    clock, ctx, sender, bridge, session = tb.flat_rig(armed=False)
    bridge.set_pointer(dict(kind="cross", dx=1.0, dy=2.0, until=clock.t + 60))
    bridge.fail("first")
    assert bridge.pointer is None and ("M2002 T3 P0", False) in sender.lines
    bridge.fail("second")
    assert bridge.error == "first" and sender.urgent_lines == ["M410"]


def test_a_bug_while_translating_a_line_stops_the_burn_at_the_bridge_itself():
    clock, ctx, sender, bridge, session = burning_rig()

    def bug(line):
        raise RuntimeError("a bug")
    bridge.reader.feed_line = bug
    with pytest.raises(gb.BridgeError, match="could not handle"):
        bridge.gcode("G1 X310 S200 F1200")
    assert bridge.state() == "Alarm" and sender.urgent_lines == ["M410"]
    tb.printer(sender, bridge)
    assert tb.laser(sender).power == 0


def test_the_same_bug_through_the_session_also_stops_the_burn():
    clock, ctx, sender, bridge, session = burning_rig()

    def bug(line):
        raise RuntimeError("a bug")
    bridge.reader.feed_line = bug
    assert "error:" in session.handle("G1 X310 S200 F1200")
    tb.printer(sender, bridge)
    assert bridge.state() == "Alarm" and sender.urgent_lines == ["M410"] and tb.laser(sender).power == 0


def test_the_arm_is_read_once_so_the_door_cannot_clear_it_between_two_looks():
    clock = tb.Clock()

    class Racy(gb._Context):
        looks = None

        @property
        def laser_until(self):
            if self.looks is None:
                return self._until
            self.looks += 1
            return self._until if self.looks == 1 else None       # the door's thread cleared it after the first look

        @laser_until.setter
        def laser_until(self, value):
            self._until = value
    ctx = Racy(laser_until=clock.t + 900, clock=clock)
    ctx.looks = 0
    assert ctx.laser_armed() == (True, "")


@pytest.mark.parametrize("line", ["M2002", "M2002 L1"])
def test_only_m2_ends_the_job(line):
    clock, ctx, sender, bridge, session = tb.flat_rig()
    for l in tb.HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200"):
        assert session.handle(l) == "ok"
    assert session.handle(line) == "ok"
    assert bridge.job is not None and bridge.job_armed, line


# -- the reader --------------------------------------------------------------------------------------

def test_the_reader_itself_refuses_a_zero_feed():
    r = rg.Reader(axes=("X", "Y"))
    for l in ("G90", "M3", "G0 X10 Y10"):
        r.feed_line(l)
    with pytest.raises(rg.TranslateError, match="not a feed rate"):
        r.feed_line("G1 X20 S10 F0")


def test_the_reader_itself_refuses_a_layer_speed_it_cannot_read():
    with pytest.raises(rg.TranslateError, match="layer's speed"):
        rg.Reader(axes=("X", "Y")).feed_line("; Cut @ 1.2.3 mm/min")


# -- the plugin: the door, arming, disarming -----------------------------------------------------------

def test_disarm_puts_out_a_held_fire_button(module, tmp_path):
    from lhp_pkg import grbl_bridge
    p = tp._armed_flat(module, tmp_path)                 # flat mode picked, the laser not armed
    bridge = p._grbl
    bridge.set_pointer(dict(kind="spot", s_max=10, until=bridge.clock() + 60))
    session = grbl_bridge.GrblSession(bridge, lambda text: None)
    assert session.handle("M3 S10") == "ok"
    bridge.pump()
    bridge.on_sent("M3 S10", bridge.gen)
    assert bridge.pointer_lit and bridge.state() == "Idle" and bridge.sender.lines[-1][0] == "M3 S10"
    p._api_bridge_laser(dict(laser=False))
    assert bridge.sender.lines[-1] == ("M5", False) and not bridge.pointer_lit


def test_arming_while_the_mode_is_turned_off_is_refused_in_words(module, tmp_path):
    p = tp._armed_flat(module, tmp_path)
    real = p._laser_on_head

    def slow():
        out = real()
        p._grbl.set_context(None)                        # the mode goes off while the laser is asked where it is
        return out
    p._laser_on_head = slow
    with pytest.raises(ValueError, match="turned off while"):
        p._api_bridge_laser(dict(laser=True))


def test_a_door_report_during_the_door_question_itself_refuses_the_arm(module, tmp_path):
    p = tp._armed_flat(module, tmp_path)
    real_run = p._bridge.run
    asked = []

    def run(cmds, timeout=60.0):
        if cmds == ["M1010"] and not asked:              # the arm's own question, not the later status reads
            asked.append(1)
            p.gcode_received(None, "laser limit: 10")    # it opens while M1010's "closed" is on its way back
        return real_run(cmds, timeout)
    p._bridge.run = run
    with pytest.raises(ValueError, match="door opened while"):
        p._api_bridge_laser(dict(laser=True))
    assert p._grbl.context.laser_until is None


def test_a_refused_web_request_is_logged_as_one(module, tmp_path):
    p = tp._armed_flat(module, tmp_path)
    logs = []
    p._log_line = logs.append
    ours, theirs = socket.socketpair()
    theirs.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    p._grbl_stop.clear()
    p._bridge_serve(ours, "127.0.0.1")                   # returns once the session has refused it
    theirs.close()
    assert any("web request" in l for l in logs) and not any("laser off" in l for l in logs)
    assert p._grbl.sender.urgent_lines == []


# -- the upgrade and the settings ----------------------------------------------------------------------

def test_the_settings_version_is_what_makes_octoprint_run_the_migration(module, tmp_path):
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    assert p.get_settings_version() >= 2                 # OctoPrint migrates only above the stored version (1)


def test_an_old_install_with_data_but_no_saved_settings_keeps_its_backlash(module, tmp_path):
    (tmp_path / "here.json").write_text("{}")            # it probed something once
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    writes = {}
    p._settings.set = lambda path, value: writes.update({path[0]: value})
    p._settings.global_get = lambda path, **kw: {}
    p.on_settings_migrate(p.get_settings_version(), None)
    assert writes == dict(bridge_backlash_x=0.52)


def test_the_module_gap_cannot_be_saved_above_the_bare_hood(module, tmp_path):
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    with pytest.raises(ValueError, match="module_gap"):
        p.on_settings_save(dict(module_gap=10.5))
    p.on_settings_save(dict(module_gap=10.0))
    p.on_settings_save(dict(module_gap=4.0))
    assert p._settings.values["module_gap"] == 4.0


# -- numbers that are not, at every door they can come in by -------------------------------------------

def test_the_older_api_numbers_refuse_nan_and_infinity(module):
    for bad in (NAN, float("inf"), "nan", "-Infinity"):
        with pytest.raises(ValueError, match="k is .*not a number"):
            module._float(dict(k=bad), "k")
    assert module._float(dict(k="1.5"), "k") == 1.5 and module._float({}, "k", required=False) is None


def _rotary_bridge(module, tmp_path):
    from lhp_pkg import grbl_bridge
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    p._log_line = lambda text: None
    p._grbl = grbl_bridge.Bridge(tp.BridgeSender())
    p._rotary = tp.rotary_result()
    p._settings.values["laser_modules"] = "10W = 5.75, 0, 0"
    p._settings.values["selected_module"] = "10W"
    p._printer.machine.security, p._printer.machine.roll = 0, 1
    return p


def test_rotary_mode_refuses_a_y_origin_that_is_not_a_number(module, tmp_path):
    p = _rotary_bridge(module, tmp_path)
    assert p._api_bridge_mode(dict(mode="rotary", y_origin=30.0))["ok"]
    before = p._grbl.context
    with pytest.raises(ValueError, match="y_origin is .*not a number"):
        p._api_bridge_mode(dict(mode="rotary", y_origin=NAN))
    assert p._grbl.context is before


def test_rotary_translate_refuses_a_y_origin_that_is_not_a_number(module, tmp_path):
    import os
    import shutil
    p = _rotary_bridge(module, tmp_path)
    p._file_manager = tp.FakeFiles(str(tmp_path))
    shutil.copy(os.path.join(os.path.dirname(tp.__file__), "data", "lightburn", "fill.gc"), str(tmp_path / "flask.gc"))
    assert p._api_rotary_translate(dict(path="flask.gc", y_origin=30.0))["output"]
    p._file_manager.added.clear()
    with pytest.raises(ValueError, match="y_origin is .*not a number"):
        p._api_rotary_translate(dict(path="flask.gc", y_origin=NAN))
    assert not p._file_manager.added


def test_the_rotary_template_refuses_a_y_origin_that_is_not_a_number(module, tmp_path):
    p = _rotary_bridge(module, tmp_path)
    assert p._api_rotary_template(dict(y_origin=30.0))["content"]
    with pytest.raises(ValueError, match="y_origin is .*not a number"):
        p._api_rotary_template(dict(y_origin=NAN))


def test_the_purifier_test_refuses_seconds_that_are_not_a_number(module, tmp_path):
    p, sent = tp._air_plugin(module, tmp_path)
    with pytest.raises(ValueError, match="seconds is .*not a number"):
        p._api_purifier_test(dict(seconds=NAN))
    assert sent == []


def _moved(p):
    """A dot plugin whose head moves are recorded instead of made."""
    went = []
    p._dot_read = lambda config, ctx, model, dm, target, z, h: went.append((target, z)) or dict(
        h=0.0, dot_b=[target[0], target[1]], px=[600.0, 641.0], head=[target[0] + 40, target[1], z])
    return went


@pytest.mark.parametrize("ask,key", [
    (dict(x=NAN, y=40.0), "x"), (dict(x=210.0, y=NAN), "y"),
    (dict(x=210.0, y=40.0, z=NAN), "z")])
def test_a_red_dot_reading_refuses_numbers_that_are_not(module, tmp_path, ask, key):
    p = tc._dot_map_plugin(module, tmp_path)
    went = _moved(p)
    with pytest.raises(ValueError, match="%s is .*not a number" % key):
        p._api_dot_measure(ask)
    assert went == []


@pytest.mark.parametrize("change,key", [
    (dict(x0=NAN), "x0"), (dict(y1=NAN), "y1"),
    (dict(step=NAN), "step"),
    (dict(z=NAN), "z")])
def test_a_red_dot_map_refuses_numbers_that_are_not(module, tmp_path, change, key):
    p = tc._dot_map_plugin(module, tmp_path)
    went = _moved(p)
    with pytest.raises(ValueError, match="%s is .*not a number" % key):
        p._api_dot_map(dict(dict(x0=60, y0=80, x1=260, y1=240, step=40), **change))
    assert went == []


@pytest.mark.parametrize("change,key", [
    (dict(x=NAN), "x"), (dict(y=NAN), "y"),
    (dict(z=[NAN, 120.0, 140.0, 160.0, 180.0]), "z")])
def test_a_red_dot_calibration_refuses_numbers_that_are_not(module, tmp_path, change, key):
    p = tc._dot_map_plugin(module, tmp_path)
    went = _moved(p)
    with pytest.raises(ValueError, match="%s is .*not a number" % key):
        p._api_dot_calibrate(dict(dict(x=100.0, y=115.0, clear=True), **change))
    assert went == []


def test_the_red_dot_across_the_crest_refuses_a_y_that_is_not_a_number(module, tmp_path):
    p = tc._dot_map_plugin(module, tmp_path)
    p._rotary = dict(complete=True, axis=dict(y0=122.5, x0=167.7, z0=102.4, dx_dy=0.0, dz_dy=0.0),
                     summary=dict(diameter=78.28, body_from_y=26.25, body_to_y=236.25), params=dict(diameter=78.28),
                     runout=[])
    p._b_frame = dict(shift=0.0)
    p._closeup_setup = lambda need_model=True, own_lock=False, allow_rotary=False: (
        dict(flat_bed_z=13.6, headcam_url="http://screen"), object(),
        dict(o=(4.0, -2.5), limits=((0, 0), (330, 350)), current=(200.0, 100.0, 290.0),
             rotary=allow_rotary, module=dict(dx=2.0, dy=-2.5, focus_offset=8.6)))
    sent = []

    class Bridge(object):
        def run(self, lines, timeout):
            sent.extend(lines)
            return ["X:200.00 Y:100.00 Z:290.00 B:0.00 Count X:1 Y:1 Z:1"]
    p._bridge = Bridge()
    went = _moved(p)
    with pytest.raises(ValueError, match="y is .*not a number"):
        p._api_dot_rotary_check(dict(across=[-12, 0, 12], y=NAN))
    assert went == [] and not any(l.startswith("G0") for l in sent)


def test_the_bed_camera_cross_search_refuses_a_width_that_is_not_a_number(module, tmp_path):
    import test_bedcam_plugin as tbc
    p, rig, screen, cam = tbc.usb_ready(module, tmp_path)
    rig.machine.sent.clear()
    with pytest.raises(ValueError, match="search_mm is .*not a number"):
        p._api_bedcam_calibrate(dict(crosses=True, search_mm=NAN))
    assert tbc.moves(rig) == [] and cam.grabs == []


def test_a_calibration_mark_refuses_a_pixel_that_is_not_a_number(module, tmp_path):
    import os
    import numpy as np
    from lhp_pkg import cvio
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    marks = os.path.join(module.CLOSEUP_DIR, "calib", "1", "marks.json")
    p._save_json(marks, [dict(photo=1, head=[100.0, 100.0, 100.0], px=[320.0, 240.0], auto=True)])
    with open(p._calib_path("1", "001.jpg"), "wb") as handle:
        handle.write(cvio.encode(np.full((480, 640, 3), 255, np.uint8)))
    p._read_candidate = lambda: tc.cm.CameraModel(f=812.3, cx=505.86, cy=640.0, e=3.52, t=(-59.34, 0.0))
    with pytest.raises(ValueError, match="u is .*not a number"):
        p._api_closeup_calib_mark(dict(session="1", photo=1, u=NAN, v=240.0))
    assert p._read_json(marks)[0]["auto"] is True        # the mark was not touched


# -- small ones ----------------------------------------------------------------------------------------

def test_a_pause_with_no_mode_picked_sends_the_printer_nothing():
    clock, sender, bridge, session, written = tb.rig()   # no context: OctoPrint may be printing
    bridge.hold()
    bridge.resume()
    assert sender.lines == [] and sender.urgent_lines == []


def test_the_settings_page_limits_the_module_gap_to_the_bare_hood():
    import os
    import re
    page = os.path.join(os.path.dirname(gb.__file__), "templates", "laserheightprobe_settings.jinja2")
    with open(page) as handle:
        field = re.search(r"<input[^>]*plugins\.laserheightprobe\.module_gap[^>]*>", handle.read()).group(0)
    assert 'max="10"' in field and 'min="0"' in field


def test_only_a_connections_first_line_is_watched_and_not_for_ever():
    clock, ctx, sender, bridge, session = tb.flat_rig()
    session.receive(b"G90\n")
    assert session.first is None                         # the first line is over: nothing more is kept
    clock, ctx, sender, bridge, session = tb.flat_rig()
    session.receive(b"G" * (session.MAX_LINE + 44))      # a first "line" with no end: no GRBL sender
    assert session.refused


def test_a_stop_while_a_line_waits_for_room_leaves_no_alarm():
    clock, ctx, sender, bridge, session = tb.flat_rig()

    def stopped(line, still_current=lambda: True):
        bridge.reset()                                   # LightBurn's Stop got there first
        raise gb.Reset()
    bridge.gcode = stopped
    with pytest.raises(gb.Reset):
        session.handle("G1 X60 S200 F1200")
    assert bridge.state() == "Idle" and bridge.error is None and sender.urgent_lines == ["M410"]


def test_a_broken_line_with_no_mode_picked_stops_nothing():
    clock, ctx, sender, bridge, session = tb.flat_rig()
    bridge.set_context(None)
    sender.lines[:], sender.urgent_lines[:] = [], []
    assert session.handle("\x00too long") == "error:14"
    assert bridge.state() == "Idle" and sender.lines == [] and sender.urgent_lines == []


def test_turning_the_bridge_off_clears_an_alarm(module, tmp_path):
    p = tp._armed_flat(module, tmp_path)
    p._grbl.fault("a fault")
    p._api_bridge_mode(dict(mode="off"))
    assert p._grbl.state() == "Idle"
    p._grbl.error = "left over with no mode"
    p._api_bridge_mode(dict(mode="off"))
    assert p._grbl.state() == "Idle"


def test_a_disconnect_with_no_mode_picked_leaves_the_printer_alone():
    clock, ctx, sender, bridge, session = tb.flat_rig()
    bridge.set_context(None)
    sender.lines[:], sender.urgent_lines[:] = [], []
    bridge.disconnect()
    session.receive(b"\x18")
    assert sender.lines == [] and sender.urgent_lines == []


def test_the_link_guards_stop_does_not_wait_for_a_printer_that_is_silent(module, tmp_path):
    import threading
    p = tp._armed_flat(module, tmp_path)
    gate = threading.Event()
    p._grbl.sender.position = lambda: gate.wait(10) and None
    stopper = threading.Thread(target=p._link_stop, daemon=True)
    stopper.start()
    stopper.join(2)
    stuck = stopper.is_alive()
    gate.set()
    assert not stuck and p._grbl.state() == "Alarm"


def test_a_stream_that_starts_during_the_door_question_refuses_the_arm(module, tmp_path):
    import time
    p = tp._armed_flat(module, tmp_path)
    p._grbl.context.laser_until = None
    p._door_check = lambda: setattr(p._grbl, "busy_until", time.monotonic() + 60)
    with pytest.raises(ValueError, match="started sending"):
        p._api_bridge_laser(dict(laser=True))
    assert p._grbl.context.laser_until is None


def test_an_idle_disarm_ends_the_jobs_arm_and_frees_both_pointers(module, tmp_path):
    p = tp._armed_flat(module, tmp_path)
    p._api_bridge_laser(dict(laser=True))
    p._grbl.job_armed = True                             # a job that ended with no M2
    with pytest.raises(ValueError, match="armed"):
        p._api_pointer(dict(on=True))
    p._api_bridge_laser(dict(laser=False))
    assert not p._grbl.job_armed
    assert p._api_bridge_pointer(dict(on=True))["ok"]


def test_picking_an_armed_mode_waits_for_a_stream_that_started_unarmed(module, tmp_path):
    import time
    p = tp._armed_flat(module, tmp_path)
    p._door_check = lambda: None
    before = p._grbl.context
    p._grbl.context.laser_until = None
    p._grbl.busy_until = time.monotonic() + 60
    with pytest.raises(ValueError, match="still running"):
        p._api_bridge_mode(dict(mode="flat", focus_z=30.0, laser=True))
    assert p._grbl.context is before


# -- the queue's arm, and the guard's settings ------------------------------------------------

def test_arming_with_the_mode_switches_the_hand_pointer_off(module, tmp_path):
    p = tp._armed_flat(module, tmp_path)
    p._grbl.set_context(None)
    lit = []
    p._pointer_kind = "spot"
    p._pointer_light = lambda on, config=None: lit.append(on)
    p._grbl.set_pointer(5.0)
    p._api_bridge_mode(dict(mode="flat", focus_z=30.0, laser=True, arm_minutes=9))      # as the job queue arms
    assert lit == [False] and p._grbl.pointer is None
    lit[:] = []
    p._grbl.set_context(None)
    p._api_bridge_mode(dict(mode="flat", focus_z=30.0))
    assert lit == []                                                     # unarmed: the pointer is the user's


def test_a_hang_time_the_guard_would_refuse_cannot_be_saved(module, tmp_path):
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    with pytest.raises(ValueError, match="link_hang_s"):
        p.on_settings_save(dict(link_hang_s=3))
    p.on_settings_save(dict(link_hang_s=0))
    p.on_settings_save(dict(link_hang_s=6))


def test_a_saved_power_switch_works_at_once_not_after_a_restart(module, tmp_path):
    """Found on the real printer, 2026-12-23: the switch and its Home Assistant address were saved, and the
    guard went on without a power cut until OctoPrint was restarted."""
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    p._settings.values.update(purifier_ha_token="t", purifier_ha_url="", emergency_power_switch="")
    p._link_start()
    try:
        assert not p._link_cfg["switch"]
        p.on_settings_save(dict(emergency_power_switch="switch.printer", purifier_ha_url="http://ha.test", link_hang_s=9))
        assert (p._link_cfg["switch"], p._link_cfg["ha_url"]) == ("switch.printer", "http://ha.test")
        assert p._link.hang_s == 9.0
        p.on_settings_save(dict(emergency_power_switch=""))
        assert not p._link_cfg["switch"]
    finally:
        p._link_running = False


def test_a_bad_time_in_the_settings_does_not_lose_the_power_switch(module, tmp_path):
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    p._settings.values.update(link_hang_s=3, emergency_power_switch="switch.printer", purifier_ha_url="http://ha.test",
                              purifier_ha_token="t")
    p._link_start()
    p._link_running = False
    assert p._link_cfg["switch"] == "switch.printer" and p._link_cfg["hang_s"] == 8.0


def test_a_module_gap_stored_as_text_is_brought_back_too(module, tmp_path):
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    p._settings.global_get = lambda path, **kw: dict(module_gap="12", bridge_backlash_x=0.1)
    p.on_settings_migrate(2, 1)
    assert p._settings.get(["module_gap"]) == 10.0
