"""The MC2000B itself: read-only checks, and an opt-in spin.

Skipped unless MC2000B_PORT names the chopper's port, so a plain
``pytest tests`` stays hardware-free like the rest of the suite::

    $env:MC2000B_PORT = "COM9"
    try { python -m pytest tests/test_hardware.py -v -s }
    finally { Remove-Item Env:MC2000B_PORT }

``auto`` takes the one MC2000B on USB. ``sim`` runs all of it against the
simulator: do that after any change to this file, before it goes near the
rig. An earlier, unchecked probe of this chopper started its motor
(docs/DESIGN.md).

By default it only reads: an MC2000B on the measured firmware, every setting a
whole number that fits the installed blade, verbose 0, the command list
firmware 4.16 printed, and the driver and the controller connecting and
reading what the protocol layer read. Every port it opens is wrapped in
Guarded, which keeps any line but a query and the driver's probe off the wire
(the probe, "#" and CR, is the driver's resync: no command holds a "#", so
the chopper refuses it and does nothing else).

MC2000B_SPIN=1 adds the one test that moves the chopper::

    $env:MC2000B_PORT = "COM9"; $env:MC2000B_SPIN = "1"
    try { python -m pytest tests/test_hardware.py -v -s -k spin }
    finally { Remove-Item Env:MC2000B_SPIN, Env:MC2000B_PORT }

The ``finally`` is load-bearing: the word that the blade may spin ends with the
run, so a shell left open cannot start the blade again an hour later.

It records every setting; in standby, sets 10 revolutions a second on the
present reference ring (100 Hz on the MC1F10HP's inner ring); starts the blade
and waits for the lock; changes frequency and phase while it runs; checks that
the DRIVER refuses each standby-only setting with nothing reaching the wire;
stops; and in a ``finally`` stops the blade again, puts back frequency and
phase, and compares every setting with the record. Its guard admits only
enable=0, enable=1, freq= and phase=. It skips, moving nothing, when the blade
already runs (that is someone's experiment), in an EXT reference mode (the
blade would follow generator CH2, which this does not drive) and with verbose
on (the driver would turn it off, and this could not put it back).

While the blade turns it chops whatever beam crosses the head and REF OUT
drives scope input E: run it when no measurement depends on either, with the
blade free to turn and hands clear of it. With -s it prints what it saw (the
lock flag over each wait, REF OUT, the flag after the stop): measurements
that mc2000b.sim.SIM_ASSUMPTIONS waits for.

Windows opens a COM port for one program at a time: press disconnect on the
panel's Chopper page first (the blade keeps doing what it was doing) and
connect again afterwards.
"""

import logging
import os
import re
import time

import pytest

from mc2000b import protocol
from mc2000b.blades import blade
from mc2000b.controller import STATE_KEYS, Chopper
from mc2000b.driver import FIRMWARE, MC2000B, QUERIES, SETTINGS, STANDBY_ONLY
from mc2000b.errors import ChopperError, NotAllowed, TransportError
from mc2000b.sim import COMMAND_LIST, ManualClock, SimMC2000B, SimTransport

PORT = os.environ.get("MC2000B_PORT", "").strip()
SIMULATED = PORT.lower() == "sim"
SPIN = os.environ.get("MC2000B_SPIN", "").strip() == "1"

pytestmark = pytest.mark.skipif(not PORT, reason="talks to the chopper: set MC2000B_PORT "
                                                 "(COM9, auto, or sim for the simulator)")

LOOK = tuple(keyword + "?" for keyword in QUERIES) + ("?",)

SPIN_SETS = ("enable", "freq", "phase")
SAFE_REV_S = 10.0          # 600 rpm, slow on every blade (all run 2-100 rev/s)
CHANGED_REV_S = 12.0
PHASE_STEP_DEG = 30
LOCK_TIMEOUT_S = 30.0      # the user guide: it locks "within a few seconds"
# locked? latches (it still reads 1 after a stop), so a single 1 proves little:
# it has to hold this long, and REF OUT is checked against it afterwards.
LOCK_HOLD_S = 1.0
POLL_S = 0.25
STOP_TRIES = 3

_QUERY = re.compile(rb"[a-z]*\?\r")
_SET = re.compile(rb"([a-z]+)=([0-9]+)\r")


class Refused(AssertionError):
    """A line Guarded kept off the wire: a bug in the driver or in this file."""


class Guarded:
    """A transport that writes queries, the probe and the sets named, nothing else.

    ``writes`` is every line that went out. A refused line raises Refused and
    is never written, so the chopper never sees it.
    """

    def __init__(self, inner, sets=()) -> None:
        self._inner = inner
        self.name = inner.name
        self.backend = inner.backend
        self.sets = frozenset(sets)
        self.writes = []
        if hasattr(inner, "clock"):
            # The simulator's time base: the driver measures its deaf-window
            # settle on it. A real port has none, and the driver uses real time.
            self.clock = inner.clock
            self.sleep = inner.sleep

    def allows(self, data: bytes) -> bool:
        # Even as queries: what firmware 4.16 makes of "restore?" was never measured.
        if b"restore" in data or b"text" in data:
            return False
        if data == protocol.frame(protocol.PROBE) or _QUERY.fullmatch(data):
            return True
        match = _SET.fullmatch(data)
        if not match or match.group(1).decode() not in self.sets:
            return False
        return match.group(1) != b"enable" or match.group(2) in (b"0", b"1")

    def write(self, data) -> None:
        data = bytes(data)
        if not self.allows(data):
            allowed = ", ".join(f"{k}=" for k in sorted(self.sets)) or "no set"
            raise Refused(f"kept {data!r} off the wire: this test writes queries, the probe "
                          f"and {allowed}")
        self.writes.append(data)
        self._inner.write(data)

    def read(self, timeout: float) -> bytes:
        return self._inner.read(timeout)

    def reset_input(self) -> None:
        self._inner.reset_input()

    def close(self) -> None:
        self._inner.close()


def _port_name() -> str:
    if PORT.lower() != "auto":
        return PORT
    from mc2000b.ports import find_choppers
    found = find_choppers()
    if len(found) != 1:
        ports = ", ".join(str(c["port"]) for c in found) or "none"
        pytest.fail(f"MC2000B_PORT=auto found {len(found)} MC2000B on USB ({ports}): name the "
                    f"port", pytrace=False)
    return str(found[0]["port"])


@pytest.fixture(scope="module")
def opener():
    """``open(sets=())``: the chopper's port, behind Guarded."""
    if SIMULATED:
        # One simulated chopper for the whole module, keeping its settings
        # between tests as the real one does.
        sim = SimMC2000B(clock=ManualClock())
        return lambda sets=(): Guarded(SimTransport(sim), sets)
    from mc2000b.transport import open_transport
    name = _port_name()

    def open_port(sets=()):
        try:
            return Guarded(open_transport(name), sets)
        except TransportError as exc:
            pytest.fail(str(exc), pytrace=False)
    return open_port


def _ask(port, query: str, timeout: float = 2.0) -> str:
    """One query through the protocol layer alone, no driver."""
    clock = getattr(port, "clock", time.monotonic)
    port.reset_input()
    sent = clock()
    port.write(protocol.frame(query))
    raw = b""
    while protocol.PROMPT not in raw:
        left = sent + timeout - clock()
        chunk = port.read(left) if left > 0 else b""
        if not chunk:
            pytest.fail(f"no complete reply to {query!r} in {timeout:g} s (got {raw!r})",
                        pytrace=False)
        raw += chunk
    end = raw.index(protocol.PROMPT) + len(protocol.PROMPT)
    _, reply = protocol.own_reply(query, raw[:end])
    return protocol.parse(query, reply)


@pytest.fixture(scope="module")
def first_look(opener):
    """Every query's reply, read before any driver connects (one would set verbose)."""
    port = opener()
    try:
        idn = _ask(port, "id?")
        if not idn.startswith("THORLABS MC2000B"):
            # Nothing more goes to an instrument this was not written for.
            pytest.fail(f"MC2000B_PORT={PORT}: id? answered {idn!r}, not an MC2000B; nothing "
                        f"more was sent", pytrace=False)
        return {query: idn if query == "id?" else _ask(port, query) for query in LOOK}
    finally:
        port.close()


def _need_verbose_off(first_look) -> None:
    if first_look["verbose?"] != "0":
        pytest.skip("verbose is on: connecting the driver would set verbose=0")


@pytest.fixture
def driver(opener, first_look):
    """The driver, on a port that admits no set."""
    _need_verbose_off(first_look)
    port = opener()
    try:
        drv = MC2000B(port)
    except BaseException:
        port.close()
        raise
    yield drv, port
    drv.close()


# -- read-only ---------------------------------------------------------------------
def test_it_is_an_mc2000b_on_the_measured_firmware(first_look):
    idn = first_look["id?"]
    assert idn.startswith("THORLABS MC2000B"), f"the port answered id? with {idn!r}"
    match = re.search(r"\bvers\s+(\S+)", idn)
    assert match and match.group(1) == FIRMWARE, (
        f"{idn!r}: the deaf window and the enable quirk were measured on firmware {FIRMWARE}; "
        f"measure them on this one (docs/transcripts) before trusting the driver with it")
    assert ("SIMULATED" in idn) == SIMULATED, idn


def test_every_setting_is_a_whole_number_that_fits_the_blade(first_look):
    text = {q[:-1]: first_look[q] for q in LOOK if q not in ("id?", "?")}
    bad = {k: v for k, v in text.items() if not re.fullmatch(r"[0-9]+", v)}
    assert not bad, f"not whole numbers: {bad}"
    n = {k: int(v) for k, v in text.items()}
    assert 0 <= n["blade"] <= 14, f"blade? {n['blade']}: the firmware's blades are 0-14"
    b = blade(n["blade"])
    assert n["ref"] < len(b.refs), f"ref? {n['ref']}: the {b.model} has {b.refs}"
    assert n["output"] < len(b.outputs), f"output? {n['output']}: the {b.model} has {b.outputs}"
    assert n["enable"] in (0, 1) and n["locked"] in (0, 1) and n["verbose"] in (0, 1), n
    assert 0 <= n["phase"] <= 360, n
    assert 1 <= n["nharmonic"] <= 15 and 1 <= n["dharmonic"] <= 15, n
    assert 1 <= n["intensity"] <= 10 and 1 <= n["oncycle"] <= 50, n
    if not b.is_external(n["ref"]):
        lo, hi = b.freq_range(n["ref"])
        assert lo <= n["freq"] <= hi, (
            f"freq? {n['freq']} Hz is outside the {lo:g}-{hi:g} Hz blades.py gives the "
            f"{b.model}'s {b.ref_track(n['ref']).name} ring in {b.ref_name(n['ref'])}")
    if not n["enable"]:
        assert n["refoutfreq"] == 0, "refoutfreq? was measured 0 in standby"


def test_verbose_is_off(first_look):
    assert first_look["verbose?"] == "0", (
        "verbose is on: the chopper puts unsolicited status lines into the reply stream. The "
        "driver turns it off when it connects; these read-only tests leave it")


def test_the_command_list_is_the_measured_one(first_look):
    listing = first_look["?"].split("\r")
    added = [line for line in listing if line not in COMMAND_LIST]
    gone = [line for line in COMMAND_LIST if line not in listing]
    assert listing == list(COMMAND_LIST), f"not firmware 4.16's list: new {added}, gone {gone}"


def test_the_driver_connects_and_reads_what_the_protocol_read(driver, first_look):
    drv, port = driver
    assert drv.idn == first_look["id?"] and drv.firmware() == FIRMWARE
    assert drv.notes == []
    assert drv.settings() == {k: int(first_look[k + "?"]) for k in SETTINGS}
    readings = drv.readings()
    assert readings["enabled"] == (first_look["enable?"] == "1")
    assert readings["input_hz"] >= 0 and readings["refout_hz"] >= 0
    assert all(w == protocol.frame(protocol.PROBE) or w.endswith(b"?\r")
               for w in port.writes), port.writes


def test_the_controller_connects_and_describes_it(opener, first_look, monkeypatch):
    _need_verbose_off(first_look)
    chopper = Chopper(PORT)
    # Through Guarded like every port in this file; left alone, the controller
    # would open its own.
    monkeypatch.setattr(chopper, "_open", opener)
    try:
        assert chopper.connect(), chopper.error
        st = chopper.state(max_age=0.0)
        assert tuple(st) == STATE_KEYS
        assert (st["connected"], st["simulated"], st["error"]) == (True, SIMULATED, "")
        assert st["blade"]["index"] == int(first_look["blade?"])
        assert st["frequency"] == int(first_look["freq?"])
        line = chopper.describe()
        print(f"\n{line}")
        assert line.startswith(st["blade"]["model"])
    finally:
        chopper.close()


# -- the spin ----------------------------------------------------------------------
@pytest.mark.skipif(not SPIN, reason="spins the blade: set MC2000B_SPIN=1 too (see the module "
                                     "docstring)")
def test_spin_change_stop_and_put_back(opener, first_look, caplog):
    _need_verbose_off(first_look)
    caplog.set_level(logging.INFO, logger="mc2000b")
    port = opener(SPIN_SETS)
    try:
        drv = MC2000B(port)
    except BaseException:
        port.close()
        raise
    try:
        spin_and_put_back(drv, port)
    finally:
        drv.close()
    again = [r.getMessage() for r in caplog.records
             if r.name == "mc2000b.driver" and r.levelno >= logging.WARNING]
    print(f"driver resends and retries: {len(again)}")
    assert again == [], (f"the driver had to send again, so the link or the deaf window is not "
                         f"what the transcript measured: {again}")


def spin_and_put_back(drv, port) -> None:
    """The spin test's procedure; every setting it touches goes back in its finally."""
    before = drv.settings()
    if before["enable"]:
        pytest.skip("the blade is already running: that is someone's experiment")
    b = blade(before["blade"])
    if b.is_external(before["ref"]):
        pytest.skip(f"the reference is {b.ref_name(before['ref'])}: the blade would follow EXT "
                    f"REF IN (generator CH2), which this test does not drive")
    ring = b.ref_track(before["ref"])
    slow, faster = _hz(ring, SAFE_REV_S), _hz(ring, CHANGED_REV_S)
    phase = (before["phase"] + PHASE_STEP_DEG) % 360
    where = "blade" if ring.name == "single" else f"{ring.name} ring"
    print(f"\nrecorded: {before}")
    problems = []
    try:
        # Set in standby, so the blade never spins up to the recorded speed first.
        drv.set_frequency(slow)
        drv.start()
        _locks(drv, b, f"started at {slow} Hz on the {where} ({b.ref_name(before['ref'])})")
        drv.set_frequency(faster)
        _locks(drv, b, f"frequency {slow} -> {faster} Hz while running")
        drv.set_phase(phase)
        _locks(drv, b, f"phase {before['phase']} -> {phase} deg while running")

        written = len(port.writes)
        for keyword in sorted(STANDBY_ONLY - {"blade"}):
            # The values it holds: even a driver that let one through would
            # change nothing.
            with pytest.raises(NotAllowed, match="running"):
                drv.set(keyword, before[keyword])
        # The blade goes only through set_blade, which sends nothing for the
        # blade already set.
        assert drv.set_blade(before["blade"], confirm=True) is False
        sets = [w for w in port.writes[written:] if b"=" in w]
        assert sets == [], f"the driver sent {sets} while refusing standby-only settings"
        print(f"refused by the driver while running, nothing sent: "
              f"{', '.join(sorted(STANDBY_ONLY))}")

        drv.stop()
        after = drv.readings()
        print(f"stopped: enable? {int(after['enabled'])}, refoutfreq? {after['refout_hz']:g}, "
              f"locked? {int(after['locked'])} (its value in standby is stale)")
        assert not after["enabled"]
        assert after["refout_hz"] == 0, "refoutfreq? was measured 0 in standby"
    finally:
        problems = _put_back(drv, before)
        for line in problems:
            print(line)
    assert not problems, "; ".join(problems)
    held = drv.settings()
    changed = {k: (before[k], held[k]) for k in before if held[k] != before[k]}
    assert not changed, f"not as recorded, (before, now): {changed}"
    print(f"put back: freq {held['freq']} Hz, phase {held['phase']} deg, standby")


def _hz(ring, rev_s: float) -> int:
    return int(min(max(round(rev_s * ring.slots), ring.f_min), ring.f_max))


def _wait_for_lock(drv):
    """(seconds until locked? had read 1 for LOCK_HOLD_S, or None; the readings).

    The trace is (seconds, locked?, refoutfreq?) at every poll.
    """
    t0 = drv.clock()
    trace = []
    since = None
    while True:
        r = drv.readings()
        t = drv.clock() - t0
        trace.append((t, int(r["locked"]), r["refout_hz"]))
        if not r["enabled"]:
            return None, trace
        if r["locked"]:
            since = t if since is None else since
            if t - since >= LOCK_HOLD_S:
                return since, trace
        else:
            since = None
        if t >= LOCK_TIMEOUT_S:
            return None, trace
        drv.sleep(POLL_S)


def _story(trace) -> str:
    """The lock flag's changes over a wait, and the last REF OUT reading."""
    changes, last = [], None
    for t, locked, _ in trace:
        if locked != last:
            changes.append(f"{locked} at {t:.1f} s")
            last = locked
    return f"locked? {', '.join(changes)}; REF OUT {trace[-1][2]:g} Hz"


def _refout(b, s):
    """(what refoutfreq? should read with the blade locked, REF OUT's mode).

    Not yet measured: mc2000b.sim assumes this (SIM_ASSUMPTIONS) and the spin
    is what checks it. INT modes only, where freq sets the reference ring.
    """
    name = b.output_name(s["output"])
    rings = b.chop_frequencies(s["ref"], s["freq"])
    if name == "TARGET":
        return float(s["freq"]), name
    if name == "ACTUAL":
        return rings["single"], name
    if name == "SUM":
        return rings["inner"] + rings["outer"], name
    if name == "DIFF":
        return abs(rings["outer"] - rings["inner"]), name
    return rings[name.lower()], name


def _locks(drv, b, what: str) -> None:
    """Wait for the lock after ``what``, then check REF OUT against the blade."""
    locked_at, trace = _wait_for_lock(drv)
    print(f"{what}: {_story(trace)}")
    assert locked_at is not None, f"{what}: not locked within {LOCK_TIMEOUT_S:g} s"
    expected, mode = _refout(b, drv.last_settings)
    refout = trace[-1][2]
    assert abs(refout - expected) <= max(1.0, 0.02 * expected), (
        f"{what}: REF OUT ({mode}) reads {refout:g} Hz where {expected:g} Hz was expected: "
        f"either locked? was its latch and not a lock, or refoutfreq? does not mean what "
        f"mc2000b.sim assumes")


def _put_back(drv, before) -> list:
    """Stop the blade and put back what the spin changed: every failure, in words."""
    problems = []
    for attempt in range(1, STOP_TRIES + 1):
        try:
            drv.stop()
            break
        except ChopperError as exc:
            problems.append(f"stop, try {attempt}: {exc}")
    else:
        problems.append("the blade may still be spinning: stop it from the chopper's front "
                        "panel, or switch the chopper off")
    for keyword in ("freq", "phase"):
        try:
            if drv.query(keyword) != str(before[keyword]):
                drv.set(keyword, before[keyword])
        except ChopperError as exc:
            problems.append(f"{keyword} not put back to {before[keyword]}: {exc}")
    return problems
