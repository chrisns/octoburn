# coding=utf-8
"""The job queue's hands: what jobrunner.JobRunner calls `io`, made from the plugin.

Kept apart from the plugin class so the rules read in one place:

* LightBurn is asked only at the address its bridge connection came from, or at the host named in
  the settings (lightburn_host). Never at an address from an API call.
* The pre-flight asks the printer what is fitted. If the printer does not answer (a swallowed ok:
  2026-11-28 20:19), OctoPrint's queue is nudged with one faked ok and the question asked again, at
  most twice, and only here: nothing else is using the printer when a band is about to start.
* "Fitted" means on the head. M1006 names a laser whose cable is in, even one lying beside the
  machine; the laser's own tilt and safety state say where it is (2026-11-27 07:30).
* The job is tied to the rotary measurement's geometry and to the rotary's angle frame.
"""
from __future__ import absolute_import

import hashlib
import json
import os
import time

from . import jobrunner, lightburn_udp
from .jobrunner import JobHold

NUDGES = 2
NUDGE_WAIT_S = 5.0
JOB_FILE = "job.json"


def save_ledger(folder, state):
    """Write the ledger so that a crash part way leaves the old one whole (a lost ledger could
    lead to a band being burned twice): a new file, then swapped in, the previous kept as .bak."""
    path = os.path.join(folder, JOB_FILE)
    tmp = path + ".new"
    with open(tmp, "w") as handle:
        json.dump(state, handle, indent=1)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    if os.path.exists(path):
        try:
            os.replace(path, path + ".bak")
        except OSError:
            pass
    os.replace(tmp, path)


def load_ledger(folder):
    """(ledger or None, problem or None). An unreadable ledger falls back to the .bak; if neither
    reads, the damaged file is kept aside and the problem said, never silently forgotten."""
    path = os.path.join(folder, JOB_FILE)
    for candidate in (path, path + ".bak"):
        if not os.path.exists(candidate):
            continue
        try:
            with open(candidate, "r") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return data, (None if candidate == path else
                              "the ledger was unreadable; the copy before it is in use. Check which bands are done.")
        except (OSError, ValueError):
            continue
    if os.path.exists(path):
        try:
            os.replace(path, path + ".damaged")
        except OSError:
            pass
        return None, ("the ledger (job.json) could not be read and is kept as job.json.damaged. The queue is "
                      "empty: do NOT reload a plan without marking the bands already burned.")
    return None, None


def record_digest(record):
    """A short fingerprint of what a rotary measurement says about the object's shape and place:
    the axis line, the diameter, the body's ends, the runout and the profile. Notes, checks and
    the stale flag are left out, so only a different object (or a re-measured one) changes it."""
    if not record:
        return None
    s = record.get("summary") or {}
    shape = dict(
        axis=record.get("axis"),
        diameter=s.get("diameter") or (record.get("params") or {}).get("diameter"),
        body=[s.get("body_from_y"), s.get("body_to_y")],
        runout=[[r.get("y"), r.get("e"), r.get("phase_deg")] for r in record.get("runout") or [] if "e" in r],
        profile=record.get("profile"))
    return hashlib.sha1(json.dumps(shape, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def seated_problem(detected):
    """Why the detected laser cannot burn from where it is, or None. detected: the plugin's
    _detect() dict."""
    d = detected or {}
    name = d.get("module") or d.get("toolhead") or "laser"
    if not d.get("laser"):
        return "no laser is fitted (the printer says \"%s\")" % (d.get("toolhead") or "nothing")
    sec = d.get("security") or {}
    roll, pitch = sec.get("roll"), sec.get("pitch")
    tilted = (isinstance(roll, (int, float)) and isinstance(pitch, (int, float))
              and (abs(roll) >= 30 or abs(pitch) >= 30))
    if tilted:
        return ("the %s is plugged in but not on the head: it is lying on its side (roll %s, pitch %s). "
                "Fit it to the head" % (name, roll, pitch))
    if not sec:
        return "the %s did not report its safety state" % name
    if sec.get("state") != 0:
        return ("the %s's safety state is 0x%x (it is level, so on the head: the enclosure door open, or the "
                "laser too hot?): it must be 0 before it fires" % (name, sec.get("state")))
    return None


class JobIO(object):
    def __init__(self, plugin, sleep=time.sleep, make_lightburn=None):
        self.p = plugin
        self.sleep = sleep
        self.make_lightburn = make_lightburn or lightburn_udp.LightBurnUdp
        self._armed_at = None                # wall time of this band's arm
        self._armed_ctx = None               # the bridge context it made
        self._armed_dry = False

    # -- the machine -------------------------------------------------------------------------
    def preflight(self, band):
        p = self.p
        hang = getattr(p, "_hang", None)
        if hang:
            b = hang.get("last_b")
            raise JobHold("the printer's power was cut at %s after its firmware hung mid-burn%s. Nothing burns until "
                          "the rotary's angle is put back and you say so (\"The angle is restored\")"
                          % (time.strftime("%H:%M on %d %b", time.localtime(hang.get("wall") or 0)),
                             ": the rotary was at B%.3f. After power-on send a plain G28, then G92 B%.3f" % (b, b)
                             if b is not None else ""))
        if p._grbl is None:
            raise JobHold("the LightBurn bridge is off: set bridge_enabled in the settings and restart OctoPrint")
        if p._running():
            raise JobHold("a probe job is running: wait for it to finish")
        if not p._printer.is_operational():
            raise JobHold("the printer is not connected")
        if p._printer.is_printing() or p._printer.is_paused():
            raise JobHold("the printer is busy with a print job")
        if self.host() is None:
            raise JobHold("LightBurn is not connected to the bridge: open LightBurn, pick the OctoPrint device, "
                          "and wait for it to say Ready")
        state = p._grbl.state()
        if state == "Alarm":
            raise JobHold("the bridge is in an alarm (%s): press Stop in LightBurn, or turn the bridge off, to "
                          "clear it" % (p._grbl.error or "no reason given"))
        if state != "Idle":
            raise JobHold("the bridge is busy (%s): something else is moving the machine" % state)
        detected = self._detect_with_nudge()
        why = seated_problem(detected)
        if why:
            raise JobHold(why)
        # The queue moves the machine by itself, band after band: never with the door open, beam on or
        # off (a rehearsal arms nothing, so nothing else would refuse it). 2026-11-30 12:27: a beam-off
        # rehearsal ran while the door stood open for a look at the work.
        door = p._door
        if door and door[1] == "open":
            raise JobHold("the enclosure door is open: shut it first. The queue moves the machine by itself, "
                          "rehearsal or not")

    def _detect_with_nudge(self):
        p = self.p
        last = None
        for attempt in range(NUDGES + 1):
            try:
                return p._detect()
            except Exception as exception:                         # noqa: BLE001 - a timeout, or the link down
                last = exception
                if attempt == NUDGES or not p._printer.is_operational():
                    break
                p._log_line("Job queue: the printer did not answer (%s). Nudging OctoPrint's queue with one "
                            "faked ok, then asking again." % exception)
                try:
                    p._printer.fake_ack()
                except Exception:                                  # noqa: BLE001
                    p._logger.exception("job queue: fake_ack")
                self.sleep(NUDGE_WAIT_S)
        raise JobHold("the printer does not answer (%s), even after %d nudges" % (last, NUDGES))

    def identity(self):
        p = self.p
        r = p._rotary or {}
        return dict(record=r.get("finished"), shape=record_digest(r),
                    b_shift=round(float(p._b_frame.get("shift") or 0.0), 3))

    def arm(self, arm, minutes, dry_run):
        data = dict(arm, laser=not dry_run, arm_minutes=minutes, dry_run=bool(dry_run))
        self._armed_at, self._armed_ctx = time.time(), None
        self.p._api_bridge_mode(data)
        self._armed_ctx, self._armed_dry = self.p._grbl.context, bool(dry_run)

    def incident(self):
        """Why the band being burned can no longer be trusted, or None. The bridge holds its arm
        through a job and the firmware only caps the beam while the door is open, so a door opened
        mid-band lets every move run with next to no power: length and place would still match."""
        p = self.p
        if self._armed_at is None:
            return None
        opened = getattr(p, "_door_opened_at", None)
        if opened is not None and opened >= self._armed_at:
            return ("the enclosure door was opened during the band (at %s): the firmware caps the beam while it "
                    "is open" % time.strftime("%H:%M:%S", time.localtime(opened)))
        ctx = p._grbl.context if p._grbl is not None else None
        if ctx is None or (self._armed_ctx is not None and ctx is not self._armed_ctx):
            return "the bridge's mode was changed or switched off during the band"
        if not self._armed_dry and getattr(ctx, "laser_until", None) is None:
            return "the laser was disarmed during the band"
        seen = getattr(p, "_security_seen", None)
        if seen and seen[0] >= self._armed_at and seen[1].get("state", 0) != 0:
            return "the laser reported safety state 0x%x during the band" % seen[1]["state"]
        return None

    def disarm(self, why):
        self._armed_at = None
        self.p._bridge_disarm(why)

    def bridge_state(self):
        b = self.p._grbl
        return b.state() if b is not None else "Alarm"

    def bridge_error(self):
        b = self.p._grbl
        return b.error if b is not None else "the bridge is off"

    # -- LightBurn ---------------------------------------------------------------------------
    def host(self):
        """Where LightBurn is: the setting, else the computer its bridge connection came from."""
        return self._config()["host"] or self.p._grbl_client or None

    def _config(self):
        from . import settings as config_module
        try:
            return config_module.job_config(dict(lightburn_host=self.p._settings.get(["lightburn_host"]),
                                                 job_notify_service=self.p._settings.get(["job_notify_service"])))
        except config_module.SettingsError as exception:
            raise JobHold(str(exception))

    def lightburn(self, command, timeout):
        host = self.host()
        if host is None:
            return None
        return self.make_lightburn(host).ask(command, timeout)

    # -- telling people ----------------------------------------------------------------------
    def log(self, text):
        self.p._log_line(text)

    def save(self, state):
        save_ledger(self.p.get_plugin_data_folder(), state)

    def changed(self):
        self.p._plugin_manager.send_plugin_message(self.p._identifier, dict(type="job"))

    def notify(self, kind, text):
        p = self.p
        service = self._config()["notify"]
        if not service:
            return
        cfg = getattr(p, "_link_cfg", None) or {}
        if not cfg.get("ha_url") or not cfg.get("ha_token"):
            p._log_line("Job queue: job_notify_service is set but the Home Assistant URL and token are not.")
            return
        from .air import HomeAssistant
        title = dict(finished="OctoBurn: job finished", needs_you="OctoBurn needs you").get(kind, "OctoBurn")
        HomeAssistant(cfg["ha_url"], cfg["ha_token"]).notify(service, title, text)


def new_runner(plugin, saved=None, **kwargs):
    return jobrunner.JobRunner(JobIO(plugin), saved=saved, **kwargs)
