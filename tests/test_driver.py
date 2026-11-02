"""driver.py against the simulator: the deaf window, the echo checks, the guards.

Every test runs on a ManualClock, so the 150 ms settles and 90 ms deaf windows
are real simulated time and cost no wall time. Nothing here opens a port.
"""

import random
import sys
import threading
import types

import pytest

from mc2000b import driver as driver_module
from mc2000b.blades import BLADES
from mc2000b.driver import MC2000B, SETTINGS, validate
from mc2000b.errors import (ChopperTimeout, CommandError, NotAllowed, ProtocolError,
                            TransportError)
from mc2000b.sim import RIG_SETTINGS, ManualClock, SimMC2000B, SimTransport


class HookedTransport(SimTransport):
    """A SimTransport that can act just before a given line reaches the sim:
    inject bytes (a stray or unsolicited reply, which then lands in front of the
    real one), or run a function (the operator at the front panel)."""

    def __init__(self, sim, **kwargs):
        super().__init__(sim, **kwargs)
        self.before = {}

    def write(self, data):
        hook = self.before.pop(bytes(data), None)
        if isinstance(hook, bytes):
            self.sim.inject(hook)
        elif hook is not None:
            hook()
        super().write(data)


def _rig(transport_class=SimTransport, **sim_kwargs):
    clock = ManualClock()
    sim = SimMC2000B(clock=clock, **sim_kwargs)
    transport = transport_class(sim)
    return MC2000B(transport), sim, transport, clock


def _sent_lines(transport):
    return [w[:-1].decode("latin-1") for w in transport.writes]


def _clamp(value, lo, hi):
    return int(min(max(value, lo), hi))


# -- connecting ------------------------------------------------------------------
def test_connect_reads_the_chopper():
    drv, sim, transport, _ = _rig()
    assert drv.idn == "THORLABS MC2000B Optical Chopper vers 4.16 SIMULATED"
    assert drv.firmware() == "4.16"
    assert drv.last_settings == RIG_SETTINGS == drv.settings()
    assert drv.readings() == {"enabled": False, "locked": False, "input_hz": 0.0,
                              "refout_hz": 0.0}
    assert (drv.port, drv.backend, drv.notes) == ("SIM", "sim", [])
    # The very first thing on the wire is the probe that syncs the link.
    assert transport.writes[0] == b"#\r"


def test_connect_turns_verbose_off_even_through_its_messages():
    clock = ManualClock()
    sim = SimMC2000B(clock=clock, settings={"verbose": 1})
    transport = HookedTransport(sim)
    # Unsolicited lines in front of the replies the handshake reads.
    transport.before = {b"id?\r": b"STATUS LOCKED\r", b"verbose?\r": b"STATUS UNLOCKED\r"}
    drv = MC2000B(transport)
    assert sim.settings["verbose"] == 0
    assert any("verbose was on" in note for note in drv.notes)
    assert b"verbose=0\r" in transport.writes and b"verbose=1\r" not in transport.writes
    assert drv.idn.startswith("THORLABS MC2000B")


def test_connect_refuses_something_that_is_not_an_mc2000b():
    class Widget(SimMC2000B):
        IDN = "ACME Widget 2.0"

    clock = ManualClock()
    with pytest.raises(ProtocolError, match="not an MC2000B"):
        MC2000B(SimTransport(Widget(clock=clock)))


def test_connect_notes_another_firmware():
    class Newer(SimMC2000B):
        IDN = "THORLABS MC2000B Optical Chopper vers 4.20"

    drv = MC2000B(SimTransport(Newer(clock=ManualClock())))
    assert drv.firmware() == "4.20"
    assert any("4.16" in note for note in drv.notes)


class Silent:
    """A port with nothing answering on it."""
    name, backend = "COM99", "test"

    def __init__(self, clock):
        self.clock, self.sleep, self.writes = clock, clock.sleep, []

    def write(self, data):
        self.writes.append(data)

    def read(self, timeout):
        self.clock.sleep(timeout)
        return b""

    def reset_input(self):
        pass

    def close(self):
        pass


def test_a_chopper_that_does_not_answer_times_out_readably():
    port = Silent(ManualClock())
    with pytest.raises(ChopperTimeout, match="does not answer"):
        MC2000B(port)
    assert port.writes and all(w == b"#\r" for w in port.writes)


def test_open_sim_and_close():
    drv = MC2000B.open("sim")
    assert drv.backend == "sim" and drv.query("freq") == "258"
    drv.close()
    drv.close()
    with pytest.raises(TransportError):
        drv.query("freq")


def test_open_a_port_goes_through_the_transport(monkeypatch):
    opened = []

    def open_transport(port, *, baudrate=115200):
        opened.append(port)
        return SimTransport(SimMC2000B(clock=ManualClock()), name=port)

    monkeypatch.setitem(sys.modules, "mc2000b.transport",
                        types.SimpleNamespace(open_transport=open_transport))
    drv = MC2000B.open("COM42")
    assert opened == ["COM42"] and drv.port == "COM42"


def test_open_without_a_transport_is_a_transport_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "mc2000b.transport", None)
    with pytest.raises(TransportError, match="no serial transport"):
        MC2000B.open("COM42")


# -- the deaf window -------------------------------------------------------------
def _random_session(drv, sim, clock, rng, sequences):
    """Random sets and queries; every value read back is checked against a model
    of the chopper kept here, independently of the driver."""
    model = dict(RIG_SETTINGS)
    blade = BLADES[model["blade"]]
    for _ in range(sequences):
        for _ in range(rng.randint(1, 4)):
            running = bool(model["enable"])
            op = rng.choice(["freq", "phase", "harmonics", "intensity", "ref", "output", "run",
                             "query", "settings", "oncycle"])
            if op == "freq":
                lo, hi = blade.freq_range(model["ref"])
                model["freq"] = rng.randint(int(lo), int(hi))
                drv.set_frequency(model["freq"])
            elif op == "phase":
                model["phase"] = rng.randint(0, 360)
                drv.set_phase(model["phase"])
            elif op == "intensity":
                model["intensity"] = rng.randint(1, 10)
                drv.set_intensity(model["intensity"])
            elif op in ("harmonics", "ref", "output") and running:
                with pytest.raises(NotAllowed, match="running"):
                    if op == "harmonics":
                        drv.set_harmonics(2, 3)
                    elif op == "ref":
                        drv.set_reference(0)
                    else:
                        drv.set_output(0)
            elif op == "harmonics":
                model["nharmonic"], model["dharmonic"] = rng.randint(1, 15), rng.randint(1, 15)
                drv.set_harmonics(model["nharmonic"], model["dharmonic"])
            elif op == "ref":
                old_ring = blade.ref_track(model["ref"])
                model["ref"] = rng.randrange(len(blade.refs))
                drv.set_reference(rng.choice([model["ref"], blade.refs[model["ref"]]]))
                # The firmware keeps the blade's speed across a ring change
                # (measured 11-02), so the number scales with the slot counts.
                scale = blade.ref_track(model["ref"]).slots / old_ring.slots
                model["freq"] = _clamp(round(model["freq"] * scale), *blade.freq_range(model["ref"]))
            elif op == "output":
                model["output"] = rng.randrange(len(blade.outputs))
                drv.set_output(model["output"])
            elif op == "run":
                (drv.stop if running else drv.start)()
                model["enable"] = 0 if running else 1
            elif op == "oncycle":
                with pytest.raises(NotAllowed):
                    drv.set_oncycle(20)
            elif op == "query":
                keyword = rng.choice(SETTINGS)
                assert int(drv.query(keyword)) == model[keyword], keyword
            else:
                assert drv.settings() == model
            if rng.random() < 0.3:
                clock.sleep(rng.choice([0.0, 0.01, 0.05, 0.08, 0.2, 2.0]))
    return model


def test_300_random_sequences_with_the_deaf_window_lose_nothing():
    drv, sim, transport, clock = _rig()
    assert sim.deaf_window == pytest.approx(0.090)
    model = _random_session(drv, sim, clock, random.Random(20261102), 320)
    assert drv.settings() == model == sim.settings
    # Nothing was ever cut short, and the firmware acted on exactly the lines
    # the driver wrote, in order: no command lost, none mangled.
    assert list(sim.truncated) == []
    assert list(sim.lines) == _sent_lines(transport)
    sets = [line for line in sim.lines if "=" in line]
    assert len(sets) > 300
    assert all(line in ("enable=0", "enable=1") for line in sets if line.startswith("enable"))


def test_the_probe_alone_covers_a_settle_that_is_too_short(monkeypatch):
    # With no settle at all the probe lands inside the deaf window; it is
    # answered when the window closes, and only then does the next command go.
    monkeypatch.setattr(driver_module, "SETTLE_S", 0.0)
    drv, sim, transport, clock = _rig()
    _random_session(drv, sim, clock, random.Random(7), 120)
    assert list(sim.truncated) == []
    assert list(sim.lines) == _sent_lines(transport)


def test_injected_deaf_windows_are_survived_by_resending():
    drv, sim, transport, clock = _rig()
    rng = random.Random(99)
    model = dict(RIG_SETTINGS)
    injected = 0
    for _ in range(150):
        sim.deafen()
        injected += 1
        if rng.random() < 0.5:
            model["phase"] = rng.randint(0, 360)
            drv.set_phase(model["phase"])
        else:
            keyword = rng.choice(SETTINGS)
            assert int(drv.query(keyword)) == model[keyword]
    assert drv.settings() == model
    # Each window cut exactly one command to its first two characters, and the
    # driver sent that command again.
    assert len(sim.truncated) == injected
    assert all(len(line) == 2 for line in sim.truncated)


def test_a_truncated_set_is_resent_and_lands_once():
    drv, sim, transport, clock = _rig(HookedTransport)
    transport.before[b"freq=300\r"] = sim.deafen
    drv.set_frequency(300)
    assert list(sim.truncated) == ["fr"]
    assert sim.settings["freq"] == 300 and drv.last_settings["freq"] == 300
    assert sim.lines.count("freq=300") == 1


def test_a_command_that_keeps_arriving_damaged_is_reported():
    class Deaf(SimTransport):
        def write(self, data):
            if data != b"#\r":
                self.sim.deafen(0.05)
            super().write(data)

    drv, sim, transport, clock = _rig()
    transport.__class__ = Deaf
    with pytest.raises(ProtocolError, match="kept reaching the chopper damaged"):
        drv.query("freq")
    assert len(sim.truncated) == 1 + driver_module.RETRIES


# -- the echo ----------------------------------------------------------------------
def test_another_command_in_the_echo_is_a_protocol_error_and_settings_are_reread():
    drv, sim, transport, _ = _rig(HookedTransport)
    sim.settings["intensity"] = 4            # changed behind the driver's back
    transport.before[b"phase?\r"] = b"freq=300\r> "      # a reply to a command that ran
    with pytest.raises(ProtocolError) as err:
        drv.query("phase")
    assert "phase?" in str(err.value) and "freq=300" in str(err.value)
    assert (err.value.sent, err.value.echo) == ("phase?", "freq=300")
    assert drv.last_settings["intensity"] == 4
    assert drv.query("phase") == "0"


def test_a_stray_error_reply_is_dropped_and_the_command_sent_again():
    drv, sim, transport, _ = _rig(HookedTransport)
    before = sim.lines.count("freq?")
    transport.before[b"freq?\r"] = b"xx\rCommand error> CMD_NOT_DEFINED\r> "
    assert drv.query("freq") == "258"
    assert sim.lines.count("freq?") == before + 2


def test_unsolicited_lines_in_front_of_a_reply_are_dropped():
    drv, sim, transport, _ = _rig(HookedTransport)
    before = sim.lines.count("freq?")
    transport.before[b"freq?\r"] = b"STATUS LOCKED\r"
    assert drv.query("freq") == "258"
    assert sim.lines.count("freq?") == before + 1


def test_a_reply_that_never_completes_times_out_with_what_came():
    class Truncating(SimTransport):
        def read(self, timeout):
            data = super().read(timeout)
            return data.replace(b"freq?\r258\r> ", b"freq?\r25")

    drv, sim, transport, _ = _rig()
    transport.__class__ = Truncating
    with pytest.raises(ChopperTimeout) as err:
        drv.query("freq")
    assert err.value.partial == b"freq?\r25"
    assert drv.query("phase") == "0"          # the link recovers


def test_reading_one_byte_at_a_time():
    clock = ManualClock()
    transport = SimTransport(SimMC2000B(clock=clock), max_read=1)
    drv = MC2000B(transport)
    drv.set_frequency(400)
    assert drv.settings()["freq"] == 400
    assert "freq?\t- Get Frequency" in drv.commands()


# -- the guards ----------------------------------------------------------------------
@pytest.mark.parametrize("value, enabled", [(True, 1), (1, 1), (False, 0), (0, 0)])
def test_enable_takes_true_false_0_and_1(value, enabled):
    drv, sim, transport, _ = _rig()
    drv.set("enable", value)
    assert sim.settings["enable"] == enabled
    assert [w for w in transport.writes if w.startswith(b"enable=")] == \
        [f"enable={enabled}\r".encode()]


@pytest.mark.parametrize("value", [2, "2", -1, 1.0, None, "1", 2.5, [1], -0.0])
def test_enable_refuses_everything_else_and_sends_nothing(value):
    drv, sim, transport, _ = _rig()
    before = len(transport.writes)
    with pytest.raises(NotAllowed, match="starts its motor"):
        drv.set("enable", value)
    assert len(transport.writes) == before
    assert sim.settings["enable"] == 0


def test_no_path_through_the_driver_puts_another_enable_on_the_wire():
    drv, sim, transport, _ = _rig()
    for value in (True, 1, 2, "2", -1, 1.0, None, False, 0):
        for call in (lambda: drv.set("enable", value), drv.start, drv.stop):
            try:
                call()
            except NotAllowed:
                pass
    enables = {w for w in transport.writes if w.startswith(b"enable")}
    assert enables <= {b"enable=0\r", b"enable=1\r", b"enable?\r"}
    assert not [line for line in sim.lines if line.startswith("enable=")
                and line not in ("enable=0", "enable=1")]


@pytest.mark.parametrize("attempt", [
    lambda d: d.query("restore"), lambda d: d.set("restore", 1), lambda d: d.set("text", 0),
    lambda d: d.set("text", 1), lambda d: d.query("text"), lambda d: d.set("verbose", 1),
    lambda d: d.set("verbose", True), lambda d: d.set("verbose", "1"),
    lambda d: d.set("Restore", 1), lambda d: d.set("restore=1;freq", 1),
    lambda d: d.query("freq?\rrestore"), lambda d: d.set("freq\renable", 2),
])
def test_restore_text_and_verbose_on_are_never_sent(attempt):
    drv, sim, transport, _ = _rig()
    with pytest.raises(NotAllowed):
        attempt(drv)
    wire = b"".join(transport.writes)
    assert b"restore" not in wire and b"text" not in wire and b"verbose=1" not in wire
    assert sim.forbidden == []


def test_values_are_checked_before_anything_is_sent():
    drv, sim, transport, _ = _rig()
    for attempt, match in [
        (lambda: drv.set_frequency(5), "20-1000 Hz on the inner ring"),
        (lambda: drv.set_frequency(1001), "outside"),
        (lambda: drv.set_frequency(258.5), "whole number"),
        (lambda: drv.set_frequency("abc"), "whole number"),
        (lambda: drv.set_frequency(True), "whole number"),
        (lambda: drv.set_phase(361), "0-360"),
        (lambda: drv.set_phase(-1), "0-360"),
        (lambda: drv.set_harmonics(0, 1), "1-15"),
        (lambda: drv.set_harmonics(1, 16), "1-15"),
        (lambda: drv.set_reference(4), "does not exist"),
        (lambda: drv.set_reference(-1), "does not exist"),
        (lambda: drv.set_reference("EXTERNAL"), "no 'EXTERNAL'"),
        (lambda: drv.set_output(3), "does not exist"),
        (lambda: drv.set_output("SUM"), "no 'SUM'"),
        (lambda: drv.set_intensity(0), "1-10"),
        (lambda: drv.set_oncycle(20), "MC1F10A"),
        (lambda: drv.set_blade(15, confirm=True), "0-14"),
        (lambda: drv.set_blade("MC9X", confirm=True), "not a blade"),
        (lambda: drv.set_blade(1, confirm=False), "confirm=True"),
        (lambda: drv.set("bogus", 1), "not a setting"),
        (lambda: drv.query("bogus"), "not a query"),
    ]:
        sets_before = [line for line in sim.lines if "=" in line]
        with pytest.raises(NotAllowed, match=match):
            attempt()
        assert [line for line in sim.lines if "=" in line] == sets_before
    # Neither half of a refused pair of harmonics went out.
    assert (sim.settings["nharmonic"], sim.settings["dharmonic"]) == (1, 1)


def test_standby_only_settings_are_refused_while_running():
    drv, sim, transport, _ = _rig()
    drv.start()
    for attempt in (lambda: drv.set_reference("INT-OUTER"), lambda: drv.set_output("TARGET"),
                    lambda: drv.set_harmonics(2, 1), lambda: drv.set("nharmonic", 2),
                    lambda: drv.set_blade(1, confirm=True)):
        with pytest.raises(NotAllowed, match="running"):
            attempt()
    drv.set_frequency(300)                   # run mode takes frequency and phase
    drv.set_phase(45)
    drv.stop()
    drv.set_reference("INT-OUTER")
    # 300 Hz on the inner ring is 3000 Hz on the outer: the blade keeps its speed.
    assert sim.settings["ref"] == 0 and sim.settings["freq"] == 3000


def test_names_and_codes_both_work():
    drv, sim, _, _ = _rig()
    drv.set_reference("ext-inner")
    drv.set_output(1)
    drv.set_output("inner")
    drv.set_reference("1")
    assert (sim.settings["ref"], sim.settings["output"]) == (1, 2)


def test_a_blade_change_rereads_everything():
    drv, sim, transport, _ = _rig()
    drv.set_blade("MC1F10", confirm=True)
    assert sim.settings["blade"] == 1
    assert drv.last_settings == sim.settings
    assert drv.last_settings["output"] == 0       # the MC1F10 has no INNER output
    drv.set_blade(6, confirm=True)
    assert drv.last_settings["blade"] == 6


def test_a_set_the_chopper_does_not_keep_is_a_protocol_error():
    # The operator presses Run on the front panel just as ref=0 goes out; in run
    # mode the firmware does not take it, and the read-back shows it.
    drv, sim, transport, _ = _rig(HookedTransport)
    transport.before[b"ref=0\r"] = lambda: sim.settings.__setitem__("enable", 1)
    with pytest.raises(ProtocolError, match="holds ref=1"):
        drv.set_reference(0)
    assert drv.last_settings["ref"] == 1


def test_a_refusal_by_the_chopper_is_a_command_error_and_the_link_carries_on():
    class Narrow(SimMC2000B):
        def _range(self, word):
            return (0, 180) if word == "phase" else super()._range(word)

    clock = ManualClock()
    sim = Narrow(clock=clock)
    drv = MC2000B(SimTransport(sim))
    with pytest.raises(CommandError) as err:
        drv.set_phase(270)
    assert (err.value.code, err.value.command) == ("CMD_ARG_RANGE_ERR", "phase=270")
    assert "phase=270" in str(err.value)
    drv.set_phase(90)
    assert sim.settings["phase"] == 90 and list(sim.truncated) == []


def test_validate_needs_no_chopper():
    standby = {"blade": 6, "ref": 1, "enable": 0}
    assert validate("freq", 258, standby) == 258
    assert validate("freq", 258.0, standby) == 258
    assert validate("freq", 258, dict(standby, ref=0)) == 258     # INT-OUTER: 200-10000
    assert validate("ref", "3", standby) == 3
    assert validate("enable", True, {}) == 1 and validate("verbose", 0, {}) == 0
    with pytest.raises(NotAllowed, match="running"):
        validate("ref", 0, dict(standby, enable=1))
    with pytest.raises(NotAllowed, match="200-10000 Hz on the outer ring"):
        validate("freq", 150, dict(standby, ref=0))


def test_threads_sharing_one_driver_never_corrupt_an_exchange():
    drv, sim, transport, clock = _rig()
    errors = []

    def worker(keyword, values):
        try:
            for value in values:
                drv.set(keyword, value)
                assert int(drv.query(keyword)) == value
        except Exception as exc:          # surfaced below, with the thread's keyword
            errors.append((keyword, exc))

    rng = random.Random(3)
    plan = {"phase": [rng.randint(0, 360) for _ in range(25)],
            "intensity": [rng.randint(1, 10) for _ in range(25)],
            "freq": [rng.randint(20, 1000) for _ in range(25)],
            "nharmonic": [rng.randint(1, 15) for _ in range(25)]}
    threads = [threading.Thread(target=worker, args=item) for item in plan.items()]
    threads += [threading.Thread(target=lambda: [drv.readings() for _ in range(40)])]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    assert list(sim.truncated) == []
    assert list(sim.lines) == _sent_lines(transport)
    assert {k: sim.settings[k] for k in plan} == {k: v[-1] for k, v in plan.items()}


# -- review fixes, 2026-11-02 ------------------------------------------------------
@pytest.mark.parametrize("fragment", ["enable=1", "enable=2", "restore", "text=1", "blade=3",
                                      "phase=9", "verbose=1"])
def test_a_partial_line_left_in_the_chopper_is_never_run_by_the_connect(fragment, caplog):
    # A write cut short before a reconnect, or a line typed in a terminal and
    # never sent: its bytes wait in the chopper's input. The connect's probe
    # must end it as a line that cannot run, where a bare CR would run it.
    clock = ManualClock()
    sim = SimMC2000B(clock=clock)
    sim.receive(fragment.encode())
    drv = MC2000B(SimTransport(sim))
    assert sim.lines[0] == fragment + "#"
    assert sim.settings == RIG_SETTINGS and sim.forbidden == []
    assert drv.last_settings == RIG_SETTINGS
    assert any(f"partial line {fragment!r}" in r.getMessage() and r.levelname == "WARNING"
               for r in caplog.records)


def test_a_write_cut_short_does_not_start_the_motor_on_reconnect():
    # The review's case: WriteFile sends 8 of the 9 bytes of "enable=1\r",
    # start() fails, and the next connect's probe would have completed it.
    class CutShort(SimTransport):
        def write(self, data):
            if data == b"enable=1\r":
                self.sim.receive(data[:-1])
                raise TransportError("COM9: write timed out after 8 of 9 bytes")
            super().write(data)

    clock = ManualClock()
    sim = SimMC2000B(clock=clock)
    drv = MC2000B(CutShort(sim))
    with pytest.raises(TransportError):
        drv.start()
    drv.close()
    MC2000B(SimTransport(sim))
    assert sim.settings["enable"] == 0
    assert "enable=1#" in sim.lines and "enable=1" not in sim.lines


def test_an_exchange_cut_off_in_the_middle_leaves_the_next_one_to_probe_first():
    class Interrupted(SimTransport):
        armed = False

        def read(self, timeout):
            if self.armed:
                self.armed = False
                raise KeyboardInterrupt
            return super().read(timeout)

    drv, sim, transport, clock = _rig()
    transport.__class__ = Interrupted
    transport.armed = True
    with pytest.raises(KeyboardInterrupt):
        drv.set_phase(90)
    transport.writes.clear()
    assert drv.query("phase") == "90"
    # Straight after phase=90's prompt, inside its deaf window: the probe goes
    # first and the query arrives whole.
    assert _sent_lines(transport) == ["#", "phase?"]
    assert list(sim.truncated) == []


class SlowSets(SimTransport):
    """Replies to the sets named come ``delay`` s late (the firmware ran them)."""

    def __init__(self, sim, slow, delay):
        super().__init__(sim)
        self.slow, self.delay, self.held = slow, delay, b""

    def write(self, data):
        super().write(data)
        if bytes(data) in self.slow:
            self.held, self.due = self.sim.transmit(), self.sim.clock() + self.delay

    def read(self, timeout):
        if self.held and self.sim.clock() >= self.due:
            self.sim.inject(self.held)
            self.held = b""
        return super().read(timeout)


def test_a_set_whose_reply_is_late_is_read_back_and_not_sent_again(caplog):
    clock = ManualClock()
    sim = SimMC2000B(clock=clock)
    transport = SlowSets(sim, {b"enable=1\r"}, delay=1.2)
    drv = MC2000B(transport)
    drv.start()
    assert sim.lines.count("enable=1") == 1
    assert sim.settings["enable"] == 1 and drv.last_settings["enable"] == 1
    assert any("took although its reply was late" in r.getMessage() for r in caplog.records)


def test_a_set_that_did_not_take_after_a_timeout_is_sent_again():
    class LosesFirst(SimTransport):
        lost = False

        def write(self, data):
            if bytes(data) == b"phase=90\r" and not self.lost:
                self.lost = True             # gone on the wire: the chopper never saw it
                return
            super().write(data)

    drv, sim, transport, clock = _rig()
    transport.__class__ = LosesFirst
    drv.set_phase(90)
    assert sim.settings["phase"] == 90 and sim.lines.count("phase=90") == 1


def test_the_reply_timeout_has_a_floor():
    clock = ManualClock()
    with pytest.raises(NotAllowed, match="at least 0.5 s"):
        MC2000B(SimTransport(SimMC2000B(clock=clock)), timeout=0.1)
    assert MC2000B(SimTransport(SimMC2000B(clock=clock)), timeout=0.5).timeout == 0.5


def test_foreign_echoes_without_end_raise_instead_of_recursing():
    class Haunted(SimTransport):
        def write(self, data):
            super().write(data)
            if bytes(data) != b"#\r":
                self.sim.transmit()
                self.sim.inject(b"freq=300\r> ")

    drv, sim, transport, clock = _rig()
    transport.__class__ = Haunted
    with pytest.raises(ProtocolError, match="out of step"):
        drv.query("phase")
    # One re-read of 11 settings at most, not one inside another.
    assert len(transport.writes) < 40


def test_the_blade_goes_only_through_set_blade():
    drv, sim, transport, clock = _rig()
    with pytest.raises(NotAllowed, match="set_blade"):
        drv.set("blade", 1)
    assert sim.settings["blade"] == 6 and "blade=1" not in sim.lines
    assert drv.set_blade("MC1F10HP", confirm=True) is False
    assert not any(line.startswith("blade=") for line in sim.lines)
    assert drv.set_blade("MC1F10", confirm=True) is True
    assert sim.settings["blade"] == 1
