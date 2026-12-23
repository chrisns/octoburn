"""The GRBL face for LightBurn: protocol, queue, safety, against the recorded LightBurn traffic."""
import ast
import math
import os
import re

import pytest

from lhp_pkg import grbl_bridge as gb
from lhp_pkg import rotary_gcode as rg

DATA = os.path.join(os.path.dirname(__file__), "data", "lightburn")


def result(e=0.0):
    return dict(
        params=dict(diameter=78.0),
        axis=dict(y0=130.0, x0=164.4, z0=103.0, dx_dy=0.01, dz_dy=-0.005),
        summary=dict(body_from_y=25.0, body_to_y=216.0),
        runout=[dict(y=60.0, e=e, phase_deg=0.0), dict(y=200.0, e=e, phase_deg=0.0)],
    )


class Clock(object):
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Sender(object):
    """Hands lines to a pretend printer that writes each at once (calls on_sent)."""

    def __init__(self):
        self.lines = []           # (line, counted)
        self.urgent_lines = []
        self.where = None
        self.bridge = None
        self.instant = True
        self.gens = []

    def send(self, lines, counted, gen=None):
        for l in lines:
            self.lines.append((l, counted))
            self.gens.append(gen)
            if counted and self.instant and self.bridge is not None:
                self.bridge.on_sent(l, gen)

    def urgent(self, lines):
        self.urgent_lines += lines

    def position(self):
        return self.where


def capture(after=None, until=None):
    """The RX lines LightBurn sent, between two markers of the recording."""
    out, on = [], after is None
    with open(os.path.join(DATA, "stream_capture_2_1_04.log")) as f:
        for row in f:
            if "MARK" in row:
                if after and after in row:
                    on = True
                elif until and until in row and on:
                    break
                continue
            if on and " RX " in row:
                out.append(ast.literal_eval(row.split(" RX ", 1)[1].strip()))
    return out


def rig(context=None, **kw):
    clock, sender = Clock(), Sender()
    bridge = gb.Bridge(sender, clock=clock, **kw)
    sender.bridge = bridge
    if context is not None:
        bridge.set_context(context)
    written = []
    session = gb.GrblSession(bridge, written.append)
    return clock, sender, bridge, session, written


def feed(session, bridge, clock, chunks):
    """Replay LightBurn bytes line by line (as the worker would), pumping as it goes, and let the
    printer 'send' each line at once."""
    replies = []
    for chunk in chunks:
        for raw in chunk.split(b"\n"):
            text = raw.decode()
            if text in ("?", ""):
                continue
            if text.startswith("\x18"):
                bridge.reset()
                text = text[1:]
                if not text:
                    continue
            replies.append((text, session.handle(text)))
            while bridge.pump():
                pass
    return replies


def rotary(armed=True, clock=None, **kw):
    s = rg.Surface(result(), focus_offset=5.75)
    clock = clock or Clock()
    return gb.RotaryContext(s, y_origin=25.0, laser_until=(clock.t + 900) if armed else None,
                            clock=clock, **kw), clock


# -- protocol ---------------------------------------------------------------------------------

def test_a_blank_line_gets_ok_and_status_has_four_axes():
    clock, sender, bridge, session, written = rig()
    assert session.handle("") == "ok"            # LightBurn's "?\n": the "\n" needs an ok
    assert re.match(r"<Idle\|MPos:-?\d+\.\d{3},-?\d+\.\d{3},-?\d+\.\d{3},-?\d+\.\d{3}\|FS:0,0>",
                    bridge.status_report())
    assert session.handle("$I").endswith("ok") and "[OPT:VZ,15,128]" in session.handle("$I")
    assert "$30=255" in session.handle("$$") and "$32=1" in session.handle("$$")
    assert session.handle("$Q") == "error:3"


def test_nothing_moves_until_octoprint_picks_a_mode():
    clock, sender, bridge, session, written = rig()
    reply = session.handle("G0 X10 Y10")
    assert reply.endswith("error:9") and "OctoPrint" in reply
    assert session.handle("$J=G91G21  X10 Y0 F800").endswith("error:9")
    assert sender.lines == []


def test_receive_answers_status_at_once_and_queues_lines():
    clock, sender, bridge, session, written = rig()
    session.receive(b"?\n$I\n")
    assert written[0].startswith("<Idle|")
    assert [l for g, l in session.lines] == ["", "$I"]


def test_a_soft_reset_drops_queued_lines_without_replies():
    ctx, clock = rotary()
    clock2, sender, bridge, session, written = rig(ctx)
    session.receive(b"G0 X10 A0\nG1 X20 S0 F800\n")
    session.receive(b"\x18")
    assert not session.lines                      # dropped: no "ok" for them
    assert written[-1].strip() == gb.BANNER
    assert sender.urgent_lines == ["M410"] and ("M5", False) in sender.lines


# -- rotary -----------------------------------------------------------------------------------

def test_rotary_frame_runs_unarmed_but_a_burn_needs_the_laser_armed():
    ctx, clock = rotary(armed=False)
    clock, sender, bridge, session, written = rig(ctx)
    frame = feed(session, bridge, clock, capture("rotary-frame", "rotary-start"))
    assert all(r == "ok" for t, r in frame), frame
    assert all(" S0 " in l or l.startswith(("G0", "M5", "G1 S0")) for l, c in sender.lines
               if l.startswith("G1"))
    start = feed(session, bridge, clock, capture("rotary-start", "rotary-stop"))
    refused = [r for t, r in start if r != "ok"]
    assert refused and "not armed" in refused[0] and refused[0].endswith("error:9")
    assert not any(re.search(r" S[1-9]", l) for l, c in sender.lines if l.startswith("G1"))


def burns(lines):
    """(surface mm, minutes) of each burning G1, from consecutive Snapmaker positions."""
    pos, out = None, []
    for l in lines:
        w = dict((k, float(v)) for k, v in re.findall(r"([XYZBSF])(-?[\d.]+)", l))
        if not l.startswith(("G0", "G1")) or not all(k in w for k in "XYZB"):
            continue
        if pos and l.startswith("G1") and w["S"] > 0:
            d = [w[k] - pos[k] for k in "XYZB"]
            fw = math.sqrt(sum(v * v for v in d))
            surf = math.hypot(math.hypot(d[0], d[1]), d[3] * math.pi * 78 / 360)
            out.append((surf, fw / w["F"], w["S"]))
        pos = w
    return out


def test_armed_rotary_start_streams_b_axis_lines_at_the_layer_speed():
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, capture("rotary-start", "rotary-stop"))
    assert all(r == "ok" for t, r in replies), [r for t, r in replies if r != "ok"][:3]
    out = [l for l, c in sender.lines]
    assert not any(l.startswith("G91") for l in out)
    assert out.index(next(l for l in out if l.startswith("M3 S0"))) < \
        out.index(next(l for l in out if re.search(r" S51 ", l)))
    b = [float(m) for m in re.findall(r" B(-?[\d.]+)", " ".join(out))]
    assert max(b) <= -152.0                       # LightBurn A 152.8.. -> B = -A
    bs = burns(out)
    assert bs and all(s <= 5.0 + 1e-6 for s, m, p in bs)          # split for a quick stop
    for surf, minutes, p in bs:
        if surf > 0.2:
            assert surf / minutes == pytest.approx(1200, rel=0.03)


def test_starvation_after_a_burn_sends_m5_and_rearms_before_the_next():
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx)
    feed(session, bridge, clock, [b"G00 G17 G40 G21 G54\nG90\nM4\nG0 X50A10\nG1 X60S100F1200\n"])
    assert bridge.emitter.armed
    clock.t += 30                                  # LightBurn silent, motion done
    bridge.pump()
    assert sender.lines[-1] == ("M5", False) and not bridge.emitter.armed
    feed(session, bridge, clock, [b"G1 X70S100F1200\n"])
    tail = [l for l, c in sender.lines[-4:]]
    assert any(l.startswith("M3 S0") for l in tail)


def test_hold_turns_the_beam_off_and_stops_sending_until_resume():
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx, window=1)
    sender.instant = False
    session.handle("G90")
    session.handle("M4")
    session.handle("G0 X50A10")
    session.handle("G1 X60S100F1200")
    bridge.hold()
    assert ("M5", False) in sender.lines and bridge.state() == "Hold:0"
    before = len(sender.lines)
    bridge.pump()
    assert len(sender.lines) == before
    bridge.resume()
    assert bridge.pump() >= 1


def test_stop_drops_the_queue_then_quickstops_and_turns_off():
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx, window=1, depth=200)
    sender.instant = False
    for l in ("G90", "M4", "G0 X50A10", "G1 X150S100F1200"):
        session.handle(l)
    assert bridge.queue
    bridge.reset()
    assert not bridge.queue and sender.urgent_lines == ["M410"] and ("M5", False) in sender.lines
    assert bridge.emitter.prev is None             # next motion starts with travel Z


def test_rotary_jogs_follow_the_surface_and_stay_on_the_body():
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx)
    feed(session, bridge, clock, [b"$J=G90G21  X50 Y0 F800\n", b"$J=G91G21  Z0 A10 F800\n"])
    out = [l for l, c in sender.lines if l.startswith(("G0", "G1"))]
    last = dict((k, float(v)) for k, v in re.findall(r"([XYZB])(-?[\d.]+)", out[-1]))
    assert last["Y"] == pytest.approx(75.0) and last["B"] == pytest.approx(-10.0)
    s = ctx.surface
    assert last["Z"] == pytest.approx(s.focus(75.0, -10.0), abs=1e-3)
    assert session.handle("$J=G91G21  Z10 F250").endswith("error:20")
    assert session.handle("$J=G90G21  X500 Y0 F800").endswith("error:15")
    feed(session, bridge, clock, [b"$J=G91G21  X0 Y10 F800\n"])        # Y jog = mm round
    last = dict((k, float(v)) for k, v in re.findall(r"([XYZB])(-?[\d.]+)",
                [l for l, c in sender.lines if l.startswith("G1")][-1]))
    assert last["B"] == pytest.approx(-10.0 - 10 * 360 / (math.pi * 78), abs=1e-3)


def test_the_laser_arm_expires():
    ctx, clock = rotary()
    clock2, sender, bridge, session, written = rig(ctx)
    clock.t += 901
    for l in ("G90", "M4", "G0 X50A10"):
        session.handle(l)
    assert "expired" in session.handle("G1 X60S100F1200")


# -- flat ---------------------------------------------------------------------------------------

def test_flat_start_runs_at_the_focus_z_with_the_beam_offset():
    clock = Clock()
    ctx = gb.FlatContext(20.5, offset_x=2.0, laser_until=clock.t + 900, clock=clock)
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, capture("start-3", "pause-3"))
    assert all(r == "ok" for t, r in replies), [r for t, r in replies if r != "ok"][:3]
    out = [l for l, c in sender.lines if l.startswith("G1") and " S51 " in l]
    assert out and all(" Z20.500 " in l for l in out)
    first_g0 = next(l for l, c in sender.lines if l.startswith("G0 X"))
    assert first_g0.startswith("G0 X94.638 Y104.050")              # LightBurn X92.638 + 2


def test_flat_moves_off_the_bed_are_refused():
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=clock.t + 900, clock=clock)
    clock, sender, bridge, session, written = rig(ctx)
    session.handle("G90")
    assert session.handle("G0 X400 Y10").endswith("error:20")
    assert bridge.state() == "Alarm"                    # a refused stream line latches
    assert "alarm" in session.handle("G0 X10 Y10")
    bridge.reset()                                      # LightBurn's Stop clears it
    assert session.handle("$J=G91G21  X-50 Y0 F800").endswith("error:15")
    assert bridge.state() != "Alarm"                    # a refused jog does not latch


def test_the_whole_recording_replays_without_surprises():
    """Every byte LightBurn sent in the recording, through the protocol, armed rotary for the
    rotary part and flat for the rest: only refusals for things the bridge must refuse."""
    clock = Clock()
    flat = gb.FlatContext(20.5, offset_x=2.0, laser_until=clock.t + 900, clock=clock)
    c, sender, bridge, session, written = rig(flat)
    replies = feed(session, bridge, c, capture(None, "rotary-jog"))
    bad = [(t, r) for t, r in replies if r != "ok" and not t.startswith("$")]
    # The flat part's only refusal is the stray rotate jog (A in flat mode) and Z jogs.
    assert all("error:20" in r for t, r in bad), bad



def test_the_first_motion_sends_the_preamble_and_goes_up_before_across():
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx)
    bridge.machine_z = 300.0                            # head parked high (home is Z313)
    feed(session, bridge, clock, [b"G90\nG0 X50A10\n"])
    out = [l for l, c in sender.lines]
    assert out[:5] == ["M5", "G53 ; machine coordinates: no G92 offset can move this job", "G90",
                       "G21", "M211 S1"]
    zs = [float(m) for m in re.findall(r"^G0 Z(-?[\d.]+)", "\n".join(out), re.M)]
    assert zs[0] == pytest.approx(300.0)                # first Z: stays up while it crosses
    assert out.index(next(l for l in out if l.startswith("G0 X"))) < \
        out.index(next(l for l in out if l.startswith("G0 Z") and float(l.split("Z")[1].split()[0]) < 299))
    bridge.reset()
    sender.lines[:] = []
    feed(session, bridge, clock, [b"G90\nG0 X60A10\n"])
    assert sender.lines[0][0] == "M5" and sender.lines[1][0].startswith("G53")


def test_lines_without_motion_are_fine_before_a_mode_is_picked():
    clock, sender, bridge, session, written = rig()
    assert session.handle("G0") == "ok"                 # LightBurn's connect-time bare G0
    assert session.handle("M5") == "ok"                 # and its after-stop M5
    assert session.handle("G0 X1 Y1").endswith("error:9")


def test_stop_makes_queued_lines_stale_and_mode_changes_stop_too():
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx, window=2, depth=500)
    sender.instant = False
    for l in ("G90", "M4", "G0 X50A10", "G1 X150S100F1200"):
        session.handle(l)
    bridge.pump()
    old = [g for g in sender.gens if g is not None]
    assert old and not bridge.stale(old[-1])
    bridge.reset()
    assert bridge.stale(old[-1])                        # the glue drops these unsent
    assert not bridge.inflight
    for l in ("G90", "M4", "G0 X50A10", "G1 X150S100F1200"):
        session.handle(l)
    sender.urgent_lines[:] = []
    bridge.set_context(rotary()[0])                     # picking a mode mid-job stops it
    assert sender.urgent_lines == ["M410"] and not bridge.queue


def test_the_arm_is_checked_at_a_jobs_first_burn_and_held_through_it():
    ctx, clock = rotary()
    c, sender, bridge, session, written = rig(ctx, window=1, depth=500)
    sender.instant = False
    for l in ("G90", "M4", "G0 X50A10", "G1 X60S100F1200"):
        assert session.handle(l) == "ok"
    clock.t += 901                                     # the arm expires mid-job
    assert session.handle("G1 X70S100F1200") == "ok"    # the job carries on
    bridge.reset()
    for l in ("G90", "M4", "G0 X50A10"):
        session.handle(l)
    assert "expired" in session.handle("G1 X60S100F1200")   # a new job checks again


def test_relative_jogs_after_a_frame_keep_adding_up():
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx)
    feed(session, bridge, clock, capture("rotary-frame", "rotary-start"))
    feed(session, bridge, clock, [b"$J=G91G21  X10 Y0 F800\n", b"$J=G91G21  X10 Y0 F800\n"])
    ys = [float(m) for m in re.findall(r" Y(-?[\d.]+)", " ".join(l for l, c in sender.lines))]
    assert ys[-1] == pytest.approx(25.0 + 74.0 + 20.0)  # frame ends at LightBurn X74; +10 twice


def test_dry_run_sends_every_burn_at_s0_with_no_arm():
    ctx, clock = rotary(armed=False, dry_run=True)
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, capture("rotary-start", "rotary-stop"))
    assert all(r == "ok" for t, r in replies)
    out = [l for l, c in sender.lines]
    assert not any(re.search(r" S[1-9]", l) for l in out if l.startswith("G1"))
    assert any(l.startswith("G1 ") for l in out)


def strip_comments(lines):
    return [l.split(";", 1)[0] for l in lines]


@pytest.mark.parametrize("name", ["rect1.gc", "rect30.gc", "circle.gc", "fill.gc"])
def test_the_stream_matches_the_file_translator_move_for_move(name):
    """The four real exports, with comments stripped (as LightBurn streams them), through the
    bridge, against translate() on the same file: same burn endpoints, power and speed."""
    with open(os.path.join(DATA, name)) as f:
        lines = f.read().splitlines()
    s = rg.Surface(result(), focus_offset=5.75)
    batch, rep = rg.translate(lines, s, y_origin=25.0)
    ctx = gb.RotaryContext(s, y_origin=25.0, laser_until=2e9, clock=lambda: 0.0, seg_max=None)
    clock, sender, bridge, session, written = rig(ctx)
    for l in strip_comments(lines):
        if l.strip() and not l.upper().startswith("M112"):
            assert session.handle(l) in ("ok",), l
        while bridge.pump():
            pass
    stream = [l for l, c in sender.lines]
    pick = lambda ls: [re.sub(r" F\d+", "", l) for l in ls if l.startswith("G1 ") and " S0 " not in l]
    assert pick(stream) == pick(batch)
    fb, fs = burns(batch), burns(stream)
    assert len(fb) == len(fs)
    for (sb, mb, pb), (ss, ms, ps) in zip(fb, fs):
        if sb > 0.2:
            assert ss / ms == pytest.approx(sb / mb, rel=0.03)



def test_lightburns_return_to_finish_position_in_rotary_is_not_an_alarm():
    """End of the real dry run (2026-11-17): LightBurn sent "G0 X0Y0" then "M2" after the job.
    In rotary mode Y is mm round the surface (Y0 = A0), so it is a travel move, not a refusal."""
    ctx, clock = rotary()
    clock, sender, bridge, session, written = rig(ctx)
    feed(session, bridge, clock, [b"G90\nM4\nG0 X50A10\nG1 X60S100F1200\nM5\nG0 X0Y0\nM2\n"])
    assert bridge.state() != "Alarm"
    last = [l for l, c in sender.lines if l.startswith("G0 X")][-1]
    assert " B0.000 " in last or " B-0.000 " in last


# -- the head marker (each LightBurn device's Start GCode) -----------------------------------

# What LightBurn 2.1.04 sent on Start from a device whose Start GCode was the marker: the
# marker first, as its own line, then LightBurn's own preamble (captured on the Mac).
JOB = b"G00 G17 G40 G21 G54\nG90\nM4\nM8\nG0 X60A10\nG1 X70S51F1200\nM9\nG1 S0\nM5\nG90\nM2\n"


def test_a_burn_needs_the_job_to_name_the_selected_laser():
    ctx, clock = rotary(module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, [JOB])
    refused = [r for t, r in replies if r != "ok"]
    assert refused and "does not say which laser and mode" in refused[0] and refused[0].endswith("error:9")
    assert "Snapmaker 10W rotary via OctoPrint" in refused[0]
    assert not any(re.search(r" S[1-9]", l) for l, c in sender.lines if l.startswith("G1"))
    bridge.reset()
    sender.lines[:] = []
    replies = feed(session, bridge, clock, [b"(lhp head=10W mode=rotary dia=78)\n" + JOB])
    assert all(r == "ok" for t, r in replies), replies
    assert any(re.search(r" S51 ", l) for l, c in sender.lines)
    assert bridge.job is None                         # M2 ends the job: the next must say again


def test_a_job_for_the_other_laser_alarms_before_anything_moves():
    ctx, clock = rotary(module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, [b"(lhp head=2W IR mode=rotary)\n" + JOB])
    assert "for the 2W IR but OctoPrint has the 10W" in replies[0][1]
    assert bridge.state() == "Alarm"
    assert not any(l.startswith(("G0", "G1")) for l, c in sender.lines)
    assert all(r != "ok" for t, r in replies[1:] if t.startswith(("G0", "G1")))


def test_the_marker_matches_names_loosely_and_a_dry_run_needs_none():
    assert gb.job_marker("(LHP head = 2W IR mode=Rotary)") == dict(head="2W IR", mode="rotary", dia=None)
    assert gb.job_marker("(lhp mode=flat head=10W)") == dict(head="10W", mode="flat", dia=None)
    assert gb.job_marker("(lhp head=10W)") == dict(head="10W", mode=None, dia=None)
    assert gb.job_marker("(lhp head=10W mode=rotary dia=73.6)")["dia"] == 73.6
    assert gb.job_marker("(lhp head=10W dia=big)")["dia"] is None
    assert gb.job_marker("(something else)") is None and gb.job_marker("G0 X1") is None
    assert gb.same_head("2WIR", "2W IR") and not gb.same_head("10W", "2W IR")
    ctx, clock = rotary(module="10W", dry_run=True)
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, [JOB])
    assert all(r == "ok" for t, r in replies), replies


def test_the_beam_offset_moves_the_head_but_not_the_lightburn_position():
    plain, clock = rotary()
    shifted, _ = rotary(beam_dx=1.5, beam_dy=-2.0)
    lines = {}
    for name, ctx in (("plain", plain), ("shifted", shifted)):
        clock, sender, bridge, session, written = rig(ctx)
        feed(session, bridge, clock, [b"G00 G17 G40 G21 G54\nG90\nM4\nG0 X60A10\nG1 X70S51F1200\n"])
        lines[name] = [dict((k, float(v)) for k, v in re.findall(r"([XYZB])(-?[\d.]+)", l))
                       for l, c in sender.lines if l.startswith("G1 X")]
    for a, b in zip(lines["plain"], lines["shifted"]):
        assert b["X"] == pytest.approx(a["X"] + 1.5) and b["Y"] == pytest.approx(a["Y"] - 2.0)
        assert b["Z"] == pytest.approx(a["Z"]) and b["B"] == pytest.approx(a["B"])
    y = 25.0 + 30.0 - 2.0
    assert shifted.to_lightburn(0.0, y, 0.0, -20.0)[0] == pytest.approx(30.0)


def test_a_flat_job_on_the_rotary_alarms_and_a_marker_without_mode_cannot_burn():
    ctx, clock = rotary(module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, [b"(lhp head=10W mode=flat)\n" + JOB])
    assert "for flat but OctoPrint has rotary picked" in replies[0][1]
    assert "Snapmaker 10W rotary via OctoPrint" in replies[0][1]
    assert bridge.state() == "Alarm"
    bridge.reset()
    replies = feed(session, bridge, clock, [b"(lhp head=10W)\n" + JOB])
    refused = [r for t, r in replies if r != "ok"]
    assert refused and "does not say which laser and mode" in refused[0]


def test_a_rotary_burn_needs_lightburns_diameter_to_match_the_measured_one():
    ctx, clock = rotary(module="10W")                 # the stored measurement says 78 mm
    assert ctx.diameter == pytest.approx(78.0)
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, [b"(lhp head=10W mode=rotary dia=70)\n" + JOB])
    assert "rotary diameter is 70 but the object measures 78.0 mm" in replies[0][1]
    assert bridge.state() == "Alarm"
    assert not any(l.startswith(("G0", "G1")) for l, c in sender.lines)
    bridge.reset()
    replies = feed(session, bridge, clock, [b"(lhp head=10W mode=rotary)\n" + JOB])
    refused = [r for t, r in replies if r != "ok"]
    assert refused and "add dia=78.0 to the Start GCode" in refused[0]
    assert not any(re.search(r" S[1-9]", l) for l, c in sender.lines if l.startswith("G1"))
    bridge.reset()
    sender.lines[:] = []
    replies = feed(session, bridge, clock, [b"(lhp head=10W mode=rotary dia=78.4)\n" + JOB])
    assert all(r == "ok" for t, r in replies), replies     # within 0.5 mm


FRAME = b"G00 G17 G40 G21 G54\nG90\nM4\nG0 X10Y10\nG1 Y20S10F3000\nG1 X20S200\nG1 Y10\nG1 X10\n"


def test_the_spot_pointer_frames_and_fires_capped_without_an_arm():
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=None, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, [FRAME])
    assert any(r != "ok" for t, r in replies) and "not armed" in " ".join(r for t, r in replies)
    bridge.reset()
    sender.lines[:] = []
    bridge.set_pointer(dict(kind="spot", s_max=10, until=clock.t + 300))
    replies = feed(session, bridge, clock, [FRAME])
    assert all(r == "ok" for t, r in replies), replies
    powers = [int(m) for l, c in sender.lines for m in re.findall(r" S(\d+)", l) if l.startswith("G1")]
    assert powers and max(powers) == 10                       # S200 asked, S10 sent
    sender.lines[:] = []
    feed(session, bridge, clock, [b"M3 S40\nG1 F1000\n"])     # LightBurn's Fire button
    assert ("M3 S10", True) in sender.lines or any(l == "M3 S10" for l, c in sender.lines)
    clock.t += 301                                            # the pointer times out
    sender.lines[:] = []
    replies = feed(session, bridge, clock, [b"G1 X15S10\n"])
    assert replies[-1][1] != "ok"


def test_the_fire_button_works_when_the_power_follows_the_m3():
    """Another LightBurn build sends M3 alone, then the power on a motionless G1 (recorded 2026-11-30)."""
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=None, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    bridge.set_pointer(dict(kind="spot", s_max=10, until=clock.t + 300))
    sender.lines[:] = []
    feed(session, bridge, clock, [b"M3\nG1 F100 S10.2\n"])                 # pressed
    sent = [l for l, c in sender.lines]
    assert "M3 S10" in sent and "M5" not in sent
    sender.lines[:] = []
    feed(session, bridge, clock, [b"S0\nG0\nM5\n"])                       # released
    sent = [l for l, c in sender.lines]
    assert sent and sent[0] == "M5" and not any(l.startswith("M3 S") and l != "M3 S0" for l in sent)
    sender.lines[:] = []
    feed(session, bridge, clock, [b"M3\nG1 F100 S200\n"])                  # more than the cap asked
    assert "M3 S10" in [l for l, c in sender.lines]
    bridge.set_pointer(None)                                               # no pointer: the beam stays off
    sender.lines[:] = []
    feed(session, bridge, clock, [b"M5\nM3\nG1 F100 S10.2\nS0\nG0\nM5\n"])
    assert not any(l.startswith("M3 S") for l, c in sender.lines)


def test_the_crosshair_pointer_holds_the_beam_off_and_shifts_the_head():
    clock = Clock()
    plain = gb.FlatContext(20.5, laser_until=None, clock=clock, module="2W IR")
    clock, sender, bridge, session, written = rig(plain)
    bridge.set_pointer(dict(kind="cross", dx=21.5, dy=-11.0, until=clock.t + 300))
    assert ("M2002 T3 P1", False) in sender.lines
    feed(session, bridge, clock, [FRAME])
    g1 = [dict((k, float(v)) for k, v in re.findall(r"([XYS])(-?[\d.]+)", l)) for l, c in sender.lines
          if l.startswith("G1")]
    assert g1 and all(m.get("S", 0) == 0 for m in g1)          # never fires
    assert any(m.get("X") == pytest.approx(20 - 21.5) for m in g1)
    assert any(m.get("Y") == pytest.approx(20 + 11.0) for m in g1)
    bridge.reset()                                            # Stop: crosshair off, shift gone
    assert ("M2002 T3 P0", False) in sender.lines and bridge.pointer_state() is None
    assert bridge.emitter.ox == pytest.approx(0.0) and bridge.emitter.oy == pytest.approx(0.0)


def test_lightburns_camera_macro_takes_a_head_photo_through_the_plugin():
    # M240 (Marlin's "trigger camera") from a LightBurn macro: the plugin moves the head to the
    # photo spot and asks the touchscreen for the 10W's photo. The head has moved, so the bridge
    # reads where it is again.
    calls = []
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=None, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    def shoot(variant=0):
        calls.append("photo")
        sender.where = (232.0, 178.0, 290.0, 0.0)
    bridge.camera_trigger = shoot
    replies = feed(session, bridge, clock, [b"M240\n"])
    assert [r for t, r in replies] == ["ok"] and calls == ["photo"]
    assert not any("M240" in l for l, c in sender.lines)
    assert bridge.machine_z == 290.0                          # read again after the move
    def refuse(variant=0):
        raise ValueError("the 2W IR has no camera")
    bridge.camera_trigger = refuse
    replies = feed(session, bridge, clock, [b"M240\n"])
    assert "no camera" in replies[0][1] and "error:" in replies[0][1]
    assert bridge.state() != "Alarm"
    bridge.camera_trigger = None
    replies = feed(session, bridge, clock, [b"M240\n"])
    assert "error:" in replies[0][1]


def test_the_camera_macro_waits_for_an_idle_bridge():
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=None, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    calls = []
    bridge.camera_trigger = lambda variant=0: calls.append("photo")
    bridge.busy_until = clock() + 10.0                         # a move still running
    replies = feed(session, bridge, clock, [b"M240\n"])
    assert "error:" in replies[0][1] and "idle" in replies[0][1] and calls == []


def test_a_b_shift_reports_the_object_angle_back_to_lightburn():
    ctx, _ = rotary(b_shift=-68.0)
    # the firmware at B0 is the object at -68: LightBurn A = object / b_sign = 68
    assert ctx.to_lightburn(0.0, 50.0, 0.0, 0.0)[3] == pytest.approx(68.0)
    em = ctx.emitter()
    assert em.b_shift == -68.0


def test_lightburns_crosshair_macro_switches_the_pointer_through_the_plugin():
    # A LightBurn macro sends the Snapmaker crosshair command; the bridge hands it to the plugin
    # (which reads the offset and shifts the head) instead of passing it to the printer.
    calls = []
    def switch(on):
        calls.append(on)
        if on == "boom":
            raise ValueError("never")
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=None, clock=clock, module="2W IR")
    clock, sender, bridge, session, written = rig(ctx)
    bridge.pointer_switch = switch
    replies = feed(session, bridge, clock, [b"M2002 T3 P1\n", b"m2002 t3 p0\n"])
    assert [r for t, r in replies] == ["ok", "ok"] and calls == [True, False]
    assert not any("M2002" in l for l, c in sender.lines)
    def refuse(on):
        raise ValueError("the 10W has no crosshair")
    bridge.pointer_switch = refuse
    replies = feed(session, bridge, clock, [b"M2002 T3 P1\n"])
    assert "the 10W has no crosshair" in replies[0][1] and "error:" in replies[0][1]
    assert bridge.state() != "Alarm"                          # a refused macro is not an alarm
    bridge.pointer_switch = None
    replies = feed(session, bridge, clock, [b"M2002 T3 P1\n"])
    assert "error:" in replies[0][1]


def test_m240_p1_asks_the_plugin_for_the_close_up_again():
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=None, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    calls = []
    bridge.camera_trigger = lambda variant=0: calls.append(variant)
    replies = feed(session, bridge, clock, [b"M240\n", b"M240 P1\n", b"M240 P0 ; overview\n"])
    assert [r for t, r in replies] == ["ok", "ok", "ok"] and calls == [0, 1, 0]
    replies = feed(session, bridge, clock, [b"M240 P7\n"])
    assert "error:" in replies[0][1]                       # not ours: not passed to the printer either
    assert not any("M240" in l for l, c in sender.lines)


def test_lightburn_is_locked_out_while_the_plugin_moves_the_head():
    # A close-up moves the head for a minute or more; a LightBurn jog, home, job or photo macro
    # in that time would fight it. Harmless lines are still accepted.
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=None, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    bridge.camera_trigger = lambda variant=0: None
    bridge.lock_out("taking close-up photos")
    assert bridge.state() == "Run"
    for line in (b"G0 X10 Y10\n", b"M240\n", b"$J=G91 X5 F1000\n", b"$H\n"):
        replies = feed(session, bridge, clock, [line])
        assert "close-up" in replies[0][1] and "error:" in replies[0][1], line
    assert [r for t, r in feed(session, bridge, clock, [b"M5\n"])] == ["ok"]
    assert bridge.state() != "Alarm"
    bridge.lock_release()
    assert bridge.state() == "Idle"
    assert [r for t, r in feed(session, bridge, clock, [b"G0 X10 Y10\n"])] == ["ok"]


def test_the_purifier_meter_reads_what_the_bridge_sends():
    """The air purifier counts laser energy from the lines OctoPrint sends: check it against the
    bridge's own output for a known LightBurn job (100 mm at full power, 1200 mm/min = 5 s)."""
    from lhp_pkg import purifier
    clock = Clock()
    ctx = gb.FlatContext(20.5, offset_x=2.0, laser_until=clock.t + 900, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    job = [b"(lhp head=10W mode=flat)", b"G90", b"M4 S0", b"G0 X10Y10", b"G1 X60S255F1200",
           b"G1 Y60", b"G0 X100Y100S0", b"G1 X102S10", b"M5"]
    replies = feed(session, bridge, clock, job)
    assert all(r == "ok" for t, r in replies), replies
    meter = purifier.BurnMeter(watts=10.0, pointer_s_max=10)
    joules = sum(meter.feed(l) for l, counted in sender.lines)
    assert joules == pytest.approx(50.0, rel=0.02)      # the S10 move is the pointer level: not counted
    assert meter.burn_s == pytest.approx(5.0, rel=0.02)


def test_disarming_after_a_job_does_not_quickstop_the_moves_still_running():
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=clock.t + 900, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    feed(session, bridge, clock, [b"(lhp head=10W mode=flat)", b"G90", b"M4 S0", b"G1 X10Y10S100F1200", b"M5"])
    assert not bridge.queue and not bridge.inflight            # all sent; the printer may still be moving
    bridge.set_context(None)
    assert "M410" not in sender.urgent_lines                   # nothing aborted
    assert sender.lines[-1][0] == "M5"


def test_disarming_mid_job_still_stops_it():
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=clock.t + 900, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    bridge.queue.append(("G1 X5", None, 0.1, "move"))          # something still waiting to go
    bridge.set_context(None)
    assert "M410" in sender.urgent_lines


def test_a_frame_leaves_its_outline_and_a_burning_job_does_not():
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=clock.t + 900, clock=clock, module="10W")
    clock, sender, bridge, session, written = rig(ctx)
    # LightBurn's Frame: a loop of power-0 moves (stream_capture_2_1_04.log)
    feed(session, bridge, clock, [b"G00 G17 G40 G21 G54", b"G90", b"G0 X74Y104", b"G1 Y145S0F800", b"G1 X115",
                                  b"G1 Y104", b"G1 X74", b"G90"])
    assert bridge.frame() is None                                    # still within the stream
    clock.t += 3.0
    f = bridge.frame()
    assert f["bounds"] == [74.0, 104.0, 115.0, 145.0] and f["mode"] == "flat"
    # a burning job after it does not replace the frame
    feed(session, bridge, clock, [b"(lhp head=10W mode=flat)", b"G90", b"M4 S0", b"G0 X80Y110",
                                  b"G1 X90S100F1200", b"G1 Y120", b"G1 X80", b"M5"])
    clock.t += 3.0
    assert bridge.frame()["bounds"] == [74.0, 104.0, 115.0, 145.0]


def test_a_dry_run_counts_as_a_frame():
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=clock.t + 900, clock=clock, module="10W")
    ctx.dry_run = True
    clock, sender, bridge, session, written = rig(ctx)
    feed(session, bridge, clock, [b"(lhp head=10W mode=flat)", b"G90", b"M4 S0", b"G0 X10Y10",
                                  b"G1 X30S100F1200", b"G1 Y40", b"G1 X10", b"M5"])
    clock.t += 3.0
    assert bridge.frame()["bounds"] == [10.0, 10.0, 30.0, 40.0]



def test_a_dry_run_tells_the_rehearsal_watcher_what_would_have_burned_and_the_burn_watcher_nothing():
    # the same real LightBurn stream, once armed and once as a dry run: the rehearsal watcher sees
    # in the dry run exactly the moves the burn watcher sees in the burn
    def run(armed, dry_run):
        ctx, clock = rotary(armed=armed, dry_run=dry_run)
        clock, sender, bridge, session, written = rig(ctx)
        burned, rehearsed = [], []
        bridge.burn_watch = lambda mv, start, context: burned.append((round(mv["u"], 3), round(mv["v"], 3), mv["power"]))
        bridge.rehearse_watch = lambda mv, start, context: rehearsed.append((round(mv["u"], 3), round(mv["v"], 3), mv["power"]))
        feed(session, bridge, clock, capture("rotary-start", "rotary-stop"))
        return burned, rehearsed, [l for l, c in sender.lines]
    burned, rehearsed, _ = run(armed=True, dry_run=False)
    assert burned and rehearsed == []
    dry_burned, dry_rehearsed, out = run(armed=False, dry_run=True)
    assert dry_burned == [] and dry_rehearsed == burned
    assert not any(re.search(r" S[1-9]", l) for l in out if l.startswith("G1"))      # and still nothing fires


def test_a_failing_rehearsal_watcher_never_stops_the_rehearsal():
    ctx, clock = rotary(armed=False, dry_run=True)
    clock, sender, bridge, session, written = rig(ctx)

    def boom(mv, start, context):
        raise RuntimeError("watcher bug")
    bridge.rehearse_watch = boom
    replies = feed(session, bridge, clock, capture("rotary-start", "rotary-stop"))
    assert all(r == "ok" for t, r in replies)


# -- air assist (the 20W and 40W pump: M8 on, M9 off) -----------------------------------------

def test_lightburns_air_assist_reaches_the_printer_with_the_beam_off_first():
    """LightBurn 2.1.04 sends M8 before the first move and M9 straight after the last burn, before
    its own M5. The firmware's M8/M9 wait for the planner while the PWM holds the last block's
    power, so the bridge puts M5 in front of the M9."""
    ctx, clock = rotary(module="40W")
    clock, sender, bridge, session, written = rig(ctx)
    replies = feed(session, bridge, clock, [b"(lhp head=40W mode=rotary dia=78)\n" + JOB])
    assert all(r == "ok" for t, r in replies), replies
    stream = [l for l, c in sender.lines]
    burn = [i for i, l in enumerate(stream) if re.search(r"^G1 .* S51 ", l)]
    assert burn and stream.count("M8") == 1 and stream.count("M9") == 1
    assert stream.index("M8") < burn[0]
    m9 = stream.index("M9")
    assert m9 > burn[-1] and stream[m9 - 1] == "M5"
    assert not bridge.air


def test_air_assist_goes_off_on_a_stop_a_disarm_and_the_end_of_the_program():
    ctx, clock = rotary(module="40W")
    clock, sender, bridge, session, written = rig(ctx)
    feed(session, bridge, clock, [b"(lhp head=40W mode=rotary dia=78)\nG90\nM4\nM8\nG0 X50A10\nG1 X60S100F1200\n"])
    assert bridge.air
    bridge.reset()                                       # LightBurn's Stop
    lines = [l for l, c in sender.lines]
    assert lines[-2:] == ["M5", "M9"] and not bridge.air
    feed(session, bridge, clock, [b"(lhp head=40W mode=rotary dia=78)\nM8\nG0 X50A10\n"])
    assert bridge.air
    bridge.set_context(None)                             # disarmed in OctoPrint
    assert [l for l, c in sender.lines][-1] == "M9" and not bridge.air
    r = rg.Reader(("X", "Y"))
    r.feed_line("M8")
    assert r.air
    r.feed_line("M2")
    assert not r.air
    r.feed_line("M8")
    r.reset()
    assert not r.air


def test_air_assist_with_the_beam_off_sends_no_extra_m5():
    ctx, clock = rotary(module="40W")
    clock, sender, bridge, session, written = rig(ctx)
    feed(session, bridge, clock, [b"(lhp head=40W mode=rotary dia=78)\nG90\nM8\nM9\n"])
    lines = [l for l, c in sender.lines]
    assert lines[-2:] == ["M8", "M9"]

def test_a_disarm_is_never_held_over_from_the_job_before():
    ctx, clock = rotary()
    c, sender, bridge, session, written = rig(ctx, window=1, depth=500)
    sender.instant = False
    for l in ("G90", "M4", "G0 X50A10", "G1 X60S100F1200"):
        assert session.handle(l) == "ok"
    ctx.laser_until = None                             # the enclosure door opened: disarmed
    for l in ("G90", "M4", "G0 X50A10"):               # the next job's travel is queued: not Idle
        session.handle(l)
    assert "not armed" in session.handle("G1 X60S100F1200")


def test_a_job_with_a_marker_holds_its_arm_until_its_m2_even_if_the_queue_runs_dry():
    ctx, clock = rotary()
    c, sender, bridge, session, written = rig(ctx)
    for l in ("(lhp mode=rotary)", "G90", "M4", "G0 X50A10", "G1 X60S100F1200"):
        assert session.handle(l) == "ok"
    clock.t += 901                                     # the arm expires...
    while bridge.pump():
        pass
    c.t = bridge.busy_until + 5                        # ... and the bridge's queue has run dry
    assert bridge.state() == "Idle"
    assert session.handle("G1 X70S100F1200") == "ok"    # the same job carries on
    session.handle("M2")
    for l in ("(lhp mode=rotary)", "G90", "M4", "G0 X50A10"):
        session.handle(l)
    assert "expired" in session.handle("G1 X60S100F1200")   # the next job checks again


# -- the beam really goes off ----------------------------------------------------------------------

HEAD = ("(lhp head=10W mode=flat)", "G90", "M3")


class Laser(object):
    """What the firmware's laser does with the lines the printer got, in order: M3 allows the inline
    power of each G1, M3 S<n> lights it, the last power stays on until an M5."""

    def __init__(self):
        self.enabled, self.power, self.burned = False, 0.0, []

    def line(self, line):
        code = line.split(";")[0].split()
        words = dict((w[0], w[1:]) for w in code if len(w) > 1)
        if code and code[0] == "M5":
            self.enabled, self.power = False, 0.0
        elif code and code[0] == "M3":
            self.enabled = True
            self.power = float(words.get("S", self.power))
        elif code and code[0] == "G1" and "S" in words:
            self.power = float(words["S"]) if self.enabled else 0.0
            if self.power:
                self.burned.append(line)


def laser(sender):
    out = Laser()
    for l, _ in sender.lines:
        out.line(l)
    return out


def flat_rig(armed=True, window=2, **kw):
    clock = Clock()
    ctx = gb.FlatContext(20.5, laser_until=clock.t + 900 if armed else None, clock=clock, module="10W", **kw)
    clock2, sender, bridge, session, written = rig(ctx, window=window, depth=5000)
    ctx.clock = clock2
    return clock2, ctx, sender, bridge, session


def printer(sender, bridge, turns=5000):
    """The printer takes lines one at a time, as long as the bridge gives it some."""
    for _ in range(turns):
        if not bridge.pump() and not bridge.inflight:
            return
        if bridge.inflight:
            bridge.on_sent(bridge.inflight[0][0], bridge.gen)


def test_pause_turns_the_beam_off_when_the_jobs_own_m5_is_still_queued():
    clock, ctx, sender, bridge, session = flat_rig()
    sender.instant = False
    for l in HEAD + ("G0 X10 Y10", "G1 X100 S200 F1200", "M5"):
        assert session.handle(l) == "ok"
    printer(sender, bridge, 12)
    assert laser(sender).power == 200                     # burning, LightBurn's M5 far behind in the queue
    bridge.hold()
    printer(sender, bridge)
    assert laser(sender).power == 0 and bridge.state() == "Hold:0"
    # carrying on burns the rest of the line, not a gap, and ends dark
    before = len(laser(sender).burned)
    bridge.resume()
    printer(sender, bridge)
    done = laser(sender)
    assert done.power == 0 and not done.enabled
    assert len(done.burned) > before and "X100.000" in done.burned[-1]
    burn_lines = [l for l, c in sender.lines if l.startswith("G1") and " S200 " in l]
    assert len(done.burned) == len(burn_lines)            # every burn line burned


def test_pause_in_the_middle_of_a_stream_and_more_lines_while_paused():
    clock, ctx, sender, bridge, session = flat_rig()
    sender.instant = False
    for l in HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200"):
        session.handle(l)
    printer(sender, bridge, 12)
    bridge.hold()
    bridge.hold()                                         # LightBurn sends "!" twice
    session.handle("G1 X90 S200 F1200")
    session.handle("M5")
    printer(sender, bridge)
    assert laser(sender).power == 0
    bridge.resume()
    bridge.resume()
    printer(sender, bridge)
    done = laser(sender)
    burn_lines = [l for l, c in sender.lines if l.startswith("G1") and " S200 " in l]
    assert done.power == 0 and len(done.burned) == len(burn_lines)
    # and when LightBurn goes quiet after a resumed burn, the starvation guard still sees it armed
    clock, ctx, sender, bridge, session = flat_rig()
    sender.instant = False
    for l in HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200"):
        session.handle(l)
    printer(sender, bridge, 12)
    bridge.hold()
    bridge.resume()
    printer(sender, bridge)
    clock.t += 60
    bridge.pump()
    assert laser(sender).power == 0


def test_a_pause_with_the_beam_off_lights_nothing_on_resume():
    clock, ctx, sender, bridge, session = flat_rig()
    for l in HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200", "M5"):
        session.handle(l)
    printer(sender, bridge)
    bridge.hold()
    sender.lines[:] = []
    bridge.resume()
    printer(sender, bridge)
    assert not any(l.startswith("M3") for l, c in sender.lines)


@pytest.mark.parametrize("press", [("M3 S10",), ("M3", "G1 F100 S10")])
def test_a_held_fire_button_goes_dark_with_everything_that_ends_it(press):
    def lit(**kw):
        clock, ctx, sender, bridge, session = flat_rig(armed=False, **kw)
        bridge.set_pointer(dict(kind="spot", s_max=10, until=clock.t + 60))
        for l in press:
            assert session.handle(l) == "ok"
        printer(sender, bridge)
        return clock, sender, bridge, session

    def expire(clock, bridge):
        clock.t += 61
        bridge.pump()                                     # nobody polls the status, LightBurn is silent
    for end in (expire, lambda c, b: b.set_pointer(None), lambda c, b: b.hold(), lambda c, b: b.reset(),
                lambda c, b: b.lock_out("taking a photo"), lambda c, b: b.set_context(None)):
        clock, sender, bridge, session = lit()
        assert laser(sender).power == 10
        end(clock, bridge)
        printer(sender, bridge)
        assert laser(sender).power == 0 and not bridge.pointer_lit
        if not bridge.locked:
            bridge.resume()
            printer(sender, bridge)
            assert laser(sender).power == 0               # and a resume does not light it again
    clock, sender, bridge, session = lit(dry_run=True)
    assert laser(sender).power == 0                       # a dry run fires nothing


def test_a_press_still_queued_when_the_pointer_goes_off_never_lights():
    clock, ctx, sender, bridge, session = flat_rig(armed=False, window=0)
    bridge.set_pointer(dict(kind="spot", s_max=10, until=clock.t + 60))
    session.handle("M3 S10")
    bridge.set_pointer(None)
    bridge.window = 4
    printer(sender, bridge)
    assert laser(sender).power == 0


def test_an_s_inside_a_comment_is_not_the_fire_button():
    clock, ctx, sender, bridge, session = flat_rig(armed=False)
    bridge.set_pointer(dict(kind="spot", s_max=10, until=clock.t + 60))
    for l in ("M3 S10", "S0"):
        session.handle(l)
    bridge.reader.power = 10.0                            # as after a frame at S10
    printer(sender, bridge)
    for l in ("(PASS 2)", "(M3)", "G90 ; S5"):
        session.handle(l)
    printer(sender, bridge)
    assert laser(sender).power == 0


# -- the arm ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("end", ["M2", "M02", "m2", "M2 ; done", "M5 M2"])
def test_every_way_to_write_m2_ends_the_jobs_arm(end):
    clock, ctx, sender, bridge, session = flat_rig()
    for l in HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200", end):
        assert session.handle(l) == "ok"
    printer(sender, bridge)
    assert not bridge.job_armed and bridge.job is None
    clock.t = ctx.laser_until + 1
    for l in HEAD + ("G0 X10 Y10",):
        session.handle(l)
    assert "expired" in session.handle("G1 X60 S200 F1200")


def test_an_expired_arm_does_not_outlast_a_job_that_went_quiet():
    for quiet, ok in ((3.0, True), (11.0, False), (3 * 3600.0, False)):
        clock, ctx, sender, bridge, session = flat_rig()
        for l in HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200"):
            session.handle(l)
        printer(sender, bridge)
        ctx.laser_until = clock.t                         # the timer runs out mid-job
        clock.t = bridge.busy_until + quiet
        for _ in range(3):
            session.handle("G90")                         # chatter is not burning: it does not keep the arm
        assert (session.handle("G1 X90 S200 F1200") == "ok") is ok, quiet


# -- the door --------------------------------------------------------------------------------------

def test_the_door_stops_what_is_already_queued():
    clock, ctx, sender, bridge, session = flat_rig()
    sender.instant = False
    for l in HEAD + ("G0 X10 Y10", "G1 X300 S200 F1200", "M5", "M2"):      # all of it sent, M2 too
        session.handle(l)
    printer(sender, bridge, 12)
    burned = len(laser(sender).burned)
    ctx.laser_until = None
    assert bridge.door_opened("the enclosure door opened") is True
    printer(sender, bridge)
    done = laser(sender)
    assert done.power == 0 and len(done.burned) == burned and sender.urgent_lines == ["M410"]
    assert bridge.state() == "Alarm" and "door" in session.handle("G1 X310 S200 F1200")
    assert bridge.door_opened("again") is False


def test_the_door_leaves_framing_and_an_idle_bridge_alone():
    clock, ctx, sender, bridge, session = flat_rig(armed=False)
    bridge.set_pointer(dict(kind="spot", s_max=10, until=clock.t + 60))
    for l in ("G90", "M3", "G0 X10 Y10", "G1 X60 S10 F1200"):
        session.handle(l)
    assert bridge.door_opened("door") is False and not bridge.error
    clock, ctx, sender, bridge, session = flat_rig()
    for l in HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200", "M5"):
        session.handle(l)
    printer(sender, bridge)
    clock.t = bridge.busy_until + 1
    bridge.pump()
    assert bridge.door_opened("door") is False            # finished long ago: only the arm goes
    assert not bridge.job_armed and not bridge.error


def test_a_pause_does_not_hide_a_burn_from_the_door():
    clock, ctx, sender, bridge, session = flat_rig()
    sender.instant = False
    for l in HEAD + ("G0 X10 Y10", "G1 X300 S200 F1200"):
        session.handle(l)
    printer(sender, bridge, 12)
    bridge.hold()
    clock.t += 600
    bridge.pump()
    assert bridge.door_opened("door") is True
    burned = len(laser(sender).burned)
    bridge.resume()
    printer(sender, bridge)
    assert len(laser(sender).burned) == burned


# -- lines nobody expects --------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["G1 X20 S10 F0", "; Cut @ 1.2.3 mm/min", "G1 X" + "9" * 200 + " S10 F100"])
def test_a_line_it_cannot_handle_stops_the_job_and_the_reader_lives(bad):
    clock, ctx, sender, bridge, session = flat_rig()
    for l in HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200"):
        session.handle(l)
    assert "error:" in session.handle(bad)
    assert bridge.state() == "Alarm" and laser(sender).power == 0
    session.receive(b"\x18")
    assert session.handle("G0 X10 Y10") == "ok"


def test_the_reader_thread_survives_a_bug_anywhere():
    import time as _t
    clock, ctx, sender, bridge, session = flat_rig()
    written = []
    session._write = written.append

    def broken(*args):
        raise RuntimeError("a bug")
    bridge.jog = broken
    session.start()
    session.receive(b"$J=G91 X1 F100\n")
    session.receive(b"$I\n")
    end = _t.time() + 5
    while _t.time() < end and not any("VER" in w for w in written):
        _t.sleep(0.01)
    assert any("VER" in w for w in written) and any("error:20" in w for w in written)
    assert bridge.state() == "Alarm" and session.worker.is_alive()
    session.close()


# -- a web page is not LightBurn -------------------------------------------------------------------

@pytest.mark.parametrize("request_", [
    b"POST / HTTP/1.1\r\nHost: 127.0.0.1:2323\r\n\r\n", b"GET /?x=~! HTTP/1.1\r\n\r\n",
    b"OPTIONS / HTTP/1.1\r\n\r\n", b"PRI * HTTP/2.0\r\n\r\n", b"G0X5 / HTTP/1.1\r\n\r\n",
    b"\x16\x03\x01\x02\x00\x01", b"\r\nPOST / HTTP/1.1\r\n\r\n", b"A!~? / HTTP/1.1\r\n\r\n",
    b"BREW /" + b"a" * 400 + b" HTTP/1.1\r\n\r\n"])
@pytest.mark.parametrize("size", [1, 7, 4096])
def test_a_web_request_is_dropped_before_anything_in_it_counts(request_, size):
    clock, ctx, sender, bridge, session = flat_rig(armed=False)
    data = request_ + b"\x18G90\nG0 X50 Y50\n!~\x18"
    sender.lines[:] = []
    for i in range(0, len(data), size):
        session.receive(data[i:i + size])
    assert session.refused and not session.alive and not session.lines
    session.close()
    assert sender.lines == [] and sender.urgent_lines == []          # not even a stop: a print may be running


def test_a_stop_in_the_first_line_waits_for_it_and_a_lone_one_does_not():
    clock, ctx, sender, bridge, session = flat_rig()
    session.receive(b"\x18")
    assert sender.urgent_lines == ["M410"]
    session.receive(b"G9")
    session.receive(b"\x18")
    assert sender.urgent_lines == ["M410"]
    session.receive(b"0\n")
    assert sender.urgent_lines == ["M410", "M410"]


def test_a_line_that_is_too_long_stops_the_job_and_its_tail_is_not_a_line():
    clock, ctx, sender, bridge, session = flat_rig()
    session.receive(b"G90\n")
    session.lines.clear()
    session.receive(b"G1 X20" + b" " * 260 + b"\nG1 X200 Y5 S200 F1200\n")
    lines = [l for g, l in session.lines]
    assert lines == ["\x00too long", "G1 X200 Y5 S200 F1200"]
    assert session.handle(lines[0]) == "error:14" and bridge.state() == "Alarm"


def test_lightburns_own_openings_are_not_taken_for_a_web_request():
    for data in (b"\x18", b"?\n$I\n", b"$$\n", b"G00 G17 G40 G21 G54\n", b"GET\n", b"(lhp head=10W mode=flat)\n"):
        clock, ctx, sender, bridge, session = flat_rig()
        session.receive(data)
        assert not session.refused, data
    clock, ctx, sender, bridge, session = flat_rig()
    session.receive(b"G90\nPOST / HTTP/1.1\n")                      # only a connection's first line decides
    assert not session.refused


# -- what the adversarial review found -------------------------------------------------------------

def test_a_burn_is_over_when_the_printer_says_so_not_when_the_clock_does():
    clock, ctx, sender, bridge, session = flat_rig()
    sender.instant = False
    for l in HEAD + ("G0 X10 Y10", "G1 X20 S200 F1200", "G0 X200 Y200", "G1 X220 S200 F1200", "M5", "M2"):
        session.handle(l)
    while bridge.queue or len(bridge.inflight) > 1:       # OctoPrint has written all but the last line
        bridge.pump()
        if len(bridge.inflight) > 1:
            bridge.on_sent(bridge.inflight[0][0], bridge.gen)
    assert bridge.inflight[0][0] == "M400"                # that one waits for the ok of an M400: the head has not arrived
    clock.t += 3600
    bridge.pump()
    assert bridge.state() == "Run" and bridge.burning
    assert bridge.door_opened("door") is True and sender.urgent_lines == ["M410"]
    # ... and once it has gone out the burn is over
    clock, ctx, sender, bridge, session = flat_rig()
    for l in HEAD + ("G0 X10 Y10", "G1 X20 S200 F1200", "M5", "M2"):
        session.handle(l)
    printer(sender, bridge)
    clock.t = bridge.busy_until + 0.1
    bridge.pump()
    assert not bridge.burning and bridge.state() == "Idle"


def test_a_long_overestimate_does_not_hold_the_m5_back_when_lightburn_goes_quiet():
    clock, ctx, sender, bridge, session = flat_rig()
    for l in HEAD + ("G0 X10 Y10", "G1 X20 S200 F1200"):
        session.handle(l)
    printer(sender, bridge)
    bridge.busy_until = clock.t + 60                      # counted at LightBurn's 800 mm/min, driven at 3000
    clock.t += bridge.STARVED_S + 0.1
    bridge.pump()
    printer(sender, bridge)
    assert laser(sender).power == 0
    session.handle("G1 X30 S200 F1200")                   # and when it does come back, it burns
    printer(sender, bridge)
    assert laser(sender).burned[-1].startswith("G1 X30") or "X30.000" in laser(sender).burned[-1]


def test_a_pause_with_fire_held_since_before_the_burn_still_rearms_it():
    clock, ctx, sender, bridge, session = flat_rig()
    sender.instant = False
    for l in HEAD + ("G0 X10 Y10", "G1 X100 S200 F1200", "M5"):
        session.handle(l)
    printer(sender, bridge, 12)
    bridge.pointer_lit = True
    bridge.hold()
    bridge.resume()
    printer(sender, bridge)
    burn_lines = [l for l, c in sender.lines if l.startswith("G1") and " S200 " in l]
    assert len(laser(sender).burned) == len(burn_lines) and laser(sender).power == 0


def test_a_line_or_a_jog_that_a_stop_overtook_does_not_run():
    clock, ctx, sender, bridge, session = flat_rig()
    session.handle("G90")
    gen = session.gen
    session.receive(b"\x18")
    n = len(sender.lines)
    for l in ("G0 X150 Y77", "$J=G90G21 X100 Y100 F800"):
        with pytest.raises(gb.Reset):
            session.handle(l, gen)
    assert len(sender.lines) == n and not bridge.queue


def test_a_late_position_does_not_move_the_start_of_a_line_already_taken():
    clock, ctx, sender, bridge, session = flat_rig()
    for l in HEAD + ("G0 X10 Y10",):
        session.handle(l)

    def position():
        session.handle("G0 X100 Y100")                    # taken while M114 is on its way
        return 10.0, 10.0, 20.5, 0.0
    sender.position = position
    bridge._resync()
    assert (bridge.reader.u, bridge.reader.v) == (100.0, 100.0)


def test_a_new_mode_stops_a_burn_the_printer_still_has():
    clock, ctx, sender, bridge, session = flat_rig()
    for l in HEAD + ("G0 X10 Y10", "G1 X60 S200 F1200"):
        session.handle(l)
    printer(sender, bridge)
    assert not bridge.queue and not bridge.inflight and bridge.burning
    bridge.set_context(None)
    assert sender.urgent_lines == ["M410"] and laser(sender).power == 0


def test_a_stop_with_the_air_off_still_queued_turns_the_pump_off():
    clock, ctx, sender, bridge, session = flat_rig()
    sender.instant = False
    for l in HEAD + ("M8", "G0 X10 Y10", "G1 X60 S200 F1200", "M9", "M5"):
        session.handle(l)
    printer(sender, bridge, 12)
    air = [l for l, c in sender.lines if l in ("M8", "M9")]
    assert air == ["M8"] and bridge.queue
    bridge.reset()
    assert [l for l, c in sender.lines if l in ("M8", "M9")] == ["M8", "M9"] and not bridge.air


def test_an_air_off_handed_over_but_not_written_counts_as_not_sent():
    clock, ctx, sender, bridge, session = flat_rig()
    bridge.air = True
    bridge.inflight.append(("M9", None, 0.0, "air"))             # OctoPrint has it, the printer does not
    bridge.reset()
    assert "M9" in [l for l, c in sender.lines] and not bridge.air
