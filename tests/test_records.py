"""Rotary records (records.py and the rotary_* record commands): the two real mug measurements of
November 2026 (reduced to what the surface model reads) must come through every door unchanged."""
import copy
import json
import math
import pathlib

import pytest

from lhp_pkg import records, rotary_gcode
from lhp_pkg.records import RecordError

from helpers import Rig
from test_plugin import BridgeSender, make_plugin, module  # noqa: F401 - module is a fixture

DATA = pathlib.Path(__file__).parent / "data" / "rotary"
FOCUS = 73.95


def real(name):
    return json.loads((DATA / (name + ".json")).read_text())


def assert_pinned(record, pin):
    s = rotary_gcode.Surface(record, FOCUS)
    for y, b, top, axis_x, arc in pin:
        assert abs(s.top(y, b) - top) < 0.001 and abs(s.axis_x(y, b) - axis_x) < 0.001 and abs(s.arc_at(y) - arc) < 0.001


@pytest.mark.parametrize("name", ["mug1", "mug2"])
def test_the_real_records_are_followable_and_their_predictions_are_pinned(name):
    r = real(name)
    info = records.check(r, FOCUS)
    assert info["diameter"] == 78.897 and info["profile_points"] == 337
    assert info["runout_stations"] == (6 if name == "mug1" else 7)
    assert_pinned(r, r["pin"])


def test_records_the_bridge_must_not_be_given():
    good = real("mug2")
    for breaker, match in [
        (lambda r: r.pop("axis"), "no axis"),
        (lambda r: r["axis"].update(z0="103"), "axis.z0 is not a number"),
        (lambda r: r["axis"].update(dz_dy=0.5), "slopes"),
        (lambda r: r["summary"].update(body_to_y=r["summary"]["body_from_y"]), "no length"),
        (lambda r: (r["summary"].update(diameter=900.0), r["params"].update(diameter=900.0)), "diameter"),
        (lambda r: r["runout"][0].update(e=40.0), "runout of 40.00"),
        (lambda r: r.update(profile=[[112.0, 38.0]]), "at least two"),
        (lambda r: r.update(profile=[[112.0, 38.0], [100.0, 38.0]]), "must rise"),
        (lambda r: r.update(profile=[[112.0, 38.0], [200.0, 500.0]]), "does not fit"),
        (lambda r: r["axis"].update(x0=float("nan")), "not a number"),
    ]:
        r = copy.deepcopy(good)
        breaker(r)
        with pytest.raises(RecordError, match=match):
            records.check(r, FOCUS)
    with pytest.raises(RecordError, match="JSON object"):
        records.check([1, 2], FOCUS)


def test_setting_a_runout_moves_the_top_by_twice_e_across_the_turn():
    r = real("mug1")
    new = records.with_runout(r, [[112.0, 1.76, 193.2], [195.0, 1.09, 193.2], [275.0, 0.44, 193.2]], now=0)
    assert new is not r and r["runout"] != new["runout"]
    s = rotary_gcode.Surface(new, FOCUS)
    for y, e in ((112.0, 1.76), (195.0, 1.09), (275.0, 0.44)):
        assert abs((s.top(y, 193.2) - s.top(y, 13.2)) - 2 * e) < 1e-6
    assert new["summary"]["runout_swing"] == 3.52 and new["summary"]["runout_swing_by_y"][0] == [112.0, 3.52]
    assert records.check(new, FOCUS)["runout_max"] == 1.76
    with pytest.raises(RecordError, match="not plausible"):
        records.with_runout(r, [[112.0, 25.0, 0.0]])
    with pytest.raises(RecordError, match="share a Y"):
        records.with_runout(r, [[112.0, 1.0, 0.0], [112.0, 2.0, 0.0]])
    with pytest.raises(RecordError, match=r"\[y, e, phase_deg\]"):
        records.with_runout(r, [[112.0, 1.0]])


def test_a_runout_is_fitted_from_the_top_at_a_few_angles():
    truth = dict(e=1.09, phase=193.0, mean=141.7)
    samples = [(b, truth["mean"] + truth["e"] * math.cos(math.radians(b - truth["phase"]))) for b in (0, 90, 180, 270)]
    fit = records.fit_runout(samples)
    assert abs(fit["e"] - 1.09) < 1e-3 and abs(fit["phase_deg"] - 193.0) < 0.05 and fit["residual"] < 1e-3
    noisy = [(b, z + d) for (b, z), d in zip(samples, (0.05, -0.04, 0.03, -0.05))]
    fit = records.fit_runout(noisy)
    assert abs(fit["e"] - 1.09) < 0.08 and fit["residual"] < 0.1
    with pytest.raises(RecordError, match="three angles"):
        records.fit_runout(samples[:2])
    with pytest.raises(RecordError, match="do not spread"):
        records.fit_runout([(10, 1.0), (10, 1.1), (10, 0.9)])


def test_the_library_keeps_names_and_dated_backups(tmp_path):
    t = [1796000000.0]
    lib = records.Library(str(tmp_path), wall=lambda: t[0])
    r = real("mug1")
    assert lib.names() == [] and lib.backup(None, "x") is None
    assert lib.save("Contigo mug 1", r, note="design 03") == "Contigo mug 1"
    t[0] += 60
    lib.save("Contigo mug 2", real("mug2"))
    names = lib.names()
    assert [n["name"] for n in names] == ["Contigo mug 2", "Contigo mug 1"]
    assert names[1]["note"] == "design 03" and names[1]["diameter"] == 78.897 and names[1]["profile"] is True
    back = lib.load("Contigo mug 1")
    assert_pinned(back, r["pin"])
    for bad in ("", "../x", "a/b", "x" * 61, ".hidden"):
        with pytest.raises(RecordError):
            lib.save(bad, r)
    with pytest.raises(RecordError, match="no saved object"):
        lib.load("nothing")
    lib.forget("Contigo mug 1")
    assert [n["name"] for n in lib.names()] == ["Contigo mug 2"]
    first = lib.backup(r, "before a test")
    assert first.startswith("rotary-") and (tmp_path / "rotary_backups" / first).exists()
    second = lib.backup(r, "same second")
    assert second != first
    for i in range(40):
        t[0] += 1
        lib.backup(r, "many")
    assert len(list((tmp_path / "rotary_backups").iterdir())) == records.BACKUPS_KEPT


# -- through the plugin -------------------------------------------------------------------------

def ready(module, tmp_path):
    from lhp_pkg import grbl_bridge, jobio
    p = make_plugin(module, Rig(), tmp_path)
    p._grbl = grbl_bridge.Bridge(BridgeSender())
    p._settings.values["laser_modules"] = "10W = 73.95, 0, 0"       # the fake printer has the 10W plugged in
    p._settings.values["selected_module"] = "10W"
    p._queue = jobio.new_runner(p)
    return p


def test_a_record_comes_in_and_goes_out_unchanged_with_no_restart(module, tmp_path):
    p = ready(module, tmp_path)
    r1, r2 = real("mug1"), real("mug2")
    with pytest.raises(ValueError, match="no rotary measurement"):
        p._api_rotary_export({})
    out = p._api_rotary_import(dict(record=r1, trusted=True, note="mug 1, built from 147 touches"))
    assert out["complete"] is True and out["backup"] is None and out["summary"]["profile_points"] == 337
    assert_pinned(p._rotary, r1["pin"])
    assert_pinned(json.loads((tmp_path / "rotary.json").read_text()), r1["pin"])     # and on disk, for a restart
    # the second mug replaces it: the first is kept, the angle frame is taken as today's
    p._b_frame["shift"] = 12.5
    out = p._api_rotary_import(dict(record=json.dumps(r2), trusted=True, note="mug 2"))
    assert out["backup"].startswith("rotary-") and p._b_frame["shift"] == 0.0
    kept = json.loads((tmp_path / "rotary_backups" / out["backup"]).read_text())
    assert_pinned(kept, r1["pin"])
    exported = p._api_rotary_export({})
    assert exported["filename"].startswith("rotary-78.9mm-") and exported["filename"].endswith(".json")
    assert_pinned(exported["record"], r2["pin"])
    assert p._rotary["installed"]["trusted"] is True
    with pytest.raises(ValueError, match="no axis"):
        p._api_rotary_import(dict(record=dict(summary={}), trusted=True))
    assert_pinned(p._rotary, r2["pin"])                    # a refused import changes nothing


def test_an_untrusted_record_is_stale_until_checked_and_the_bridge_refuses_it(module, tmp_path):
    p = ready(module, tmp_path)
    p._api_rotary_import(dict(record=real("mug1")))
    assert p._rotary["complete"] is False and "has not been checked on this clamping" in p._rotary["stale"]["reason"]
    with pytest.raises(ValueError, match="stale"):
        p._api_bridge_mode(dict(mode="rotary"))
    with pytest.raises(ValueError, match="say why"):
        p._api_rotary_trust(dict(reason="ok"))
    p._api_rotary_trust(dict(reason="same clamping as the measurement, nothing has been touched since"))
    assert p._rotary["complete"] is True and "stale" not in p._rotary
    assert p._rotary["trusted"][0]["reason"].startswith("same clamping")
    assert any("trusted by hand" in line for line in p._log)
    with pytest.raises(ValueError, match="not stale"):
        p._api_rotary_trust(dict(reason="again, for no reason at all"))


def test_saving_and_loading_a_named_object(module, tmp_path):
    p = ready(module, tmp_path)
    with pytest.raises(ValueError, match="no rotary measurement"):
        p._api_rotary_save(dict(name="x"))
    p._api_rotary_import(dict(record=real("mug1"), trusted=True))
    out = p._api_rotary_save(dict(name="Contigo West Loop", note="true profile, 147 touches"))
    assert out["library"][0]["name"] == "Contigo West Loop"
    p._api_rotary_import(dict(record=real("mug2"), trusted=True))
    # a like mug clamped afresh: the shape comes back, stale until checked here
    out = p._api_rotary_load(dict(name="Contigo West Loop"))
    assert out["complete"] is False and "loaded from the saved object" in p._rotary["stale"]["reason"]
    assert_pinned(p._rotary, real("mug1")["pin"]) and "library" not in p._rotary
    # the very same clamping (an accidental overwrite undone)
    out = p._api_rotary_load(dict(name="Contigo West Loop", same_clamping=True))
    assert out["complete"] is True
    assert p._api_rotary_library({})["library"][0]["body_length"] == 172.0
    p._api_rotary_forget(dict(name="Contigo West Loop"))
    assert p._api_rotary_library({})["library"] == []
    with pytest.raises(ValueError, match="no saved object"):
        p._api_rotary_load(dict(name="Contigo West Loop"))


def test_a_measured_wobble_goes_onto_the_stored_measurement(module, tmp_path):
    p = ready(module, tmp_path)
    p._api_rotary_import(dict(record=real("mug1"), trusted=True))
    before = rotary_gcode.Surface(p._rotary, FOCUS).top(112.0, 193.2)
    samples = {"112": [[b, 135.9 + 1.76 * math.cos(math.radians(b - 193.2))] for b in (0, 90, 180, 270)],
               "275": [[b, 137.6 + 0.44 * math.cos(math.radians(b - 193.2))] for b in (0, 90, 180, 270)]}
    out = p._api_rotary_runout(dict(samples=samples, note="side camera, four angles"))
    assert abs(out["fits"]["112"]["e"] - 1.76) < 1e-3 and abs(out["fits"]["275"]["phase_deg"] - 193.2) < 0.05
    assert out["summary"]["runout_max"] == 1.76 and out["backup"].startswith("rotary-")
    s = rotary_gcode.Surface(p._rotary, FOCUS)
    assert abs((s.top(112.0, 193.2) - s.top(112.0, 13.2)) - 3.52) < 1e-3 and s.top(112.0, 193.2) != before
    assert p._rotary["runout_note"] == "side camera, four angles"
    with pytest.raises(ValueError, match="give stations"):
        p._api_rotary_runout({})
    with pytest.raises(ValueError, match="not plausible"):
        p._api_rotary_runout(dict(stations=[[112.0, 30.0, 0.0]]))


def test_a_replaced_measurement_unties_the_job_queue_and_is_refused_while_it_burns(module, tmp_path):
    from lhp_pkg import jobio
    p = ready(module, tmp_path)
    p._api_rotary_import(dict(record=real("mug1"), trusted=True))
    io = jobio.JobIO(p)
    a = io.identity()
    p._api_rotary_runout(dict(stations=[[112.0, 1.76, 193.2]]))
    b = io.identity()
    assert a["shape"] != b["shape"] and a["record"] == b["record"]
    p._queue.working = True
    for call, data in ((p._api_rotary_import, dict(record=real("mug2"), trusted=True)),
                       (p._api_rotary_runout, dict(stations=[[112.0, 1.0, 0.0]])),
                       (p._api_rotary_load, dict(name="x"))):
        with pytest.raises(ValueError, match="queue is burning"):
            call(data)
