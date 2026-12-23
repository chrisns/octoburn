#!/usr/bin/env python3
"""A local preview of the OctoBurn tab: the real template, CSS and view model, bound against canned
status JSON. No OctoPrint and no printer are touched while it runs, so the tab can be changed and
looked at (and screenshotted at phone width) without going near a burn.

    python tools/ui_preview.py --fetch http://octoprint.local:5000 --key-file ~/.octoprint_key
        once: copies OctoPrint's own CSS, libraries and fonts, and the plugin's status as it is now,
        into tools/.ui_preview/ (ignored by git: the status holds your machine's details)
    python tools/ui_preview.py [--port 8791]
        http://127.0.0.1:8791/?s=<scenario>&tab=<pane>        desktop
        http://127.0.0.1:8791/phone?s=<scenario>&tab=<pane>   three phone-width views of the page

Scenarios: idle, parked (a laser plugged in but not on the head), stale (a stale measurement and
saved objects), hang (after a hang power cut), and the job queue's states made by running the real runner over the real mug job in
tests/data: ready, burning, holding, held, waiting, needs, box, finished. Panes: burn, job, rotary, setup.

The plugin's static files are read from the checkout on every request: edit, reload, look.
Standard library only (the job states need the repo's test fixtures and its .venv's Python).
"""
import argparse
import copy
import json
import os
import sys
import time
import types
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "octoprint_laserheightprobe")
CACHE = os.path.join(ROOT, "tools", ".ui_preview")
ASSETS = os.path.join(CACHE, "assets")
FILES = ("webassets/packed_libs.js", "webassets/packed_libs.css", "webassets/packed_core.css",
         "vendor/font-awesome-6.5.1/webfonts/fa-solid-900.woff2", "vendor/font-awesome-6.5.1/webfonts/fa-regular-400.woff2",
         "vendor/font-awesome-3.2.1/fonts/fontawesome-webfont.woff")
POSTS = []
BASE = {}
JOB_STATES = {}


def fetch(url, key_file):
    """Copy what the preview needs from a running OctoPrint (read-only requests)."""
    key = open(os.path.expanduser(key_file)).read().strip()
    for name in FILES:
        path = os.path.join(ASSETS, "static", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with urllib.request.urlopen(url.rstrip("/") + "/static/" + name, timeout=60) as resp:
            open(path, "wb").write(resp.read())
    req = urllib.request.Request(url.rstrip("/") + "/api/plugin/laserheightprobe", headers={"X-Api-Key": key})
    with urllib.request.urlopen(req, timeout=30) as resp:
        open(os.path.join(CACHE, "status.json"), "wb").write(resp.read())
    print("fetched %d files and the status into %s" % (len(FILES), CACHE))

SHELL = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OctoBurn preview</title>
<link rel="stylesheet" href="/static/webassets/packed_libs.css">
<link rel="stylesheet" href="/static/webassets/packed_core.css">
<link rel="stylesheet" href="/plugin/laserheightprobe/static/css/laserheightprobe.css?%(bust)s">
<style>body { padding: 20px 0 60px; } .preview-wrap { max-width: %(width)s; margin: 0 auto; padding: 0 12px; }</style>
</head><body>
<div class="preview-wrap"><div class="tabbable"><div class="tab-content">
<div id="tab_plugin_laserheightprobe" class="tab-pane active">%(tab)s</div>
</div></div></div>
<div id="control" class="tab-pane" style="display:none"><div class="jog-panel"></div>%(control)s</div>
<script src="/static/webassets/packed_libs.js"></script>
<script>
window.OCTOPRINT_VIEWMODELS = [];
window.PREVIEW_POSTS = [];
window.OctoPrint = {
  simpleApiGet: function (p) { return $.getJSON("/api/plugin/" + p + location.search); },
  simpleApiCommand: function (p, cmd, data) {
    window.PREVIEW_POSTS.push($.extend({command: cmd}, data));
    return $.ajax({url: "/api/plugin/" + p + location.search, type: "POST", contentType: "application/json",
                   dataType: "json", data: JSON.stringify($.extend({command: cmd}, data))});
  }
};
</script>
<script src="/plugin/laserheightprobe/static/js/laserheightprobe.js?%(bust)s"></script>
<script>
$(function () {
  var def = OCTOPRINT_VIEWMODELS[0];
  var login = {hasPermission: function () { return true; }, isUser: ko.observable(true)};
  var access = {permissions: {PLUGIN_LASERHEIGHTPROBE_PROBE: 1, PLUGIN_LASERHEIGHTPROBE_VIEW: 1}};
  var printer = {isOperational: ko.observable(true), isPrinting: ko.observable(false), isPaused: ko.observable(false)};
  var vm = window.vm = new def.construct([login, access, printer]);
  if (vm.onBeforeBinding) vm.onBeforeBinding();
  try { ko.applyBindings(vm, document.getElementById("laserheightprobe_tab")); }
  catch (e) { console.error("BINDING FAILED: " + e.message); document.title = "BINDING FAILED"; }
  var want = new URLSearchParams(location.search).get("tab");
  window.setTimeout(function () { if (want && vm.uiSelect) vm.uiSelect(want); document.body.setAttribute("data-ready", "1"); }, 600);
});
</script>
</body></html>"""



def job_states():
    """The queue's states for the scenarios: the real runner over the real mug job (tests/data)."""
    pkg = types.ModuleType("lhp_pkg")
    pkg.__path__ = [PLUGIN]
    sys.modules.setdefault("lhp_pkg", pkg)
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    import test_jobrunner as T
    from lhp_pkg.jobrunner import JobRunner
    rows = T._real("mug2")
    out = {}

    def fresh():
        w = T.World()
        r = JobRunner(w, clock=w.clock, wall=w.wall, sleep=w.sleep)
        w.runner = r
        by = {}
        for row in rows: by.setdefault(row["plan"], []).append(row)
        for name, rs in by.items():
            p = T._as_plan(rs); p["name"] = name; p["folder"] = "/Users/studio/laser/mug/job"
            r.add_plan(p)
        real = dict((row["file"][:-6], row["burned"]) for row in rows)
        def entry(band, fraction=1.0, alarm=False):
            src = real[(w.burn_other or band)["id"]]
            return dict(src, id="x", time=w.wall() - src["duration_s"], end=w.wall(), alarm=alarm)
        w._entry = entry
        w.wall0 = time.time() - 3 * 3600 - w.t          # so the preview's clock times look current
        return w, r

    def snap(r, safe):
        st = json.loads(json.dumps(r.status()))
        st["safe_to_open"] = safe
        st["lightburn"] = "192.0.2.150"
        return st

    # ready
    w, r = fresh(); out["ready"] = snap(r, True)
    # burning (band fM2_13 two minutes in)
    w, r = fresh(); r.ready_to_work()
    real_sleep = w.sleep
    def sleep(s):
        real_sleep(s)
        if r.current == "fM2_13" and r.phase == "burning" and w.wall() - (r.band_started or w.wall()) > 120 and "burning" not in out:
            out["burning"] = snap(r, False)
        if r.current == "bM2_21" and r.phase == "burning" and not r.hold_requested:
            r.hold()
            out["holding"] = snap(r, False)
    r.sleep = sleep
    r.schedule(hold_at=w.wall() + 6 * 3600)
    r.ready_to_work()
    r.work()
    out["held"] = snap(r, True)
    # waiting
    r.sleep = real_sleep
    r.schedule(start_at=w.wall() + 7.6 * 3600, hold_at=w.wall() + 8.85 * 3600)
    r.ready_to_work()
    out["waiting"] = snap(r, True)
    w.t += r.start_at - w.wall() + 1
    r.work()
    out["held2"] = snap(r, True)
    # needs you: the next band burns the previous band's place
    real_lb = w.lightburn
    def lb(command, timeout):
        if command == "START":
            w.burn_other = [b for b in r.bands if b["state"] == "done"][-1]
        return real_lb(command, timeout)
    w.lightburn = lb
    r.schedule(hold_at=None); r.ready_to_work(); r.work()
    out["needs"] = snap(r, True)
    w.lightburn = real_lb; w.burn_other = None
    bad = [b for b in r.bands if b["state"] == "failed"][0]["id"]
    r.set_band(bad, "accept")
    # a box on LightBurn's screen
    w.status_reply = "!"
    r.ready_to_work(); r.work()
    out["box"] = snap(r, True)
    w.status_reply = None
    r.ready_to_work(); r.work()
    out["finished"] = snap(r, True)
    return out

def _job(st, name, armed=False):
    st["job"] = copy.deepcopy(JOB_STATES[name])
    st["error"] = None
    b = st["bridge"]
    b["client"] = "192.0.2.150"
    if armed:
        b.update(state="Run", mode="rotary", laser_seconds_left=612,
                 describe="rotary: diameter 78.90 mm, body Y112.0 to Y284.0, top Z140.900, 2W IR focus +73.95, LightBurn X0 = Y109.00")
        for c in st.get("ready") or []:
            pass
    return st


def idle(st):
    st["job"] = dict(state="empty", reason="", working=False, dry_run=False, plans=[], bands=[], current=None, last=None,
                     report=dict(total=0, done=0, pending=0, open=[], skipped=0, beam_seconds=0, energy_j=0, burn_mm=0,
                                 plan_mm=0, notes=[], joins=[], sessions=[]),
                     remaining_seconds=0, eta=None, hold_at=None, start_at=None, hold_requested=False, events=[],
                     safe_to_open=True, lightburn="192.0.2.150")
    st["error"] = None
    return st


def parked(st):
    st = idle(st)
    d = st["detected"]
    d["security"] = dict(state=4, roll=-89, pitch=2, temp=24)
    d["will_fire"], d["on_head"] = False, False
    d["problem"] = "the 2W IR is plugged in but not on the head: it is lying on its side (roll -89, pitch 2). Fit it to the head"
    return st


def stale(st):
    st = idle(st)
    st["rotary"]["complete"] = False
    st["rotary"]["stale"] = dict(reason="X homed again since the measurement (it is in that home's X frame; a housing check that finds the housing where it was clears this)", time=time.time())
    st["_library"] = [dict(name="Contigo West Loop (mug 1)", saved=time.time() - 86400, note="true profile from 147 touches", diameter=78.897, measured=time.time() - 90000, body_length=172.0, profile=True, runout=1.1),
                      dict(name="Moon Drop bottle", saved=time.time() - 5 * 86400, note="", diameter=73.2, measured=None, body_length=141.5, profile=True, runout=0.4)]
    return st


def hang(st):
    st = _job(st, "held")
    st["job"].update(state="needs_you", reason="the printer's power was cut at 13:20 on 25 Nov after its firmware hung mid-burn: "
                     "the rotary was at B-127.820. After power-on send a plain G28, then G92 B-127.820. Nothing burns until the "
                     "rotary's angle is put back and you say so (\"The angle is restored\")",
                     hang=dict(wall=time.time() - 600, last_b=-127.82, last_line="G1 X166.2 Y140.1 B-127.820 S255 F1000", silent_s=9.1))
    return st


SCENARIOS = dict(idle=idle, parked=parked, stale=stale, hang=hang,
                 ready=lambda st: _job(st, "ready"), burning=lambda st: _job(st, "burning", armed=True),
                 holding=lambda st: _job(st, "holding", armed=True), held=lambda st: _job(st, "held"),
                 waiting=lambda st: _job(st, "waiting"), needs=lambda st: _job(st, "needs"),
                 box=lambda st: _job(st, "box"), finished=lambda st: _job(st, "finished"))


def scenario(name):
    base = copy.deepcopy(BASE)
    fn = SCENARIOS.get(name or "idle")
    return fn(base) if fn else base


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/":
            tab = open(os.path.join(PLUGIN, "templates", "laserheightprobe_tab.jinja2")).read()
            control = open(os.path.join(PLUGIN, "templates", "laserheightprobe_control.jinja2")).read()
            page = SHELL % dict(tab=tab, control=control, bust=str(os.path.getmtime(os.path.join(PLUGIN, "static", "js", "laserheightprobe.js"))),
                                width=(q.get("w") or ["860px"])[0])
            return self._send(200, page, "text/html; charset=utf-8")
        if url.path == "/phone":
            inner = "/?" + url.query
            page = ("<!doctype html><html><body style='margin:0;background:#888;display:flex;gap:24px;padding:16px'>"
                    "<iframe src='%s' style='width:390px;height:844px;border:0;background:#fff'></iframe>"
                    "<iframe src='%s#lower' style='width:390px;height:844px;border:0;background:#fff' onload=\"var f=this;setTimeout(function(){f.contentWindow.scrollTo(0, 760)}, 1200)\"></iframe>"
                    "<iframe src='%s#lowest' style='width:390px;height:844px;border:0;background:#fff' onload=\"var f=this;setTimeout(function(){f.contentWindow.scrollTo(0, 1520)}, 1200)\"></iframe>"
                    "</body></html>") % (inner, inner, inner)
            return self._send(200, page, "text/html; charset=utf-8")
        if url.path.startswith("/api/plugin/"):
            return self._send(200, json.dumps(scenario((q.get("s") or [None])[0])), "application/json")
        if url.path == "/posts":
            return self._send(200, json.dumps(POSTS), "application/json")
        if url.path.startswith("/plugin/laserheightprobe/static/"):
            path = os.path.join(PLUGIN, "static", url.path[len("/plugin/laserheightprobe/static/"):])
        elif url.path.startswith("/static/"):
            path = os.path.join(ASSETS, url.path.lstrip("/"))
        else:
            return self._send(404, "not found", "text/plain")
        path = os.path.realpath(path)
        if not (path.startswith(os.path.realpath(PLUGIN)) or path.startswith(os.path.realpath(ASSETS))) or not os.path.isfile(path):
            return self._send(404, "not found", "text/plain")
        ctype = {"css": "text/css", "js": "application/javascript", "png": "image/png", "jpg": "image/jpeg",
                 "woff2": "font/woff2", "woff": "font/woff", "mp4": "video/mp4", "svg": "image/svg+xml"}.get(path.rsplit(".", 1)[-1], "application/octet-stream")
        return self._send(200, open(path, "rb").read(), ctype)

    def do_POST(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            POSTS.append(json.loads(body or b"{}"))
        except ValueError:
            pass
        st = scenario((q.get("s") or [None])[0])
        cmd = (POSTS[-1] if POSTS else {}).get("command", "")
        out = dict(ok=True)
        if cmd.startswith("job_"):
            out["job"] = st.get("job")
        if cmd == "rotary_library":
            out["library"] = st.get("_library", [])
        if cmd == "detect":
            out["detected"] = st.get("detected")
        return self._send(200, json.dumps(out), "application/json")



def main(argv=None):
    parser = argparse.ArgumentParser(description="A local preview of the OctoBurn tab.")
    parser.add_argument("--fetch", metavar="URL", help="copy OctoPrint's static files and the plugin's status from a running OctoPrint, then stop")
    parser.add_argument("--key-file", help="a file holding the OctoPrint API key (for --fetch)")
    parser.add_argument("--port", type=int, default=8791)
    args = parser.parse_args(argv)
    if args.fetch:
        if not args.key_file:
            parser.error("--fetch needs --key-file")
        fetch(args.fetch, args.key_file)
        return 0
    status = os.path.join(CACHE, "status.json")
    if not os.path.exists(status):
        print("no cached status: run with --fetch URL --key-file FILE once")
        return 2
    BASE.update(json.loads(open(status).read(), strict=False))
    JOB_STATES.update(job_states())
    print("OctoBurn preview on http://127.0.0.1:%d/?s=burning&tab=job  (scenarios: %s)" % (args.port, ", ".join(sorted(SCENARIOS))))
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    sys.exit(main())
