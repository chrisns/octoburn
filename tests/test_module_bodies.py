"""The module_bodies setting: a module's size, for the rotary clearance check, without editing the source."""
import pytest

import test_plugin as tp
from test_plugin import module      # noqa: F401  (the fixture)
from lhp_pkg import rotary_gcode as rg, settings


def test_a_module_body_is_read_from_the_settings():
    assert settings.parse_bodies("") == {}
    got = settings.parse_bodies("40W = 8, 60, 50, 61, 51\n\n")
    assert got == {"40W": dict(gap=8.0, reach=(60.0, 50.0, 61.0, 51.0))}
    env = rg.module_envelope("40W", got)
    assert env == dict(name="40W", gap=8.0, reach=(60.0, 50.0, 61.0, 51.0))


@pytest.mark.parametrize("text", ["40W = 8", "40W = 8, 60, 50, 60", "= 8, 60, 50, 60, 50", "40W = 8, -60, 50, 60, 50",
                                  "40W = 8, 0, 50, 60, 50", "40W = -1, 60, 50, 60, 50", "40W = 600, 60, 50, 60, 50",
                                  "40W = nan, 60, 50, 60, 50", "40W = 8, 60, 50, 60, 50\n40W = 9, 60, 50, 60, 50"])
def test_a_body_that_is_not_whole_is_refused(text):
    with pytest.raises(settings.SettingsError, match="module bodies"):
        settings.parse_bodies(text)


def test_the_10w_gap_can_only_go_down():
    assert rg.module_envelope("10W")["gap"] == 10.0
    assert rg.module_envelope("10W", None, 4.0)["gap"] == 4.0
    assert rg.module_envelope("10W", None, 10.0)["gap"] == 10.0
    assert rg.module_envelope("10W", settings.parse_bodies("10W = 6, 80, 40, 80, 40"), 10.0)["gap"] == 6.0
    assert rg.module_envelope("2w ir", None, 1.0)["gap"] == 3.0        # module_gap is the 10W's only


def test_the_plugin_reads_the_setting_and_refuses_a_module_not_in_it(module, tmp_path):            # noqa: F811
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    with pytest.raises(ValueError, match="Module bodies"):
        p._module_envelope(p._checked_loose(), dict(name="40W"))
    p._settings.values["module_bodies"] = "40W = 7, 60, 50, 60, 50"
    env = p._module_envelope(p._checked_loose(), dict(name="40W"))
    assert env["gap"] == 7.0 and env["reach"][1] == 50.0
    with pytest.raises(ValueError, match="module bodies"):
        p.on_settings_save(dict(module_bodies="40W = 7"))


def test_something_hung_under_the_10w_counts_on_the_rotary_too(module, tmp_path):                  # noqa: F811
    from lhp_pkg import grbl_bridge
    p = tp.make_plugin(module, tp.Rig(), tmp_path)
    p._grbl = grbl_bridge.Bridge(tp.BridgeSender())
    p._rotary = tp.rotary_result()
    p._settings.values["laser_modules"] = "10W = 5.75, 0, 0"
    p._settings.values["selected_module"] = "10W"
    p._settings.values["module_gap"] = 4.0
    p._api_bridge_mode(dict(mode="rotary"))
    assert p._grbl.context.envelope["gap"] == 4.0
