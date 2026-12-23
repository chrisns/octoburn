"""The serial link guard, replayed against the real stalls of 2026-11-23."""
import os

import pytest
import re
from datetime import datetime

from lhp_pkg import linkguard

DATA = os.path.join(os.path.dirname(__file__), "data", "serial")
LINE = re.compile(r"^(\S+ \S+) - (Send|Recv): (.*)$")


class Clock(object):
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def replay(name, guard=None, step=0.1, hang_s=0.0):
    """Feed a serial.log excerpt through a guard with a clock driven by the log's own times,
    stepping the guard every `step` seconds of log time. `hang_s` carries on past the excerpt's
    end for that long with only the 2 s temperature reports arriving, as the real hangs did (they
    lasted minutes). Returns (guard, actions)."""
    clock = Clock()
    acts = []
    g = guard or linkguard.LinkGuard(fake_ack=lambda: acts.append("fake_ack"), stop=lambda: acts.append("stop"),
                                     power_off=lambda: acts.append("power"), clock=clock)
    g.clock = clock
    last_step = None
    for raw in open(os.path.join(DATA, name), errors="replace"):
        m = LINE.match(raw.rstrip("\n"))
        if not m:
            continue
        t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f").timestamp()
        if last_step is None:
            last_step = t
        while last_step + step <= t:              # time passes between lines: the guard checks
            last_step += step
            clock.t = last_step
            g.step()
        clock.t = t
        if m.group(2) == "Send":
            g.sent(m.group(3))
            g.last_send_t = t
        else:
            g.received(m.group(3))
    end = last_step
    g.hang_end = end
    while last_step is not None and last_step + step <= end + hang_s:
        last_step += step
        clock.t = last_step
        if int((last_step - end) / 2.0) != int((last_step - step - end) / 2.0):
            g.received(" T:0.00 /0.00 B:-12.81 /0.00")
        g.step()
        if acts and not hasattr(g, "caught_at"):
            g.caught_at = last_step
    return g, acts


def test_a_burn_line_is_a_g1_that_fires():
    assert linkguard.is_burn("G1 X156.091 Y166.549 Z145.824 B-243.894 S46 F2219")
    assert not linkguard.is_burn("G1 X10 S0 F1200")
    assert not linkguard.is_burn("G0 X156.597 Y116.827 B217.716 F3000")
    assert not linkguard.is_burn("M3 S0")
    assert not linkguard.is_burn("M400")


def test_each_real_stall_is_caught_by_faking_the_lost_ok():
    for name in ("stall1_glued_report.log", "stall2_band_pass.log", "stall3_after_travel.log"):
        g, acts = replay(name, hang_s=30.0)
        assert acts[:1] == ["fake_ack"], (name, acts)
        # caught once the queued motion has had its time plus ok_s: within 10 s of the last line sent
        assert g.events[0][0] - g.last_send_t <= 10.0, (name, g.events[0][0] - g.last_send_t)


def test_normal_burning_and_a_long_m3_wait_are_left_alone():
    for name in ("normal_minute.log", "m3_wait_after_travel.log"):
        g, acts = replay(name)
        assert acts == [], (name, acts)


def test_a_silent_printer_stops_the_burn_then_cuts_the_power():
    clock = Clock()
    acts = []
    g = linkguard.LinkGuard(fake_ack=lambda: acts.append("fake_ack"), stop=lambda: acts.append("stop"),
                            power_off=lambda: acts.append("power"), clock=clock)
    g.sent("G1 X1 B10 S46 F2000")
    for t in (1.0, 2.5):                           # no temperature reports: the printer is silent
        clock.t = t
        g.step()
    assert acts == ["stop"]
    clock.t = 6.0
    g.step()
    assert acts == ["stop", "power"]


def test_a_second_lost_ok_before_a_real_one_stops_the_burn_and_a_real_ok_cancels_the_power_cut():
    clock = Clock()
    acts = []
    g = linkguard.LinkGuard(fake_ack=lambda: acts.append("fake_ack"), stop=lambda: acts.append("stop"),
                            power_off=lambda: acts.append("power"), clock=clock)
    g.sent("G1 X1 B10 S46 F2000")
    clock.t = 1.0
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    clock.t = 2.2
    g.step()
    assert acts == ["fake_ack"]
    g.sent("G1 X2 B11 S46 F2000")                  # OctoPrint sends on after the fake ok
    clock.t = 3.0
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    clock.t = 4.5
    g.step()
    assert acts == ["fake_ack", "stop"]
    clock.t = 5.0
    g.received("ok")                               # the printer answers again: no power cut
    clock.t = 9.0
    g.step()
    assert acts == ["fake_ack", "stop"]


def test_a_real_ok_resets_the_count_so_occasional_losses_each_get_one_fake():
    clock = Clock()
    acts = []
    g = linkguard.LinkGuard(fake_ack=lambda: acts.append("fake_ack"), stop=lambda: acts.append("stop"),
                            clock=clock)
    for k in range(3):
        base = k * 10.0
        clock.t = base
        g.sent("G1 X1 B10 S46 F2000")
        clock.t = base + 1.0
        g.received(" T:0.00 /0.00")
        clock.t = base + 2.5
        g.step()
        g.sent("G1 X2 B11 S46 F2000")
        clock.t = base + 2.6
        g.received("ok")
    assert acts == ["fake_ack"] * 3


def test_an_ok_held_back_by_a_full_queue_of_slow_moves_is_not_lost():
    # 21:30 and 21:34 on 2026-11-23: the guard faked oks that were only late behind a 6 s turn,
    # then stopped the burn; the oks all arrived at the quickstop
    for name in ("slow_queue_not_lost.log", "slow_queue_not_lost2.log"):
        g, acts = replay(name)
        assert acts == [], (name, acts)


def test_the_motion_estimate_uses_length_over_feed():
    g = linkguard.LinkGuard(fake_ack=lambda: None, stop=lambda: None)
    assert g.move_seconds("G0 X0 Y0 Z0 B0 F3000") == 0.0          # first sight of each axis: no estimate
    assert abs(g.move_seconds("G0 B-148 F1500") - 5.92) < 0.01
    assert abs(g.move_seconds("G1 X30 S10") - 60 * (30 ** 2) ** 0.5 / 1500) < 1e-9   # F is modal
    assert g.move_seconds("M400") == 0.0


def test_a_lost_ok_behind_a_long_travel_waits_for_the_travel_and_ok_s_only():
    # 23:54 on 2026-11-23: a real lost ok, 3 s after a 6.2 s travel (155 deg at the B ceiling) went
    # into the queue with 15 short burns behind it. The ok could not come before the travel ended;
    # the guard faked it ok_s after the estimated end of the queue, so the beam dwelt about 2 s
    g, acts = replay("stall4_short_moves.log", hang_s=10.0)
    assert acts[:1] == ["fake_ack"], acts
    assert g.events[0][0] - g.busy_until <= g.ok_s + 0.15, g.events[0][0] - g.busy_until
    assert g.events[0][0] - g.last_send_t <= 7.0


def test_the_queue_estimate_counts_only_the_moves_the_firmware_can_hold():
    clock = Clock()
    g = linkguard.LinkGuard(fake_ack=lambda: None, stop=lambda: None, clock=clock)
    g.sent("G0 X0 Y0 Z0 B0 F1500")
    for k in range(200):                      # 200 x 0.4 s of moves sent in a burst
        g.sent("G1 X%.1f S10 F1500" % (10.0 * (k + 1)))
    assert g.busy_until - clock.t <= linkguard.PLANNER_MOVES * 0.4 + 1e-6


# -- the total hang (2026-11-25 13:20:48): no oks AND no reports ---------------------------------

def hang_guard(clock, acts, running=lambda: True, hang_s=8.0):
    return linkguard.LinkGuard(fake_ack=lambda: acts.append("fake_ack"), stop=lambda: acts.append("stop"),
                               power_off=lambda: acts.append("power"), clock=clock, hang_s=hang_s, running=running)


def silence(g, clock, seconds, step=0.1):
    end = clock.t + seconds
    while clock.t + step <= end:
        clock.t += step
        g.step()


def test_real_burning_never_looks_like_a_hang():
    # every real excerpt with the hang rule on and a job "running" throughout: the longest gap
    # between two lines from the printer is nowhere near 8 s, and the rule never fires
    for name in ("normal_minute.log", "m3_wait_after_travel.log", "slow_queue_not_lost.log",
                 "slow_queue_not_lost2.log"):
        clock, acts = Clock(), []
        g, _ = replay(name, guard=hang_guard(clock, acts))
        assert g.hang is None and "power" not in acts, (name, acts)
    for name in ("stall1_glued_report.log", "stall2_band_pass.log", "stall3_after_travel.log"):
        # a lost ok (the printer still reporting) is the other rule's business, not a hang
        clock, acts = Clock(), []
        g, _ = replay(name, guard=hang_guard(clock, acts), hang_s=30.0)
        assert g.hang is None, name
        assert acts[:1] == ["fake_ack"], (name, acts)


def test_the_longest_silence_in_real_burning_leaves_a_wide_margin():
    worst = 0.0
    for name in ("normal_minute.log", "slow_queue_not_lost.log", "slow_queue_not_lost2.log"):
        last = None
        for raw in open(os.path.join(DATA, name), errors="replace"):
            m = LINE.match(raw.rstrip("\n"))
            if m and m.group(2) == "Recv":
                t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f").timestamp()
                if last is not None:
                    worst = max(worst, t - last)
                last = t
    assert worst < 4.0, worst


def test_a_total_hang_mid_burn_cuts_the_power_within_ten_seconds_and_keeps_the_angle():
    # a real minute of burning, then nothing at all, as on 25 Nov
    clock, acts = Clock(), []
    g, _ = replay("normal_minute.log", guard=hang_guard(clock, acts))
    clock = g.clock                                 # replay drives the guard with its own clock
    assert acts == []
    last_b = g.pos.get("B")
    t0 = clock.t
    silence(g, clock, 8.9)
    assert acts == [], "not before hang_s and the second look"
    silence(g, clock, 0.6)
    assert acts == ["power", "stop"] and g.powered_off
    assert clock.t - t0 < 10.0
    assert g.hang["last_b"] == last_b and last_b is not None
    assert g.hang["silent_s"] >= 8.0 and g.hang["last_line"]
    assert g.events[-1][1] == "hang"
    silence(g, clock, 30.0)
    assert acts == ["power", "stop"], "once"


def test_silence_with_no_job_running_is_not_a_hang():
    clock, acts = Clock(), []
    g = hang_guard(clock, acts, running=lambda: False)
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    silence(g, clock, 120.0)
    assert acts == [] and g.hang is None


def test_a_job_that_starts_after_a_quiet_spell_gets_its_full_time():
    # the printer was quiet (disconnected, say) long before the job began: the count starts with the job
    clock, acts = Clock(), []
    state = dict(run=False)
    g = hang_guard(clock, acts, running=lambda: state["run"])
    silence(g, clock, 60.0)
    state["run"] = True
    silence(g, clock, 7.0)
    assert acts == []
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    silence(g, clock, 7.0)
    assert acts == []


def test_a_line_before_the_second_look_cancels_it():
    clock, acts = Clock(), []
    g = hang_guard(clock, acts)
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    silence(g, clock, 8.5)                          # past hang_s: first look
    assert g.silent_since is not None and acts == []
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")      # it was only slow
    silence(g, clock, 5.0)
    assert acts == [] and g.hang is None


def test_the_hang_rule_is_off_at_zero_and_without_a_power_switch_it_still_stops_the_bridge():
    clock, acts = Clock(), []
    g = hang_guard(clock, acts, hang_s=0.0)
    g.received("ok")
    silence(g, clock, 60.0)
    assert acts == []
    clock, acts = Clock(), []
    g = linkguard.LinkGuard(fake_ack=lambda: None, stop=lambda: acts.append("stop"), power_off=None, clock=clock,
                            hang_s=8.0, running=lambda: True)
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    silence(g, clock, 12.0)
    assert acts == ["stop"] and g.hang is not None


def test_a_printer_that_never_reports_by_itself_is_not_taken_for_a_hung_one():
    clock, acts = Clock(), []
    g = hang_guard(clock, acts)
    g.received("ok T:0.00 /0.00 B:20.00 /0.00")       # an answer to M105, not a report of its own
    g.sent("M5")
    silence(g, clock, 60.0)                          # one long move ahead of the M5
    assert acts == [] and g.hang is None


def test_a_power_cut_with_a_burn_line_waiting_keeps_the_angle_too():
    # the common hang: a burn line is the one that waits, so the lost-ok rule acts long before hang_s
    clock, acts = Clock(), []
    g, _ = replay("normal_minute.log", guard=hang_guard(clock, acts))
    clock = g.clock
    b = g.pos["B"]
    line = "G1 X150.000 Y100.000 Z140.000 B%.3f S255 F1000" % b
    for _ in range(40):
        g.sent(line)
        g.received("ok")
    g.sent(line)
    silence(g, clock, 20.0)
    assert acts == ["stop", "power"]
    assert g.hang["last_b"] == pytest.approx(b) and g.hang["b_from"] == g.hang["b_to"]
    assert g.hang["last_line"] == line
    assert "send G92 B%.3f" % b in linkguard.angle_text(g.hang)


def test_one_report_long_ago_does_not_make_silence_a_hang():
    clock, acts = Clock(), []
    g = hang_guard(clock, acts)
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    for _ in range(10):
        clock.t += 1.0
        g.received("ok")
    g.sent("M400")
    silence(g, clock, 30.0)
    assert acts == [] and g.hang is None


def test_the_first_turn_of_a_job_is_not_given_as_certain():
    clock, acts = Clock(), []
    g = hang_guard(clock, acts)
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    g.sent("G0 X10 B-20 F3000")
    silence(g, clock, 12.0)
    text = linkguard.angle_text(g.hang)
    assert "on its way to B-20.000" in text and "G92 B-20" not in text


def test_the_angle_is_a_range_when_the_rotary_was_turning():
    clock, acts = Clock(), []
    g = hang_guard(clock, acts)
    g.received(" T:0.00 /0.00 B:-12.81 /0.00")
    for b in range(0, 100, 2):
        g.sent("G0 X10 B%d F3000" % b)
        g.received("ok")
    silence(g, clock, 12.0)
    text = linkguard.angle_text(g.hang)
    assert g.hang["last_b"] == 98.0 and g.hang["b_to"] == 98.0 and g.hang["b_from"] == 98.0 - 2 * (linkguard.PLANNER_MOVES - 1)
    assert "somewhere between" in text and "G92 B<that angle>" in text and "G92 B98" not in text
    assert linkguard.angle_text(dict(last_b=None)) == ""


def test_a_lost_ok_of_an_m5_or_m400_is_faked_long_after_the_head_arrived():
    for cmd in ("M5", "M400"):
        clock, acts = Clock(), []
        g = linkguard.LinkGuard(fake_ack=lambda: acts.append("fake_ack"), stop=lambda: acts.append("stop"), clock=clock)
        g.pos.update(X=0.0, Y=0.0)
        for line in ("G0 X0 Y0 F600", "G1 X100 S200 F600"):           # 10 s of motion
            g.sent(line)
            g.received("ok")
        g.sent(cmd)
        for _ in range(240):
            clock.t += 0.1
            g.received(" T:21.0 /0.0")
            g.step()
        assert acts == [], cmd                                        # 24 s: the head has 10 of them
        for _ in range(20):
            clock.t += 0.1
            g.received(" T:21.0 /0.0")
            g.step()
        assert acts == ["fake_ack"], cmd


def test_a_quickstop_ends_the_wait_for_motion_that_will_not_run():
    clock, acts = Clock(), []
    g = linkguard.LinkGuard(fake_ack=lambda: acts.append("fake_ack"), stop=lambda: acts.append("stop"), clock=clock)
    g.sent("G0 X0 Y0 F600")
    g.received("ok")
    g.sent("G1 X300 S200 F600")                                       # 30 s
    g.received("ok")
    g.sent("M410")
    g.received("ok")
    g.sent("G1 X301 S200 F6000")
    for _ in range(25):
        clock.t += 0.1
        g.received(" T:21.0 /0.0")
        g.step()
    assert acts == ["fake_ack"]


def _guarded():
    clock, acts = Clock(), []
    g = linkguard.LinkGuard(fake_ack=lambda: acts.append("fake_ack"), stop=lambda: acts.append("stop"),
                            power_off=lambda: acts.append("power"), clock=clock)

    def wait(seconds, talking=True):
        for i in range(int(round(seconds * 10))):
            clock.t += 0.1
            if talking and i % 20 == 19:
                g.received(" T:21.0 /0.0")
            g.step()
    return g, acts, wait


def _burn(g):
    for line in ("G0 X0 Y0 F600", "M3 S0", "G1 X300 S200 F600"):          # 30 s
        g.sent(line)
        g.received("ok")


def test_a_lost_ok_of_the_quickstop_does_not_keep_the_beam_on():
    g, acts, wait = _guarded()
    _burn(g)
    g.sent("M410")
    wait(4)
    assert acts == ["fake_ack"]
    g.sent("M5")                                                         # and its ok is lost as well
    wait(4)
    assert acts == ["fake_ack", "fake_ack"]


def test_a_lost_ok_of_fires_m3_lets_the_release_through():
    g, acts, wait = _guarded()
    g.sent("M3 S10")
    wait(14)
    assert acts == []
    wait(4)
    assert acts == ["fake_ack"]


def test_a_printer_that_dies_during_an_m5_loses_its_power_and_one_that_dies_dark_does_not():
    g, acts, wait = _guarded()
    _burn(g)
    g.sent("M5")
    wait(4)
    wait(60, talking=False)
    assert acts == ["stop", "power"]                                     # never "it kept talking"
    g, acts, wait = _guarded()
    _burn(g)
    g.sent("M5")
    wait(30)
    g.received("ok")
    g.sent("M400")
    wait(60, talking=False)
    assert acts == []


def test_a_second_late_ok_waits_longer_and_never_cuts_the_power():
    g, acts, wait = _guarded()
    _burn(g)
    g.sent("M400")
    wait(110)
    g.sent("M400")
    wait(50)
    assert acts == ["fake_ack"]
    wait(20)
    assert acts == ["fake_ack", "fake_ack"]


def test_the_power_can_be_cut_a_second_time():
    g, acts, wait = _guarded()
    for _ in range(2):
        _burn(g)
        g.sent("G1 X301 S200 F600")
        wait(90, talking=False)
        g.received("ok")                                                 # switched on again by hand
    assert acts == ["stop", "power"] * 2


def test_a_long_travel_from_an_unknown_place_is_not_a_lost_ok():
    g, acts, wait = _guarded()                                           # just started: no position, no feed
    g.sent("G0 X10 Y10 Z21 F1500")
    g.received("ok")
    g.sent("M3 S0")
    wait(24)
    g.received("ok")
    g.sent("G1 X20 S200 F1500")
    wait(1)
    assert acts == []


def test_a_late_m5_does_not_use_up_the_burn_lines_one_fake():
    g, acts, wait = _guarded()
    _burn(g)
    g.received("ok")
    g.sent("M5")
    wait(120)
    n = len(acts)
    assert n and set(acts) == {"fake_ack"}
    g.sent("G1 X290 S200 F6000")
    wait(4)
    assert acts == ["fake_ack"] * (n + 1)                                # not a stop, nor a power cut


def test_a_burn_line_whose_printer_spoke_once_and_died_is_a_silent_printer():
    g, acts, wait = _guarded()
    _burn(g)
    g.sent("G1 X301 S200 F600")
    wait(6)
    wait(60, talking=False)
    assert acts == ["stop", "power"]


def test_many_moves_from_unknown_places_do_not_add_up():
    g, acts, wait = _guarded()
    for _ in range(50):
        g.relative = True
        g.sent("G1 Z1 F600")
        g.relative = False
        g.sent("G1 Z20 F600")
        g.received("ok")
    assert 0 < g.far_until - g.clock() <= 60.0 * linkguard.UNKNOWN_MM / 600 + 1
