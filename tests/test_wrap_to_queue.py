"""The whole loop: the band builder writes a plan, the job queue burns part of it, its ledger goes
back to the builder, and the rebuilt job holds exactly what is left (nothing twice, nothing lost)."""
import copy
import json

import numpy as np
import pytest

import test_jobrunner as T
import test_wrap_bands as W
from lhp_pkg.jobrunner import JobRunner, normalise_plan

wb = W.wb


def queue_for(plan):
    w = T.World()
    r = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep)
    w.runner = r
    w.ident["record"] = (plan.get("record") or {}).get("finished")     # the measurement the plan was built on is in force
    r.add_plan(plan)
    return w, r


def test_the_builders_plan_is_one_the_queue_takes_and_checks_on_both_axes():
    job = W.plan(W.black_of((0, 20, 0, 360), (120, 150, 0, 360)), band_minutes=0.5)
    meta, bands = normalise_plan(json.loads(json.dumps(job.plan)))
    assert meta["version"] == 2 and meta["arm"] == dict(mode="rotary", y_origin=job.plan["y_origin"])
    assert len(bands) == len(job.plan["bands"])
    for band, src in zip(bands, job.plan["bands"]):
        assert band["path"] == job.plan["folder"] + "/" + src["file"]
        assert band["y_deg"] == src["y_deg"] and band["x"] == src["x"] and band["kind"] == "image"
        assert band["line_deg"] == pytest.approx(360.0 / job.plan["lines_per_turn"])
        # the bridge would record exactly the band's own extent: in place
        good = dict(burn_mm=src["expect_burn_mm"], bounds=[src["x"][0], src["y_deg"][0], src["x"][1], src["y_deg"][1]])
        assert T.check_band(band, good) == ([], [])
    # a band of the other ring at the same angles is caught by the X check alone
    z1 = [b for b in bands if b["zone"] == "Z1"][0]
    z2 = [b for b in job.plan["bands"] if b["zone"] == "Z2"][0]
    wrong = dict(burn_mm=z1["expect_mm"], bounds=[z2["x"][0], z1["y_deg"][0], z2["x"][1], z1["y_deg"][1]])
    problems, _ = T.check_band(z1, wrong)
    assert problems and "along the object" in problems[0]


def test_burn_half_rebuild_the_rest_and_nothing_is_planned_twice():
    black = W.black_of((0, 20, 0, 360), (120, 150, 0, 360))
    first = W.plan(black, band_minutes=0.5)
    w, r = queue_for(json.loads(json.dumps(first.plan)))
    n_bands = len(r.bands)
    assert n_bands >= 6
    # burn until a hold time that leaves room for about half
    half = sum(b["seconds"] for b in r.bands[:n_bands // 2])
    r.schedule(hold_at=w.wall() + half + 30 * (n_bands // 2) + 20)
    r.ready_to_work()
    assert r.work() == "held"
    done = [b["id"] for b in r.bands if b["state"] == "done"]
    assert 0 < len(done) < n_bands
    # the ledger as the Job tab downloads it
    download = dict(octoburn_ledger=1, saved=w.wall(), report=r.report(), plans=r.plan_files())
    download = json.loads(json.dumps(download))
    states = [b["state"] for b in download["plans"][0]["bands"]]
    assert states.count("done") == len(done) and set(states) == {"done", "pending"}
    assert download["plans"][0]["bands"][0]["burned"]["burn_mm"] > 0
    second = W.plan(black, band_minutes=0.5, name="rest", burned=[("ledger.json", download)])
    burned_lines = set()
    for band in first.plan["bands"]:
        if band["file"][:-6] in done:
            burned_lines |= {(band["zone"], j) for j in range(*band["lines"])}
    planned = set()
    for band in second.plan["bands"]:
        lines = {(band["zone"], j) for j in range(*band["lines"])}
        assert not (lines & planned)
        planned |= lines
    assert not (planned & burned_lines)                             # nothing twice
    every = {(b["zone"], j) for b in first.plan["bands"] for j in range(*b["lines"])}
    pixels_first = int(first.design.sum())
    assert second.plan["burn_pixels"] + second.plan["left_out"]["pixels"] == pixels_first    # nothing lost
    assert planned | burned_lines >= {x for x in every if x in planned or x in burned_lines}
    assert wb.check_coverage(second) == second.plan["burn_pixels"]
    # and the rest goes through the queue to the end
    w2, r2 = queue_for(json.loads(json.dumps(second.plan)))
    r2.ready_to_work()
    assert r2.work() == "finished"


def test_a_part_burned_band_in_the_ledger_stops_the_rebuild_until_it_is_settled():
    black = W.black_of((0, 20, 0, 360))
    first = W.plan(black, band_minutes=0.5)
    w, r = queue_for(json.loads(json.dumps(first.plan)))
    w.alarm_after = 10.0
    r.ready_to_work()
    assert r.work() == "needs_you" and r.bands[0]["state"] == "partial"
    ledger = dict(plans=json.loads(json.dumps(r.plan_files())))
    with pytest.raises(wb.Refused, match="partial"):
        W.plan(black, band_minutes=0.5, name="rest", burned=[ledger])
    r.set_band(r.bands[0]["id"], "accept")                          # someone looked: count it as burned
    ledger = dict(plans=json.loads(json.dumps(r.plan_files())))
    rest = W.plan(black, band_minutes=0.5, name="rest", burned=[ledger])
    j0, j1 = first.plan["bands"][0]["lines"]
    assert all(b["lines"][0] >= j1 or b["lines"][1] <= j0 for b in rest.plan["bands"])


def test_a_ledger_from_another_measurement_of_the_object_is_refused():
    black = W.black_of((0, 20, 0, 360))
    record = dict(W.cylinder(), finished=1796000000.0)
    first = W.plan(black, record=record, band_minutes=0.5)
    ledger = W.done(first, [first.plan["bands"][0]["file"]])
    assert W.plan(black, record=record, band_minutes=0.5, name="rest", burned=[ledger]).plan["left_out"]["lines"] > 0
    reclamped = dict(record, finished=1796050000.0)
    with pytest.raises(wb.Refused, match="another measurement"):
        W.plan(black, record=reclamped, band_minutes=0.5, name="rest", burned=[ledger])


def test_the_builders_plan_will_not_burn_on_another_measurement():
    job = W.plan(W.black_of((0, 20, 0, 360)), record=dict(W.cylinder(), finished=1796000000.0), band_minutes=0.5)
    w, r = queue_for(json.loads(json.dumps(job.plan)))
    w.ident["record"] = 1796050000.0                    # a like object, clamped and measured afresh
    r.ready_to_work()
    assert r.work() == "needs_you" and "built on another measurement" in r.reason
    assert w.sent == [] and w.arms == []
