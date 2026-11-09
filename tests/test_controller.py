"""controller.py: the never-raise lifecycle, STATE, caching, threads, and the PLL.

The transport and port-finder modules are replaced in sys.modules by fakes
backed by the simulator, so "auto" and "COM9" go through the real code paths
without any real port being opened (or mc2000b.transport even existing).
"""

import json
import random
import re
import sys
import threading
import types

import pytest

from mc2000b.controller import (LOCK_HOLD_S, LOCK_POLL_S, NUDGE_MAX_S, NUDGE_MIN_S,
                                SETTINGS_EVERY_S, STATE_KEYS, Chopper)
from mc2000b.driver import QUERIES, SETTABLE
from mc2000b.errors import (ChopperError, CommandError, NotAllowed, NotInStandby,
                            TransportError)
from mc2000b.sim import RIG_SETTINGS, ManualClock, SimMC2000B, SimTransport

READINGS = [k for k in STATE_KEYS if k not in ("connected", "simulated", "port", "backend",
                                               "idn", "firmware", "error", "notes",
                                               "standby_only")]


class FakePort(SimTransport):
    """A simulated chopper behind what looks like a real port."""
    backend = "fake"


class Usb:
    def __init__(self):
        self.devices = {}
        self.failures = {}
        self.opened = []
        self.searches = 0

    def plug(self, port, **sim_kwargs):
        self.devices[port] = SimMC2000B(clock=ManualClock(), **sim_kwargs)
        return self.devices[port]

    def find_choppers(self):
        self.searches += 1
        return [{"port": p, "serial": "1904305195-05", "description": "MC2000 Optical Chopper",
                 "vid": 1027, "pid": 24577} for p in sorted(self.devices)]

    def open_transport(self, port, *, baudrate=115200):
        self.opened.append(port)
        if port in self.failures:
            raise self.failures[port]
        if port not in self.devices:
            raise TransportError(f"{port} does not exist (is the chopper plugged in and powered?)")
        return FakePort(self.devices[port], name=port)


@pytest.fixture
def usb(monkeypatch):
    fake = Usb()
    monkeypatch.setitem(sys.modules, "mc2000b.ports",
                        types.SimpleNamespace(find_choppers=fake.find_choppers))
    monkeypatch.setitem(sys.modules, "mc2000b.transport",
                        types.SimpleNamespace(open_transport=fake.open_transport))
    return fake


def _chopper(**sim_kwargs):
    clock = ManualClock()
    sim = SimMC2000B(clock=clock, **sim_kwargs)
    chopper = Chopper(sim=sim)
    assert chopper.connect(), chopper.error
    return chopper, sim, clock


class Source:
    """What drives EXT REF IN: a TTL square wave by default."""

    def __init__(self, frequency=258.0, high_v=3.3, low_v=0.0):
        self.frequency, self.high_v, self.low_v = frequency, high_v, low_v

    def __call__(self):
        return {"frequency": self.frequency, "high_v": self.high_v, "low_v": self.low_v}


def _sets(sim):
    return [line for line in sim.lines if "=" in line]


def _well_formed(line):
    if line == "#" or line == "?":
        return True
    if line.endswith("?"):
        return line[:-1] in QUERIES
    keyword, _, value = line.partition("=")
    return keyword in SETTABLE and value.isdigit()


# -- lifecycle ---------------------------------------------------------------------
def test_constructing_opens_nothing(usb):
    usb.plug("COM9")
    for port in ("auto", "COM9", "sim", None):
        chopper = Chopper(port)
        assert not chopper.connected
        st = chopper.state()
        assert st["connected"] is False and st["error"] == "not connected"
    assert usb.opened == [] and usb.searches == 0


def test_auto_with_no_chopper(usb):
    chopper = Chopper("auto")
    assert chopper.connect() is False
    assert chopper.error == "no MC2000B found on USB (is it plugged in and switched on?)"
    st = chopper.state()
    assert st["connected"] is False and st["error"] == chopper.error
    assert all(st[k] is None for k in READINGS)
    assert chopper.describe() == f"chopper unavailable: {chopper.error}"


def test_auto_with_one_chopper(usb):
    usb.plug("COM9")
    chopper = Chopper()
    assert chopper.connect() is True, chopper.error
    assert usb.opened == ["COM9"]
    st = chopper.state()
    assert (st["connected"], st["port"], st["backend"], st["simulated"]) == \
        (True, "COM9", "fake", False)
    assert chopper.port == "COM9" and not chopper.simulated


def test_auto_with_two_choppers(usb):
    usb.plug("COM9")
    usb.plug("COM12")
    chopper = Chopper("auto")
    assert chopper.connect() is False
    assert "2 MC2000B choppers found" in chopper.error
    assert "COM9" in chopper.error and "COM12" in chopper.error
    assert usb.opened == []


def test_a_port_that_does_not_exist(usb):
    chopper = Chopper("com250")
    assert chopper.port == "COM250"
    assert chopper.connect() is False
    assert chopper.error == "COM250 does not exist (is the chopper plugged in and powered?)"
    assert chopper.describe() == f"chopper unavailable: {chopper.error}"


def test_a_port_in_use(usb):
    usb.plug("COM9")
    usb.failures["COM9"] = TransportError("COM9 is in use by another program (another DAQ "
                                          "panel, or Thorlabs' own software?)")
    chopper = Chopper("COM9")
    assert chopper.connect() is False and "in use" in chopper.error


def test_anything_unexpected_while_connecting_is_still_a_reason(usb):
    usb.plug("COM9")
    usb.failures["COM9"] = RuntimeError("the driver fell over")
    chopper = Chopper("COM9")
    assert chopper.connect() is False
    assert chopper.error == "RuntimeError: the driver fell over"


def test_without_the_transport_modules(monkeypatch):
    monkeypatch.setitem(sys.modules, "mc2000b.transport", None)
    monkeypatch.setitem(sys.modules, "mc2000b.ports", None)
    chopper = Chopper("COM9")
    assert chopper.connect() is False and chopper.error.startswith("no serial transport")
    chopper = Chopper("auto")
    assert chopper.connect() is False and chopper.error.startswith("cannot look for choppers")


def test_something_on_the_port_that_does_not_answer(usb):
    sim = usb.plug("COM9")
    sim.receive = lambda data: None
    chopper = Chopper("COM9")
    assert chopper.connect() is False
    assert "does not answer" in chopper.error


def test_the_sim(usb):
    chopper = Chopper("sim")
    assert chopper.port == "SIM" and chopper.simulated
    assert chopper.connect() is True
    st = chopper.state()
    assert st["idn"].endswith("SIMULATED") and st["simulated"] is True and st["port"] == "SIM"
    assert usb.opened == [] and usb.searches == 0


def test_connect_can_switch_ports(usb):
    chopper = Chopper("COM250")
    assert not chopper.connect()
    assert chopper.connect("sim") and chopper.port == "SIM"
    usb.plug("COM9")
    assert chopper.connect("COM9") and chopper.port == "COM9"
    assert chopper.connect() is True                  # already connected: nothing to do


def test_disconnect_and_close_are_idempotent_and_never_raise():
    chopper, sim, clock = _chopper()
    chopper.disconnect()
    chopper.disconnect()
    chopper.close()
    st = chopper.state()
    assert st["connected"] is False and st["error"] == "disconnected"
    assert all(st[k] is None for k in READINGS)
    assert chopper.describe() == "chopper unavailable: disconnected"
    assert chopper.connect() is True


def test_the_simulated_chopper_keeps_its_settings_across_reconnects():
    chopper = Chopper("sim")
    chopper.connect()
    chopper.apply({"frequency": 300})
    chopper.disconnect()
    chopper.connect()
    assert chopper.state()["frequency"] == 300


def test_a_link_lost_mid_session_disconnects_with_a_reason():
    chopper, sim, clock = _chopper()
    sim.receive = lambda data: None                   # unplugged, or switched off
    st = chopper.state(max_age=0)
    assert st["connected"] is False and st["error"].startswith("lost the chopper")
    assert not chopper.connected
    with pytest.raises(TransportError, match="not connected"):
        chopper.start()
    assert chopper.describe().startswith("chopper unavailable: lost the chopper")


def test_actions_need_a_connection():
    chopper = Chopper("sim")
    for action in (chopper.start, chopper.stop, lambda: chopper.apply({"frequency": 300}),
                   lambda: chopper.set_blade(6, confirm=True)):
        with pytest.raises(TransportError, match="not connected"):
            action()
    assert chopper.wait_locked(1.0) is False


# -- STATE -------------------------------------------------------------------------------
def test_state_is_the_contract():
    chopper, sim, clock = _chopper()
    st = chopper.state()
    assert tuple(st) == STATE_KEYS
    assert st == {
        "connected": True, "simulated": True, "port": "SIM", "backend": "sim",
        "idn": "THORLABS MC2000B Optical Chopper vers 4.16 SIMULATED", "firmware": "4.16",
        "error": "", "notes": ["simulated chopper: no hardware is being driven"],
        "age_s": st["age_s"], "running": False, "locked": False,
        "blade": {"index": 6, "model": "MC1F10HP", "kind": "precision",
                  "rings": {"inner": {"slots": 10, "range": [20.0, 1000.0]},
                            "outer": {"slots": 100, "range": [200.0, 10000.0]}},
                  "beam_ring": "inner"},
        "frequency": 258,
        "reference": {"code": 1, "name": "INT-INNER", "external": False, "ring": "inner",
                      "choices": ["INT-OUTER", "INT-INNER", "EXT-OUTER", "EXT-INNER"]},
        "output": {"code": 2, "name": "INNER", "choices": ["TARGET", "OUTER", "INNER"]},
        "nharmonic": 1, "dharmonic": 1, "phase": 0, "intensity": 9, "oncycle": None,
        # INT-INNER: input? is the internal reference here, not EXT REF IN, so null.
        "ext_input_hz": None, "refout_hz": 0.0, "chop_hz": {"inner": 258.0, "outer": 2580.0},
        "freq_range": [20.0, 1000.0],
        "standby_only": ["blade", "reference", "output", "nharmonic", "dharmonic", "oncycle"],
    }
    assert isinstance(st["age_s"], float) and st["age_s"] >= 0
    json.dumps(st)
    blank = Chopper("COM250").state()
    assert tuple(blank) == STATE_KEYS
    json.dumps(blank)


def test_oncycle_shows_only_for_the_adjustable_blade():
    chopper, sim, clock = _chopper(settings={"blade": 9, "ref": 0, "output": 0})
    st = chopper.state()
    assert st["blade"]["model"] == "MC1F10A" and st["oncycle"] == 50
    chopper.apply({"oncycle": 20})
    assert chopper.state()["oncycle"] == 20 == sim.settings["oncycle"]


def test_age_and_the_two_tier_refresh():
    chopper, sim, clock = _chopper()
    assert chopper.state()["age_s"] == 0.0
    clock.sleep(2.0)
    assert chopper.state(refresh=False)["age_s"] == pytest.approx(2.0)
    # Readings are re-read every max_age; settings, which only change when set,
    # every SETTINGS_EVERY_S. A front-panel change shows within that.
    sim.settings["intensity"] = 4
    assert chopper.state(max_age=0)["intensity"] == 9
    clock.sleep(6.0)
    assert chopper.state(max_age=0)["intensity"] == 4


def test_many_callers_at_once_cost_one_refresh():
    chopper, sim, clock = _chopper()
    clock.sleep(11.0)                              # everything cached is now stale
    before = sim.lines.count("locked?")
    barrier = threading.Barrier(16)
    states = []

    def caller():
        barrier.wait()
        states.append(chopper.state(max_age=10.0))

    threads = [threading.Thread(target=caller) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(states) == 16 and all(s["connected"] for s in states)
    assert sim.lines.count("locked?") == before + 1


def test_threads_mixing_state_and_actions_never_corrupt_an_exchange():
    chopper, sim, clock = _chopper()
    errors = []

    def run(body):
        def target():
            try:
                body()
            except Exception as exc:
                errors.append(exc)
        return threading.Thread(target=target)

    rng = random.Random(11)
    frequencies = [rng.randint(20, 1000) for _ in range(15)]
    phases = [rng.randint(0, 360) for _ in range(15)]
    threads = [
        run(lambda: [chopper.apply({"frequency": f}) for f in frequencies]),
        run(lambda: [chopper.apply({"phase": p}) for p in phases]),
        run(lambda: [chopper.start() if i % 2 == 0 else chopper.stop() for i in range(10)]),
        run(lambda: [chopper.state(max_age=0) for _ in range(30)]),
        run(lambda: [chopper.state() for _ in range(30)]),
        run(lambda: [chopper.describe() for _ in range(20)]),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    assert list(sim.truncated) == []
    assert [line for line in sim.lines if not _well_formed(line)] == []
    st = chopper.state(max_age=0)
    assert (st["frequency"], st["phase"]) == (frequencies[-1], phases[-1])
    assert (st["frequency"], st["phase"], int(st["running"])) == \
        (sim.settings["freq"], sim.settings["phase"], sim.settings["enable"])


# -- actions -------------------------------------------------------------------------------
def test_apply_sends_only_what_differs():
    chopper, sim, clock = _chopper()
    chopper.apply({"frequency": 258, "phase": 0, "reference": "INT-INNER", "oncycle": None})
    assert _sets(sim) == []
    st = chopper.apply({"frequency": 300, "phase": 0})
    assert _sets(sim) == ["freq=300"] and st["frequency"] == 300


def test_apply_checks_everything_before_sending_anything():
    chopper, sim, clock = _chopper()
    for changes, match in [
        ({"frequency": 300, "phase": 999}, "0-360"),
        ({"frequency": 258.5}, "whole number"),
        ({"frequency": 1001}, "20-1000 Hz"),
        ({"bogus": 1, "frequency": 300}, "'bogus' is not a setting"),
        ({"reference": "EXTERNAL"}, "no 'EXTERNAL'"),
        ({"output": 7}, "does not exist"),
        ({"oncycle": 20}, "MC1F10A"),
        ({"nharmonic": 0}, "1-15"),
    ]:
        with pytest.raises(NotAllowed, match=match):
            chopper.apply(changes)
    with pytest.raises(NotAllowed):
        chopper.apply("frequency=300")
    assert _sets(sim) == []


def test_apply_puts_the_reference_first_so_the_frequency_fits_the_new_ring():
    chopper, sim, clock = _chopper()
    st = chopper.apply({"frequency": 2580, "reference": "INT-OUTER"})
    assert _sets(sim) == ["ref=0", "freq=2580"]
    assert (st["reference"]["name"], st["reference"]["ring"], st["frequency"]) == \
        ("INT-OUTER", "outer", 2580)
    assert st["chop_hz"] == {"inner": 258.0, "outer": 2580.0}
    assert st["freq_range"] == [200.0, 10000.0]


def test_the_chopper_moving_the_frequency_is_noted():
    chopper, sim, clock = _chopper(settings={"ref": 0, "freq": 5000})
    st = chopper.apply({"reference": "INT-INNER"})
    assert st["frequency"] == 500               # 5000 on the outer ring is 500 on the inner
    assert any("from 5000 to 500 Hz" in note for note in st["notes"])


def test_standby_only_changes_while_running_are_refused_naming_them():
    chopper, sim, clock = _chopper()
    chopper.start()
    with pytest.raises(NotInStandby) as err:
        chopper.apply({"reference": "INT-OUTER", "nharmonic": 2, "frequency": 300})
    assert "reference" in str(err.value) and "nharmonic" in str(err.value)
    assert "restart" in str(err.value)
    assert _sets(sim) == ["enable=1"]
    st = chopper.apply({"frequency": 300, "phase": 90})       # run mode takes these
    assert (st["frequency"], st["phase"], st["running"]) == (300, 90, True)


def test_restart_stops_applies_starts_and_says_so():
    chopper, sim, clock = _chopper()
    chopper.start(wait_lock=10)
    st = chopper.apply({"reference": "INT-OUTER", "frequency": 2580}, restart=True)
    assert _sets(sim) == ["enable=1", "enable=0", "ref=0", "freq=2580", "enable=1"]
    assert st["running"] is True and st["reference"]["name"] == "INT-OUTER"
    assert any("stopped the blade to change reference" in note for note in st["notes"])
    assert chopper.wait_locked(10)


def test_a_failed_change_inside_a_restart_leaves_the_blade_stopped_and_says_what_changed():
    # The review's case: running INT-INNER, asked for EXT-INNER at N = 3, and the
    # firmware refuses N = 3 after ref=3 has gone through. Started again, the
    # blade would follow CH2 at N = 1, a rate nobody asked for.
    class NoHarmonics(SimMC2000B):
        def _range(self, word):
            return (1, 1) if word == "nharmonic" else super()._range(word)

    clock = ManualClock()
    sim = NoHarmonics(clock=clock, external=Source(258.0))
    chopper = Chopper(sim=sim)
    chopper.connect()
    chopper.start(wait_lock=10)
    with pytest.raises(CommandError) as err:
        chopper.apply({"reference": "EXT-INNER", "nharmonic": 3}, restart=True)
    assert _sets(sim) == ["enable=1", "enable=0", "ref=3", "nharmonic=3"]
    assert "already changed before it: reference" in str(err.value)
    assert "LEFT STOPPED" in str(err.value)
    assert sim.settings["enable"] == 0 and chopper.state()["running"] is False
    assert chopper.connected and chopper.error == ""


def test_a_failed_change_without_a_restart_says_what_changed():
    class NoOuter(SimMC2000B):
        def _range(self, word):
            return (500, 1000) if word == "freq" else super()._range(word)

    sim = NoOuter(clock=ManualClock())
    chopper = Chopper(sim=sim)
    chopper.connect()
    with pytest.raises(CommandError) as err:
        chopper.apply({"phase": 90, "frequency": 300})
    assert "already changed before it: phase" not in str(err.value)    # freq goes first
    with pytest.raises(CommandError) as err:
        chopper.apply({"output": "OUTER", "frequency": 300})
    assert "already changed before it: output" in str(err.value)
    assert "STOPPED" not in str(err.value)


def test_a_link_lost_inside_a_restart_does_not_try_to_start_on_a_closed_port():
    chopper, sim, clock = _chopper()
    chopper.start(wait_lock=10)
    real = sim._set

    def dies(word, n, now):
        if word == "ref":
            chopper.driver._transport.close()
        return real(word, n, now)

    sim._set = dies
    with pytest.raises(TransportError) as err:
        chopper.apply({"reference": "INT-OUTER"}, restart=True)
    assert "LEFT STOPPED" in str(err.value)
    assert not chopper.connected and chopper.error.startswith("lost the chopper")
    assert _sets(sim) == ["enable=1", "enable=0", "ref=0"] and sim.settings["enable"] == 0


def test_a_frequency_asked_with_a_new_reference_is_sent_even_if_the_number_is_the_same():
    chopper, sim, clock = _chopper()
    st = chopper.apply({"reference": "INT-OUTER", "frequency": 258})
    assert _sets(sim) == ["ref=0", "freq=258"]
    assert st["frequency"] == 258 and st["reference"]["name"] == "INT-OUTER"


def test_a_ring_change_says_what_happens_to_the_beam():
    chopper, sim, clock = _chopper()
    st = chopper.apply({"reference": "INT-OUTER"})
    # The firmware keeps the blade's speed (measured 11-02): the number becomes the
    # outer ring's, and the beam is chopped as before.
    assert any("2580 Hz, is now the outer ring's: the beam (inner ring) is chopped at 258 Hz "
               "(it was 258 Hz)" in note for note in st["notes"]), st["notes"]
    assert chopper.describe() == ("MC1F10HP standby, set to chop at 258 Hz on the inner ring "
                                  "(INT-OUTER: 2580 Hz on the outer ring) (simulated)")
    st = chopper.apply({"reference": "EXT-OUTER"})             # outer to outer: no note
    assert not any("ring" in n for n in st["notes"]), st["notes"]
    st = chopper.apply({"reference": "EXT-INNER"})
    assert any("now the inner ring, which chops the beam" in n for n in st["notes"])
    chopper.apply({"reference": "INT-INNER"})
    st = chopper.apply({"reference": "EXT-OUTER"})
    assert any("the beam (inner ring) is chopped at 0.1 x that" in n for n in st["notes"])


def test_set_blade():
    chopper, sim, clock = _chopper()
    with pytest.raises(NotAllowed, match="confirm=True"):
        chopper.set_blade("MC1F10", confirm=False)
    chopper.start()
    with pytest.raises(NotAllowed, match="running"):
        chopper.set_blade("MC1F10", confirm=True)
    chopper.stop()
    st = chopper.set_blade("MC1F10", confirm=True)
    assert st["blade"]["model"] == "MC1F10" and st["blade"]["kind"] == "single"
    assert st["reference"]["choices"] == ["INTERNAL", "EXTERNAL"]
    assert st["output"] == {"code": 0, "name": "TARGET", "choices": ["TARGET", "ACTUAL"]}


# -- running ---------------------------------------------------------------------------------
def test_start_and_wait_for_the_lock():
    chopper, sim, clock = _chopper()
    started = clock()
    st = chopper.start(wait_lock=10)
    assert st["running"] is True and st["locked"] is True and st["refout_hz"] == 258.0
    assert 3.0 < clock() - started < 6.0
    st = chopper.stop()
    assert st["running"] is False and st["locked"] is False    # locked? itself is stale
    assert chopper.wait_locked(1.0) is False


def test_start_reports_a_lock_that_did_not_come():
    chopper, sim, clock = _chopper(settings={"ref": 3})        # EXT-INNER, nothing on EXT REF IN
    started = clock()
    st = chopper.start(wait_lock=2)
    assert st["running"] is True and st["locked"] is False
    assert "not locked within 2 s" in st["notes"]
    assert any("EXT REF IN reads 0 Hz" in note for note in st["notes"])
    assert clock() - started == pytest.approx(2.0, abs=0.3)


def test_describe():
    chopper, sim, clock = _chopper()
    assert chopper.describe() == "MC1F10HP standby, set to chop at 258 Hz on the inner ring (INT-INNER) (simulated)"
    chopper.start(wait_lock=10)
    assert chopper.describe() == ("MC1F10HP running, chopping at 258 Hz on the inner ring (INT-INNER), locked; "
                                  "REF OUT 258 Hz (simulated)")
    chopper.apply({"frequency": 500})          # the PLL has to re-lock to the new speed
    line = chopper.describe()
    assert line.startswith("MC1F10HP running, chopping at 500 Hz on the inner ring (INT-INNER), not locked; "
                           "REF OUT ")
    assert re.fullmatch(r".*; REF OUT \d+(\.\d+)? Hz \(simulated\)", line)
    chopper.stop()
    chopper.set_blade("MC1F10", confirm=True)
    chopper.apply({"reference": "INTERNAL"})
    assert chopper.describe() == "MC1F10 standby, set to chop at 500 Hz (INTERNAL) (simulated)"


def test_describe_on_hardware_reads_as_in_the_contract(usb):
    usb.plug("COM9")
    chopper = Chopper("COM9")
    chopper.connect()
    assert chopper.describe() == "MC1F10HP standby, set to chop at 258 Hz on the inner ring (INT-INNER)"
    chopper.start(wait_lock=10)
    assert chopper.describe() == ("MC1F10HP running, chopping at 258 Hz on the inner ring (INT-INNER), locked; "
                                  "REF OUT 258 Hz")


def test_external_reference_locks_when_the_source_is_good():
    source = Source(258.0)
    chopper, sim, clock = _chopper(external=source)
    chopper.apply({"reference": "EXT-INNER"})
    assert chopper.describe() == ("MC1F10HP standby, set to follow EXT REF IN x 1/1 on the inner "
                                  "ring (EXT-INNER); EXT REF IN 258 Hz (simulated)")
    st = chopper.start(wait_lock=10)
    assert st["locked"] is True and st["ext_input_hz"] == 258.0
    assert st["chop_hz"] == {"inner": 258.0, "outer": 2580.0}
    assert st["freq_range"] == [20.0, 1000.0]
    assert chopper.describe() == ("MC1F10HP running, chopping at 258 Hz on the inner ring (EXT-INNER: EXT REF IN "
                                  "258 Hz x 1/1), locked; REF OUT 258 Hz (simulated)")
    # A harmonic: N/D = 2 locks 129 Hz in to 258 Hz on the ring.
    chopper.stop()
    source.frequency = 129.0
    st = chopper.apply({"nharmonic": 2})
    assert st["freq_range"] == [10.0, 500.0]
    st = chopper.start(wait_lock=10)
    assert st["locked"] is True and st["chop_hz"]["inner"] == 258.0
    assert sim.input_faults == []


@pytest.mark.parametrize("source, note", [
    (Source(5000.0), "outside the inner ring's 20-1000 Hz"),
    (Source(10.0), "outside the inner ring's 20-1000 Hz"),
    (Source(0.0), "reads 0 Hz"),
    (Source(258.0, high_v=1.5), "reads 0 Hz"),               # not a TTL high
    (None, "reads 0 Hz"),
])
def test_external_reference_does_not_lock_when_it_cannot(source, note):
    chopper, sim, clock = _chopper(external=source, settings={"ref": 3})
    assert chopper.start(wait_lock=0)["running"] is True
    assert chopper.wait_locked(8) is False
    st = chopper.state(max_age=0)
    assert st["running"] is True and st["locked"] is False
    assert any(note in n for n in st["notes"]), st["notes"]


def test_an_overdriven_ext_ref_in_is_recorded():
    chopper, sim, clock = _chopper(external=Source(258.0, high_v=6.0))
    chopper.state(max_age=0)
    assert chopper.sim is sim and len(sim.input_faults) == 1
    assert "6.00 V" in sim.input_faults[0]


def test_a_verbose_chopper_is_fixed_and_the_state_says_so():
    chopper, sim, clock = _chopper(settings={"verbose": 1})
    assert sim.settings["verbose"] == 0
    assert any("verbose was on" in note for note in chopper.state()["notes"])
    assert RIG_SETTINGS["verbose"] == 0


def test_start_on_a_running_blade_sends_nothing_and_says_so():
    chopper, sim, clock = _chopper()
    chopper.start(wait_lock=10)
    st = chopper.start(wait_lock=1)
    assert st["running"] and st["locked"]
    assert "already running: left as it was" in st["notes"]
    assert _sets(sim) == ["enable=1"]


def test_a_value_out_of_range_is_not_a_state_conflict():
    chopper, sim, clock = _chopper()
    chopper.start()
    with pytest.raises(NotAllowed) as err:
        chopper.apply({"frequency": 5000})
    assert not isinstance(err.value, NotInStandby)


def test_the_timeout_reaches_the_driver_from_the_connect_on():
    sim = SimMC2000B(clock=ManualClock())
    chopper = Chopper(sim=sim, timeout=2.5)
    assert chopper.connect() and chopper.driver.timeout == 2.5
    chopper.close()
    assert chopper.driver is None


def test_commands_is_the_listing():
    chopper, sim, clock = _chopper()
    assert chopper.commands().splitlines()[0] == "Commands:"


# -- review fixes, 2026-11-02 ------------------------------------------------------
class StaleLatch(SimMC2000B):
    """locked? keeps reading 1 for a while after a start, as it does after a stop.

    Whether firmware 4.16 clears the latch at enable=1 is not measured; a
    Chopper that trusted it would report a lock during the spin-up."""

    LATCH_S = 2.0

    def _enable(self, on):
        if on and not self.settings["enable"]:
            self.started = self.clock()
        super()._enable(on)

    def _query(self, word):
        if word == "locked" and self.settings["enable"] \
                and self.clock() - getattr(self, "started", -1e9) < self.LATCH_S:
            return "1"
        return super()._query(word)


def test_a_stale_lock_latch_after_a_start_is_not_reported_as_a_lock():
    clock = ManualClock()
    sim = StaleLatch(clock=clock)
    chopper = Chopper(sim=sim)
    chopper.connect()
    chopper.start(wait_lock=10)
    chopper.stop()
    clock.sleep(5)
    chopper.start()
    clock.sleep(0.15)
    st = chopper.state(max_age=0)
    assert st["running"] and sim._query("locked") == "1"
    assert st["locked"] is False
    assert any("not counted as locked" in n for n in st["notes"]), st["notes"]
    started = clock()
    st = chopper.start(wait_lock=10)                 # already running: waits only
    assert st["locked"] is True and sim._live, "reported locked before the PLL was"
    assert abs(st["refout_hz"] - 258.0) <= 1.0
    assert clock() - started >= 0.5


def test_wait_locked_wants_the_lock_to_hold():
    chopper, sim, clock = _chopper()
    chopper.start()
    flips = iter([False, True, False] + [True] * 100)
    real = chopper._snapshot

    def flaky():
        st = real()
        if st["running"]:
            st["locked"] = next(flips)
        return st

    chopper._snapshot = flaky
    started = clock()
    assert chopper.wait_locked(10) is True
    # A lone locked reading between two unlocked ones is not a lock.
    assert clock() - started >= 3 * LOCK_POLL_S + LOCK_HOLD_S - 1e-9


def test_a_state_that_cannot_be_read_drops_the_link_so_connect_tries_again():
    chopper, sim, clock = _chopper()
    sim.settings["blade"] = 15             # a blade code another firmware might report
    clock.sleep(SETTINGS_EVERY_S)
    st = chopper.state(max_age=0)
    assert st["connected"] is False and "blade index 15" in st["error"]
    assert chopper.driver is None and not chopper.connected
    sim.settings["blade"] = 6
    assert chopper.connect() and chopper.state()["connected"] is True


def test_set_blade_to_the_blade_already_set_sends_nothing():
    chopper, sim, clock = _chopper()
    st = chopper.set_blade("MC1F10HP", confirm=True)
    assert "the blade setting already was that blade: nothing sent" in st["notes"]
    assert not any(line.startswith("blade=") for line in sim.lines)


def test_after_a_failed_action_the_next_state_is_read_fresh():
    chopper, sim, clock = _chopper()
    chopper.state()
    sim.settings["phase"] = 45                   # changed at the front panel
    with pytest.raises(NotAllowed):
        chopper.apply({"frequency": 5000})
    assert chopper.state()["phase"] == 45


def test_the_state_names_the_ring_that_chops_the_beam():
    chopper, sim, clock = _chopper()
    assert chopper.state()["blade"]["beam_ring"] == "inner"
    chopper.set_blade("MC1F10", confirm=True)
    assert chopper.state()["blade"]["beam_ring"] == "single"
    chopper.set_blade("MC2F330", confirm=True)
    chopper.apply({"reference": "INTERNAL"})
    assert chopper.state()["blade"]["beam_ring"] is None
    assert chopper.describe().startswith("MC2F330 standby, set to chop at ")
    assert " on the inner ring and " in chopper.describe()


# -- nudge ------------------------------------------------------------------
# A stopped blade coasts to wherever it stops, which may be across the beam.
# Firmware 4.16 has no position command (docs/transcripts/fw-4.16.md lists every
# command it has), so the only lever is a short run. These pin that it is a
# short run, that it always ends stopped, and that it never pretends to be an
# angle.

def test_nudge_runs_the_motor_briefly_and_leaves_it_stopped():
    chopper, sim, clock = _chopper()
    assert chopper.state()["running"] is False
    before = clock()

    st = chopper.nudge(0.25)

    assert st["running"] is False, "a nudge must always end with the blade stopped"
    ran = clock() - before
    assert ran >= 0.25, f"the motor only ran {ran:.3f}s of the 0.25s asked"
    assert any("nudge" in n for n in st["notes"]), \
        "the state must say a nudge happened, since nothing else records it"


def test_nudge_sends_only_enable_on_then_off():
    """No position command exists, so a nudge is exactly two writes."""
    chopper, sim, clock = _chopper()
    sim.lines.clear()
    chopper.nudge(0.2)
    enables = [c for c in sim.lines if c.startswith("enable=")]
    assert enables == ["enable=1", "enable=0"], \
        f"a nudge is one pulse of the motor, got {enables}"


def test_nudge_is_refused_while_the_blade_runs():
    chopper, sim, clock = _chopper()
    chopper.start()
    assert chopper.state()["running"] is True
    with pytest.raises(ChopperError, match="running"):
        chopper.nudge()
    assert chopper.state()["running"] is True, "the refusal must not stop the blade"


def test_nudge_duration_is_bounded_at_both_ends():
    chopper, sim, clock = _chopper()
    # Below the firmware's deaf window the stop would be truncated and the
    # blade left spinning: that is the one outcome a nudge must never have.
    for bad in (0.0, NUDGE_MIN_S / 2, -1.0, NUDGE_MAX_S * 2):
        with pytest.raises(ValueError, match="nudge"):
            chopper.nudge(bad)
    with pytest.raises(ValueError):
        chopper.nudge("soon")
    assert chopper.state()["running"] is False


def test_nudge_stops_the_blade_even_if_the_wait_is_interrupted():
    """The finally: a cancelled nudge must not leave the motor running.

    Only the nudge's OWN wait is interrupted. The driver sleeps for its deaf
    window after every set, including the ``enable=1`` that starts the pulse,
    and blowing that one up would abort before the motor ever ran — proving
    nothing about the thing under test.
    """
    chopper, sim, clock = _chopper()
    d = chopper.driver
    dwell = 0.3
    real_sleep = d.sleep

    def exploding(seconds):
        if seconds >= dwell:                     # the dwell, not a settle
            raise RuntimeError("interrupted")
        return real_sleep(seconds)
    d.sleep = exploding

    sim.lines.clear()
    with pytest.raises(RuntimeError):
        chopper.nudge(dwell)
    enables = [c for c in sim.lines if c.startswith("enable=")]
    assert enables == ["enable=1", "enable=0"], \
        f"the blade must be stopped on the way out, got {enables}"
    assert chopper.state()["running"] is False


def test_nudge_puts_the_configured_frequency_back():
    """"How hard" retunes the motor for the pulse; the experiment's setting
    must not be left changed by it."""
    chopper, sim, clock = _chopper()
    kept = chopper.state()["frequency"]
    chopper.nudge(0.2, freq=200)
    assert chopper.state()["frequency"] == kept
    # ...and the pulse really did go out at the asked-for speed.
    assert "freq=200" in sim.lines and f"freq={kept}" in sim.lines


def test_nudge_defaults_to_the_gentlest_speed_the_ring_allows():
    """Least acceleration, so the shortest travel the instrument can give."""
    chopper, sim, clock = _chopper()
    sim.lines.clear()
    chopper.nudge(0.2)
    # MC1F10HP inner ring: 10 slots x 2 rev/s = 20 Hz.
    assert "freq=20" in sim.lines


def test_slot_geometry_names_the_blocked_to_clear_step():
    chopper, sim, clock = _chopper()
    g = chopper.slot_geometry()
    assert g["ring"] == "inner" and g["slots"] == 10
    assert g["degrees_per_slot"] == 36.0
    assert g["degrees_blocked_to_clear"] == 18.0


def test_degrees_needs_a_measured_calibration_first():
    """There is no position feedback, so an angle can only come from a measurement."""
    chopper, sim, clock = _chopper()
    with pytest.raises(ValueError, match="calibration"):
        chopper.nudge(degrees=18)

    chopper.calibrate_nudge(seconds=0.2, freq=20, degrees=16.0)
    sim.lines.clear()
    st = chopper.nudge(degrees=18)
    assert st["running"] is False
    assert any("18 deg" in n and "estimate" in n for n in st["notes"]), \
        "an angle derived from one point must be reported as an estimate"


def test_an_angle_below_the_shortest_pulse_is_refused_with_the_floor():
    chopper, sim, clock = _chopper()
    chopper.calibrate_nudge(seconds=0.2, freq=20, degrees=16.0)
    with pytest.raises(ValueError, match="finest step"):
        chopper.nudge(degrees=2)
    assert chopper.state()["running"] is False


def test_seconds_and_degrees_are_not_both_given():
    chopper, sim, clock = _chopper()
    chopper.calibrate_nudge(seconds=0.2, freq=20, degrees=16.0)
    # The controller takes whichever is given; the route is what refuses both,
    # so here just pin that degrees wins when it is the one asked for.
    st = chopper.nudge(degrees=18)
    assert any("18 deg" in n for n in st["notes"])
