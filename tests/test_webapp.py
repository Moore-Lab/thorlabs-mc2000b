"""webapp.py: every endpoint and HTTP code of the contract, on the simulator only.

The port finder and the serial transport are replaced in sys.modules for every
test here (autouse), so nothing in this file can open a real port, whatever a
test asks to connect to. The simulator runs on a ManualClock: deaf windows and
spin-ups cost no wall time.
"""

import os
import re
import sys
import types

import pytest
from fastapi.testclient import TestClient

from mc2000b.controller import STATE_KEYS, Chopper
from mc2000b.errors import (ChopperError, ChopperTimeout, CommandError, NotAllowed,
                            NotInStandby, ProtocolError, TransportError)
from mc2000b.sim import ManualClock, SimMC2000B, SimTransport
from mc2000b.webapp import MAX_WAIT_LOCK_S, create_app

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "mc2000b", "static")


class FakePort(SimTransport):
    backend = "fake"


class Usb:
    """What the port finder and the transport see: simulated choppers only."""

    def __init__(self):
        self.devices = {}
        self.opened = []

    def plug(self, port):
        self.devices[port] = SimMC2000B(clock=ManualClock())
        return self.devices[port]

    def find_choppers(self):
        return [{"port": p, "serial": "1904305195-05", "description": "MC2000 Optical Chopper",
                 "vid": 1027, "pid": 24577} for p in sorted(self.devices)]

    def open_transport(self, port, *, baudrate=115200):
        self.opened.append(port)
        if port not in self.devices:
            raise TransportError(f"{port} does not exist (is the chopper plugged in and powered?)")
        return FakePort(self.devices[port], name=port)


@pytest.fixture(autouse=True)
def usb(monkeypatch):
    fake = Usb()
    monkeypatch.setitem(sys.modules, "mc2000b.ports",
                        types.SimpleNamespace(find_choppers=fake.find_choppers))
    monkeypatch.setitem(sys.modules, "mc2000b.transport",
                        types.SimpleNamespace(open_transport=fake.open_transport))
    return fake


class Source:
    """A fake reference hook: what the parent DAQ wires to EXT REF IN."""

    label = "Fake generator CH2"

    def __init__(self, frequency=None, on=False):
        self.frequency, self.on = frequency, on
        self.calls = []
        self.refuse = None

    def external(self):
        # A 0-5 V TTL square wave while on: inside the input's rating.
        return {"frequency": self.frequency if self.on else 0,
                "high_v": 5.0 if self.on else 0.0, "low_v": 0.0}

    def state(self):
        return {"available": True, "on": self.on, "frequency": self.frequency, "error": "",
                "note": "fake"}

    def set(self, *, frequency=None, on=None):
        self.calls.append({"frequency": frequency, "on": on})
        if self.refuse is not None:
            raise self.refuse
        if frequency is not None:
            self.frequency = frequency
        if on is not None:
            self.on = on
        return self.state()


def _sim_chopper(source=None):
    sim = SimMC2000B(clock=ManualClock(), external=source.external if source else None)
    return Chopper(sim=sim), sim


@pytest.fixture
def rig():
    """A connected simulated chopper behind the app, no reference wired."""
    chopper, sim = _sim_chopper()
    with TestClient(create_app(chopper)) as client:
        yield client, chopper, sim
    assert sim.forbidden == []


@pytest.fixture
def wired():
    """The same with a fake reference source on EXT REF IN."""
    source = Source()
    chopper, sim = _sim_chopper(source)
    with TestClient(create_app(chopper, reference=source)) as client:
        yield client, chopper, sim, source
    assert sim.forbidden == []
    assert sim.input_faults == []


def _ok(r):
    assert r.status_code == 200, r.text
    return r.json()


def _refused(r, code, *words):
    assert r.status_code == code, r.text
    detail = r.json()["detail"]
    assert isinstance(detail, str) and detail
    assert "Traceback" not in detail
    for word in words:
        assert word in detail, detail
    return detail


# -- the page ------------------------------------------------------------------------
def test_page_is_served_uncached(rig):
    client, _, _ = rig
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"
    assert "text/html" in r.headers["content-type"]


def _assets():
    html = open(os.path.join(STATIC, "index.html"), encoding="utf-8").read()
    refs = re.findall(r'(?:src|href)="([^"]+)"', html)
    return html, [ref for ref in refs if not ref.startswith("data:")]


def test_every_asset_the_page_references_resolves(rig):
    client, _, _ = rig
    _, refs = _assets()
    assert sorted(refs) == ["static/chopper.css", "static/chopper.js"]
    for ref in refs:
        r = client.get("/" + ref)
        assert r.status_code == 200, ref
        assert r.headers["cache-control"] == "no-cache"
    assert "css" in client.get("/static/chopper.css").headers["content-type"]
    assert "javascript" in client.get("/static/chopper.js").headers["content-type"]


def test_static_refuses_what_is_not_an_asset(rig):
    client, _, _ = rig
    _refused(client.get("/static/nope.js"), 404, "nope.js")
    # basename() is the traversal guard: ../webapp.py is not served from above.
    assert client.get("/static/..%2Fwebapp.py").status_code == 404
    assert client.get("/static/%2E%2E%2Fwebapp.py").status_code == 404


def test_no_external_urls_anywhere_on_the_page():
    for name in ("index.html", "chopper.js", "chopper.css"):
        text = open(os.path.join(STATIC, name), encoding="utf-8").read()
        assert not re.search(r"https?://", text), name
        assert not re.search(r'(?:src|href)\s*=\s*["\']//', text), name
        assert not re.search(r"@import\s+(?:url|['\"])", text), name
        assert not re.search(r"url\(\s*['\"]?(?!data:)", text), name


def test_every_element_the_script_names_is_on_the_page():
    html, _ = _assets()
    js = open(os.path.join(STATIC, "chopper.js"), encoding="utf-8").read()
    ids = set(re.findall(r'id="([^"]+)"', html))
    named = set(re.findall(r'\$\("([^"]+)"\)', js))
    named |= set(re.findall(r'"(s-[a-z]+)"', js))
    assert named, "the script names no elements?"
    assert named - ids == set()


def test_the_page_has_no_native_dialogs():
    js = open(os.path.join(STATIC, "chopper.js"), encoding="utf-8").read()
    assert not re.search(r"\b(?:confirm|alert|prompt)\s*\(", js)


def test_the_api_base_comes_from_the_location():
    js = open(os.path.join(STATIC, "chopper.js"), encoding="utf-8").read()
    assert 'location.pathname.replace(/\\/+$/, "")' in js
    assert re.search(r'fetch\(API \+ path', js)
    assert not re.search(r'fetch\(\s*["\']/', js)


def test_mounted_under_a_prefix(rig):
    from fastapi import FastAPI
    _, chopper, _ = rig
    parent = FastAPI()
    parent.mount("/chopper", create_app(chopper, manage_lifecycle=False))
    client = TestClient(parent)
    assert client.get("/chopper/").status_code == 200
    assert client.get("/chopper/static/chopper.js").status_code == 200
    assert _ok(client.get("/chopper/api/state"))["connected"] is True


# -- lifecycle and state --------------------------------------------------------------
def test_state_is_exactly_STATE(rig):
    client, _, _ = rig
    st = _ok(client.get("/api/state"))
    assert set(st) == set(STATE_KEYS)
    assert st["connected"] is True and st["simulated"] is True
    assert st["idn"].endswith("SIMULATED")
    assert st["blade"]["model"] == "MC1F10HP"
    assert st["frequency"] == 258 and st["reference"]["name"] == "INT-INNER"
    assert set(st["chop_hz"]) == {"inner", "outer"}


def test_without_its_lifespan_the_app_opens_nothing():
    chopper, _ = _sim_chopper()
    client = TestClient(create_app(chopper, manage_lifecycle=False))
    st = _ok(client.get("/api/state"))
    assert st["connected"] is False and st["error"]
    assert set(st) == set(STATE_KEYS)
    assert all(st[k] is None for k in ("running", "locked", "blade", "frequency", "refout_hz"))


def test_the_lifespan_connects_and_closes():
    chopper, _ = _sim_chopper()
    with TestClient(create_app(chopper)) as client:
        assert _ok(client.get("/api/state"))["connected"] is True
    assert chopper.connected is False


@pytest.mark.parametrize("method,path,body", [
    ("post", "/api/start", {}),
    ("post", "/api/stop", {}),
    ("post", "/api/settings", {"frequency": 300}),
    ("post", "/api/blade", {"blade": 6, "confirm": True}),
])
def test_actions_while_not_connected_are_503(method, path, body):
    chopper, _ = _sim_chopper()
    client = TestClient(create_app(chopper, manage_lifecycle=False))
    _refused(client.post(path, json=body), 503, "not connected")


def test_a_missing_chopper_is_a_readable_state_not_a_traceback():
    chopper = Chopper("auto")             # the fake USB has nothing plugged in
    with TestClient(create_app(chopper)) as client:
        st = _ok(client.get("/api/state"))
        assert st["connected"] is False
        assert "no MC2000B found" in st["error"]
        _refused(client.post("/api/start", json={}), 503)


# -- devices and connect --------------------------------------------------------------
def test_devices_lists_the_usb_choppers_then_the_simulator(rig, usb):
    client, _, _ = rig
    usb.plug("COM9")
    d = _ok(client.get("/api/devices"))
    assert [x["port"] for x in d["devices"]] == ["COM9", "sim"]
    assert d["devices"][0]["description"] == "MC2000 Optical Chopper"
    assert d["devices"][-1]["sim"] is True
    assert d["reason"] == ""
    assert usb.opened == []               # listing opens nothing


def test_devices_with_none_on_usb_says_why(rig):
    client, _, _ = rig
    d = _ok(client.get("/api/devices"))
    assert [x["port"] for x in d["devices"]] == ["sim"]
    assert "no MC2000B found" in d["reason"]


def test_devices_when_the_finder_breaks(rig, monkeypatch):
    client, _, _ = rig

    def broken():
        raise OSError("SetupAPI went away")
    monkeypatch.setitem(sys.modules, "mc2000b.ports", types.SimpleNamespace(find_choppers=broken))
    d = _ok(client.get("/api/devices"))
    assert [x["port"] for x in d["devices"]] == ["sim"]
    assert "SetupAPI went away" in d["reason"]


def test_connect_switches_ports_only_from_disconnected(rig, usb):
    client, chopper, _ = rig
    usb.plug("COM9")
    # Switching would drop the working link first: the page has to say so.
    _refused(client.post("/api/connect", json={"port": "COM9"}), 409, "disconnect first")
    assert chopper.connected and chopper.simulated and usb.opened == []
    _ok(client.post("/api/connect", json={"port": "sim"}))       # the one it has: fine
    _ok(client.post("/api/disconnect", json={}))
    st = _ok(client.post("/api/connect", json={"port": "COM9"}))
    assert st["connected"] is True and st["port"] == "COM9" and st["simulated"] is False
    assert usb.opened == ["COM9"]
    _ok(client.post("/api/disconnect", json={}))
    st = _ok(client.post("/api/connect", json={"port": "sim"}))
    assert st["simulated"] is True


def test_connect_opens_only_a_port_that_is_an_mc2000b_on_usb(rig, usb):
    # The connect probes whatever answers on the port: never one that is not a
    # chopper by its USB descriptor.
    client, chopper, _ = rig
    _ok(client.post("/api/disconnect", json={}))
    _refused(client.post("/api/connect", json={"port": "COM42"}), 422,
             "COM42 is not an MC2000B on USB")
    assert usb.opened == [] and not chopper.connected


def test_connect_to_the_configured_port_that_is_not_there_is_503(usb):
    chopper = Chopper("COM42")
    with TestClient(create_app(chopper)) as client:
        _refused(client.post("/api/connect", json={"port": "COM42"}), 503,
                 "COM42 does not exist")
        st = _ok(client.get("/api/state"))
        assert st["connected"] is False and "COM42" in st["error"]


def test_connect_without_a_body_reconnects(rig):
    client, _, _ = rig
    _ok(client.post("/api/disconnect", json={}))
    assert _ok(client.post("/api/connect", json={}))["connected"] is True


@pytest.mark.parametrize("body", [{"port": 9}, {"port": ["COM9"]}, [1, 2]])
def test_connect_rejects_a_malformed_port(rig, body):
    client, _, _ = rig
    _refused(client.post("/api/connect", json=body), 422)


def test_disconnect(rig):
    client, chopper, _ = rig
    st = _ok(client.post("/api/disconnect", json={}))
    assert st["connected"] is False and st["error"] == "disconnected"
    assert chopper.connected is False
    assert _ok(client.post("/api/disconnect", json={}))["connected"] is False


# -- start and stop -------------------------------------------------------------------
def test_start_waits_for_the_lock_and_stop_stops(rig):
    client, _, sim = rig
    st = _ok(client.post("/api/start", json={"wait_lock": 10}))
    assert st["running"] is True and st["locked"] is True
    assert st["refout_hz"] == 258.0
    assert "enable=1" in sim.lines
    st = _ok(client.post("/api/stop", json={}))
    assert st["running"] is False and st["locked"] is False
    assert [line for line in sim.lines if line.startswith("enable=")] == ["enable=1", "enable=0"]


def test_nudge_pulses_the_motor_and_leaves_it_stopped(rig):
    """A stopped blade sits where it coasted to, which may be across the beam.

    There is no position command in this firmware, so the route runs the motor
    for a moment. It must always come back stopped.
    """
    client, _, sim = rig
    sim.lines.clear()
    st = _ok(client.post("/api/nudge", json={}))
    assert st["running"] is False
    assert [line for line in sim.lines if line.startswith("enable=")] == \
        ["enable=1", "enable=0"]


def test_nudge_bounds_and_refusal_while_running(rig):
    client, _, _ = rig
    # Below the deaf window the stop would be truncated and the blade left on.
    assert client.post("/api/nudge", json={"seconds": 0.01}).status_code == 422
    assert client.post("/api/nudge", json={"seconds": 99}).status_code == 422
    _ok(client.post("/api/start", json={}))
    r = client.post("/api/nudge", json={})
    assert r.status_code >= 400 and "running" in r.json()["detail"]
    # The refusal must not have stopped the blade it refused to nudge.
    assert client.get("/api/state").json()["running"] is True
    _ok(client.post("/api/stop", json={}))


def test_start_without_waiting(rig):
    client, _, _ = rig
    st = _ok(client.post("/api/start", json={}))
    assert st["running"] is True and st["locked"] is False


@pytest.mark.parametrize("wait", ["soon", True, -1, MAX_WAIT_LOCK_S + 1, "nan", [1]])
def test_start_rejects_a_bad_wait(rig, wait):
    client, _, sim = rig
    _refused(client.post("/api/start", json={"wait_lock": wait}), 422, "wait_lock")
    assert "enable=1" not in sim.lines


# -- settings -------------------------------------------------------------------------
def test_settings_apply_and_read_back(rig):
    client, _, sim = rig
    st = _ok(client.post("/api/settings", json={"frequency": 300, "phase": 45, "intensity": 7}))
    assert (st["frequency"], st["phase"], st["intensity"]) == (300, 45, 7)
    assert sim.settings["freq"] == 300 and sim.settings["phase"] == 45
    st = _ok(client.post("/api/settings", json={"reference": "EXT-INNER", "output": "TARGET",
                                                "nharmonic": 2, "dharmonic": 3}))
    assert st["reference"]["name"] == "EXT-INNER" and st["reference"]["external"] is True
    assert st["output"]["name"] == "TARGET"
    assert st["freq_range"] == [30.0, 1500.0]          # 20-1000 Hz x D/N = 3/2


def test_settings_by_code(rig):
    client, _, _ = rig
    st = _ok(client.post("/api/settings", json={"reference": 0, "output": 1}))
    assert st["reference"]["name"] == "INT-OUTER" and st["output"]["name"] == "OUTER"


def test_an_empty_settings_body_changes_nothing(rig):
    client, _, sim = rig
    before = len(sim.lines)
    st = _ok(client.post("/api/settings", json={}))
    assert st["frequency"] == 258
    assert not [line for line in list(sim.lines)[before:] if "=" in line]


@pytest.mark.parametrize("body,words", [
    ({"frequency": 258.5}, ("whole number",)),
    ({"frequency": "abc"}, ("whole number",)),
    ({"frequency": 5}, ("outside",)),
    ({"frequency": 1001}, ("outside",)),
    ({"phase": 361}, ("outside",)),
    ({"nharmonic": 0}, ("outside",)),
    ({"dharmonic": 16}, ("outside",)),
    ({"intensity": 11}, ("outside",)),
    ({"reference": "EXT-MIDDLE"}, ("EXT-MIDDLE",)),
    ({"output": 3}, ("REF OUT",)),
    ({"oncycle": 20}, ("MC1F10A",)),
    ({"frequency": True}, ("whole number",)),
    ({"speed": 3}, ("speed",)),
    ({"blade": 1}, ("/api/blade",)),
    ({"frequency": 300, "restart": "yes"}, ("restart",)),
])
def test_settings_refuse_invalid_values_with_422(rig, body, words):
    client, _, sim = rig
    before = len(sim.lines)
    _refused(client.post("/api/settings", json=body), 422, *words)
    assert not [line for line in list(sim.lines)[before:] if "=" in line]


def test_settings_body_must_be_an_object(rig):
    client, _, _ = rig
    _refused(client.post("/api/settings", json=[300]), 422, "JSON object")


def test_standby_only_settings_while_running_are_409(rig):
    client, _, sim = rig
    _ok(client.post("/api/start", json={"wait_lock": 10}))
    _refused(client.post("/api/settings", json={"reference": "EXT-INNER"}), 409,
             "the blade is running", "reference")
    assert sim.settings["ref"] == 1
    # Frequency and phase change in run mode.
    st = _ok(client.post("/api/settings", json={"frequency": 300, "phase": 10}))
    assert st["frequency"] == 300 and st["running"] is True


def test_restart_stops_changes_and_starts_again(rig):
    client, _, sim = rig
    _ok(client.post("/api/start", json={"wait_lock": 10}))
    st = _ok(client.post("/api/settings", json={"output": "OUTER", "restart": True}))
    assert st["output"]["name"] == "OUTER" and st["running"] is True
    assert any("stopped the blade" in n for n in st["notes"])
    enables = [line for line in sim.lines if line.startswith("enable=")]
    assert enables == ["enable=1", "enable=0", "enable=1"]


@pytest.mark.parametrize("exc,code", [
    (NotInStandby("the blade is running and reference change only in standby"), 409),
    (NotAllowed("the blade is running, but this is a plain NotAllowed"), 422),
    (NotAllowed("phase 400 is outside 0-360"), 422),
    (CommandError("the chopper refused freq=5: CMD_ARG_RANGE_ERR", code="CMD_ARG_RANGE_ERR",
                  command="freq=5"), 422),
    (ValueError("bad value"), 422),
    (TransportError("COM9 is in use by another program"), 503),
    (ChopperTimeout("no reply to 'freq?'"), 503),
    (ProtocolError("sent 'freq?' but the chopper ran 'fr'", sent="freq?", echo="fr"), 503),
    (ChopperError("something else"), 503),
    (RuntimeError("a bug"), 503),
])
def test_every_failure_maps_to_its_code_never_500(rig, monkeypatch, exc, code):
    client, chopper, _ = rig

    def fail(*args, **kwargs):
        raise exc
    for name in ("apply", "start", "stop", "set_blade"):
        monkeypatch.setattr(chopper, name, fail)
    detail = _refused(client.post("/api/settings", json={"phase": 1}), code)
    assert str(exc) in detail
    _refused(client.post("/api/start", json={}), code)
    _refused(client.post("/api/stop", json={}), code)
    _refused(client.post("/api/blade", json={"blade": 6, "confirm": True}), code)


def test_a_lost_link_mid_action_is_503_and_disconnects(rig, monkeypatch):
    client, chopper, sim = rig
    transport = chopper._driver._transport
    monkeypatch.setattr(transport, "write", lambda data: (_ for _ in ()).throw(
        TransportError("COM9: the chopper stopped answering (unplugged?)")))
    _refused(client.post("/api/settings", json={"phase": 5}), 503, "stopped answering")
    st = _ok(client.get("/api/state"))
    assert st["connected"] is False and "lost the chopper" in st["error"]


# -- the blade ------------------------------------------------------------------------
def test_blades_lists_every_blade(rig):
    client, _, _ = rig
    blades = _ok(client.get("/api/blades"))["blades"]
    assert [b["index"] for b in blades] == list(range(15))
    assert blades[6]["model"] == "MC1F10HP"
    assert blades[6]["rings"]["inner"] == {"slots": 10, "range": [20.0, 1000.0]}


@pytest.mark.parametrize("body", [{"blade": 1}, {"blade": 1, "confirm": False},
                                  {"blade": 1, "confirm": "yes"}, {"blade": 1, "confirm": 1}])
def test_blade_needs_an_explicit_confirmation(rig, body):
    client, _, sim = rig
    _refused(client.post("/api/blade", json=body), 422, "confirm")
    assert sim.settings["blade"] == 6


@pytest.mark.parametrize("which", [None, True, 2.5, [6]])
def test_blade_rejects_a_malformed_blade(rig, which):
    client, _, _ = rig
    _refused(client.post("/api/blade", json={"blade": which, "confirm": True}), 422, "blade")


@pytest.mark.parametrize("which", [99, "MC9Z99"])
def test_blade_rejects_an_unknown_blade(rig, which):
    client, _, sim = rig
    _refused(client.post("/api/blade", json={"blade": which, "confirm": True}), 422)
    assert sim.settings["blade"] == 6


def test_blade_changes_in_standby_by_index_or_model(rig):
    client, _, sim = rig
    st = _ok(client.post("/api/blade", json={"blade": "MC1F10", "confirm": True}))
    assert st["blade"]["model"] == "MC1F10" and set(st["chop_hz"]) == {"single"}
    st = _ok(client.post("/api/blade", json={"blade": 6, "confirm": True}))
    assert st["blade"]["model"] == "MC1F10HP" and sim.settings["blade"] == 6


def test_blade_while_running_is_409(rig):
    client, _, sim = rig
    _ok(client.post("/api/start", json={"wait_lock": 10}))
    _refused(client.post("/api/blade", json={"blade": 1, "confirm": True}), 409, "standby")
    assert sim.settings["blade"] == 6


# -- the external reference -----------------------------------------------------------
def test_no_reference_wired_is_404(rig):
    client, _, _ = rig
    _refused(client.get("/api/reference"), 404, "no external reference source is wired")
    _refused(client.post("/api/reference", json={"on": True}), 404,
             "no external reference source is wired")


def test_reference_state_carries_its_label(wired):
    client, _, _, source = wired
    ref = _ok(client.get("/api/reference"))
    assert ref["label"] == "Fake generator CH2"
    assert ref["available"] is True and ref["on"] is False and ref["note"] == "fake"
    assert source.calls == []


def test_reference_set_is_passed_through(wired):
    client, _, _, source = wired
    ref = _ok(client.post("/api/reference", json={"frequency": 258, "on": True}))
    assert ref["frequency"] == 258 and ref["on"] is True
    assert source.calls == [{"frequency": 258.0, "on": True}]
    _ok(client.post("/api/reference", json={"on": False}))
    assert source.calls[-1] == {"frequency": None, "on": False}


@pytest.mark.parametrize("body,words", [
    ({}, ("frequency",)),
    ({"frequency": "fast"}, ("frequency",)),
    ({"frequency": 0}, ("above 0",)),
    ({"frequency": -5}, ("above 0",)),
    ({"frequency": True}, ("frequency",)),
    ({"on": "yes"}, ("on",)),
    ({"on": 1}, ("on",)),
])
def test_reference_rejects_malformed_requests(wired, body, words):
    client, _, _, source = wired
    _refused(client.post("/api/reference", json=body), 422, *words)
    assert source.calls == []


def test_a_reference_that_refuses_with_ValueError_is_422(wired):
    client, _, _, source = wired
    source.refuse = ValueError("CH2 is reserved for the chopper: 0-5 V only")
    _refused(client.post("/api/reference", json={"frequency": 300}), 422, "reserved")
    assert source.calls == [{"frequency": 300.0, "on": None}]


@pytest.mark.parametrize("exc,code", [
    (NotAllowed("CH2 is held by another run"), 409),
    (TransportError("the generator is not connected"), 503),
    (RuntimeError("a bug"), 503),
])
def test_reference_refusals_map_to_their_codes(wired, exc, code):
    client, _, _, source = wired
    source.refuse = exc
    _refused(client.post("/api/reference", json={"on": True}), code, str(exc))


def test_a_reference_whose_state_breaks_is_503(wired, monkeypatch):
    client, _, _, source = wired
    monkeypatch.setattr(source, "state", lambda: (_ for _ in ()).throw(
        TransportError("the generator stopped answering")))
    _refused(client.get("/api/reference"), 503, "stopped answering")


def test_in_internal_mode_any_frequency_goes_to_the_source(wired):
    client, _, _, source = wired
    _ok(client.post("/api/reference", json={"frequency": 5}))
    assert source.calls == [{"frequency": 5.0, "on": None}]


@pytest.mark.parametrize("n,d,inside,outside", [
    (1, 1, (20, 258, 1000), (19.9, 1000.5, 5000)),
    (3, 1, (6.67, 333.3), (6.6, 334, 400)),
    (1, 4, (80, 4000), (79, 4001)),
])
def test_in_ext_mode_the_blade_range_is_enforced(wired, n, d, inside, outside):
    client, _, _, source = wired
    st = _ok(client.post("/api/settings", json={"reference": "EXT-INNER", "nharmonic": n,
                                                "dharmonic": d}))
    lo, hi = st["freq_range"]
    for f in outside:
        detail = _refused(client.post("/api/reference", json={"frequency": f}), 422,
                          "outside", f"{n}/{d}")
        assert f"{lo:g}" in detail
    assert source.calls == []
    for f in inside:
        _ok(client.post("/api/reference", json={"frequency": f}))
    assert [c["frequency"] for c in source.calls] == [float(f) for f in inside]


def test_the_exact_end_of_the_range_is_accepted(wired):
    client, _, _, _ = wired
    st = _ok(client.post("/api/settings", json={"reference": "EXT-INNER", "nharmonic": 3}))
    lo, hi = st["freq_range"]
    _ok(client.post("/api/reference", json={"frequency": lo}))
    _ok(client.post("/api/reference", json={"frequency": hi}))


def test_switching_on_at_an_unfollowable_frequency_is_422(wired):
    client, _, _, source = wired
    source.frequency = 5000.0
    _ok(client.post("/api/settings", json={"reference": "EXT-INNER"}))
    _refused(client.post("/api/reference", json={"on": True}), 422, "5000")
    assert source.calls == [] and source.on is False


def test_the_lock_sequence_the_page_runs(wired):
    """stop if needed -> reference EXT ring -> source frequency and on -> start -> lock."""
    client, _, sim, source = wired
    _ok(client.post("/api/start", json={"wait_lock": 10}))
    assert _ok(client.post("/api/stop", json={}))["running"] is False
    st = _ok(client.post("/api/settings", json={"reference": "EXT-INNER"}))
    assert st["reference"]["external"] is True
    ref = _ok(client.post("/api/reference", json={"frequency": 258, "on": True}))
    assert ref["on"] is True
    st = _ok(client.post("/api/start", json={"wait_lock": 15}))
    assert st["running"] is True and st["locked"] is True
    assert st["ext_input_hz"] == 258.0
    assert st["chop_hz"]["inner"] == 258.0 and st["chop_hz"]["outer"] == 2580.0
    # Without the reference the blade has nothing to lock to.
    _ok(client.post("/api/reference", json={"on": False}))
    sim.clock.sleep(1.0)                  # past state()'s 0.5 s cache
    st = _ok(client.get("/api/state"))
    assert st["ext_input_hz"] == 0.0
    assert any("no reference signal" in n for n in st["notes"])
    assert sim.input_faults == []


def test_the_reference_works_while_the_chopper_is_not_connected():
    source = Source(frequency=258.0)
    chopper, _ = _sim_chopper(source)
    client = TestClient(create_app(chopper, manage_lifecycle=False, reference=source))
    _ok(client.get("/api/reference"))
    _ok(client.post("/api/reference", json={"frequency": 5000}))
    assert source.calls == [{"frequency": 5000.0, "on": None}]


# -- cross-site requests ------------------------------------------------------------
@pytest.mark.parametrize("path", ["/api/start", "/api/stop", "/api/connect", "/api/disconnect",
                                  "/api/settings", "/api/blade"])
@pytest.mark.parametrize("headers, body", [
    ({"content-type": "application/x-www-form-urlencoded"}, ""),     # a posted <form>
    ({"content-type": "text/plain"}, "{}"),                          # fetch, mode "no-cors"
    ({}, None),                                                      # no body at all
    ({"content-type": "multipart/form-data; boundary=x"}, "--x--"),
])
def test_a_post_another_web_page_could_send_changes_nothing(rig, path, headers, body):
    client, chopper, sim = rig
    before = list(sim.lines)
    r = client.post(path, headers=headers, content=body)
    _refused(r, 415, "JSON only")
    assert list(sim.lines) == before and sim.settings["enable"] == 0 and chopper.connected


@pytest.mark.parametrize("headers, code", [
    ({"origin": "http://evil.example"}, 403),
    ({"origin": "http://127.0.0.1:8047"}, 403),                     # another local server
    ({"origin": "null"}, 403),
    ({"sec-fetch-site": "cross-site"}, 403),
    ({"sec-fetch-site": "same-site"}, 403),
    ({"origin": "http://testserver", "sec-fetch-site": "same-origin"}, 200),
    ({"sec-fetch-site": "none"}, 200),
])
def test_json_from_another_origin_is_refused_too(rig, headers, code):
    client, chopper, sim = rig
    r = client.post("/api/start", json={}, headers=headers)
    assert r.status_code == code, r.text
    assert sim.settings["enable"] == (1 if code == 200 else 0)


def test_reads_need_no_json(rig):
    client, _, _ = rig
    assert client.get("/api/state", headers={"origin": "http://evil.example"}).status_code == 200
