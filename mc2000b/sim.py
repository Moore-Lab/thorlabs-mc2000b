"""A simulated MC2000B, byte for byte the firmware 4.16 the rig measured.

It speaks the protocol of docs/transcripts/fw-4.16.md exactly: the echo of the
line as received, the prompt, the error strings and codes, case and whitespace
rejection, integer-only arguments, per-blade and per-ring ranges (blades.py),
standby-only settings, and the two quirks that matter most to tooling:

- ``enable=N`` starts the motor for ANY nonzero N, here as on the hardware.
  Refusing ``enable=2`` is the driver's job; a sim that refused it would hide a
  driver that sends it.
- the deaf window. After a stored set the firmware stops reading for ~75-100 ms
  after its prompt, and a command sent in that time arrives as its first two
  characters (``freq?`` -> ``fr`` -> CMD_NOT_DEFINED). The sim keeps the same
  two characters.

``id?`` reads ``THORLABS MC2000B Optical Chopper vers 4.16 SIMULATED``, so a
simulated run can never pass for hardware in a log or a lab book.

Beyond the transcript it models what tooling needs to be tested against: a PLL
(the blade spins up to its target with a time constant of a fraction of a
second and reports locked once within tolerance), REF OUT per mode, and EXT REF
IN from an optional ``external`` source. Everything that is assumed rather than
measured is listed in SIM_ASSUMPTIONS, to be measured on hardware and the sim
corrected.

Time is injectable. ManualClock moves only when something sleeps on it, so a
test that waits out deaf windows and spin-ups runs in milliseconds::

    from mc2000b.driver import MC2000B
    from mc2000b.sim import ManualClock, SimMC2000B, SimTransport

    clock = ManualClock()
    sim = SimMC2000B(clock=clock)
    chopper = MC2000B(SimTransport(sim))
    chopper.start()
    clock.sleep(10)                     # ten simulated seconds, instantly
    chopper.readings()["locked"]        # True
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Tuple

from .blades import BLADES
from .errors import TransportError

SIM_PORT = "SIM"

# The simulator as a device in a list of choppers (the CLI's discover, the web
# API's /api/devices), beside the ones find_choppers() reports.
SIM_DEVICE = {"port": "sim", "serial": "", "description": "simulated MC2000B (no hardware)",
              "vid": None, "pid": None, "sim": True}

IDN = "THORLABS MC2000B Optical Chopper vers 4.16 SIMULATED"

# This unit as found on 2026-11-02 (the transcript's last section).
RIG_SETTINGS: Dict[str, int] = {
    "blade": 6, "freq": 258, "phase": 0, "nharmonic": 1, "dharmonic": 1, "ref": 1,
    "output": 2, "intensity": 9, "verbose": 0, "oncycle": 50, "enable": 0,
}

# What "restore" puts back. Not measured, and never will be on the rig: restore
# is never sent to its chopper.
FACTORY_SETTINGS: Dict[str, int] = dict(RIG_SETTINGS, freq=100, ref=0, output=0, intensity=10)

# The "?" listing exactly as firmware 4.16 prints it, one line each (918 bytes
# with its echo and prompt). A real TAB follows each command.
COMMAND_LIST = (
    "Commands:",
    "",
    "?\t- Get Commands Query",
    "id?\t- Get Identification",
    "freq\t- Set Frequency",
    "freq?\t- Get Frequency",
    "refoutfreq?\t- Get Ref Out Frequency",
    "blade\t- Set Blade Type",
    "blade?\t- Get Blade Type",
    "nharmonic\t- Set Harmonic Multiplier",
    "nharmonic?\t- Get Harmonic Multiplier",
    "dharmonic\t- Set Harmonic Divider",
    "dharmonic?\t- Get Harmonic Divider",
    "phase\t- Set Phase",
    "phase?\t- Get Phase",
    "enable\t- Set Enable",
    "enable?\t- Get Enable",
    "ref\t- Set Reference (blade dependent argument)",
    "ref?\t- Get Reference (blade dependent argument)",
    "output\t- Set Ref Output (blade dependent argument)",
    "output?\t- Get Ref Output (blade dependent argument)",
    "intensity\t- Set Display Intensity",
    "intensity?\t- Get Display Intensity",
    "input?\t- Get Reference Frequency",
    "verbose?\t- Get Verbose",
    "verbose\t- Set Verbose",
    "locked?\t- Get Locked",
    "restore\t- Restore",
    "text\t- Set Language",
    "oncycle?\t- Get adjustable blade duty on cycle (1-50%)",
    "oncycle\t- Set adjustable blade duty on cycle (1-50%)",
)

ERROR_PREFIX = "Command error> "

# Measured: truncation at 0-75 ms after the prompt, intact from 100 ms.
DEAF_WINDOW_S = 0.090

# The sets after which the firmware goes deaf (see SIM_ASSUMPTIONS for which of
# these are measured).
DEAF_AFTER = frozenset({"freq", "phase", "nharmonic", "dharmonic", "blade", "ref", "output",
                        "oncycle", "restore"})

# The user guide: only freq and phase change in run mode.
STANDBY_ONLY = frozenset({"blade", "ref", "output", "nharmonic", "dharmonic", "oncycle"})

SPIN_TAU_S = 0.6
COAST_TAU_S = 2.0
LOCK_TOLERANCE = 0.002

# EXT REF IN (user guide §12.2): TTL/CMOS, high > 2 V, low < 0.8 V, rated 0-5 V.
TTL_HIGH_MIN_V = 2.0
TTL_LOW_MAX_V = 0.8
INPUT_MAX_V = 5.0
INPUT_MIN_V = 0.0

# Long enough for any test to inspect, bounded so a simulated chopper that runs
# for days under the panel does not grow without end.
LOG_LINES = 20000

SIM_ASSUMPTIONS = (
    "A standby-only set (blade, ref, output, nharmonic, dharmonic, oncycle) while the blade "
    "runs is range-checked, then accepted with a bare prompt and ignored: the value reads "
    "back unchanged and no deaf window follows.",
    "Spin-up: the blade's speed approaches its target exponentially with a 0.6 s time "
    "constant; locked? reads 1 once the reference ring is within 0.2 % of its target (about "
    "4 s from standstill), and a locked PLL then holds the target exactly. A freq change while "
    "running unlocks it until it re-locks the same way; a phase change does not unlock it. "
    "enable=1 clears the latched locked? at once (the latch surviving a stop is measured; "
    "its clearing at a start is not).",
    "Stopping: the blade coasts down with a 2 s time constant. That refoutfreq? reads 0 at "
    "once in standby is measured.",
    "EXT modes with no valid reference at EXT REF IN (no signal, or levels that are not TTL: "
    "high below 2.0 V or low above 0.8 V): the blade spins down and locked? reads 0.",
    "EXT modes where f_ext x N / D is outside the reference ring's range: the blade runs at "
    "the nearest end of the range and never locks.",
    "input? and refoutfreq? answer in whole hertz. In INT modes input? is the internal "
    "reference, latched: measured 11-02 as 0 at power-on before any run, 100 and then 150 "
    "while running (a retune), and 150 held after the stop; DG822 CH2 was off throughout. "
    "(An earlier reading of 258 was that latch, left by a spin at 258 Hz, not CH2.) In EXT "
    "modes it is ASSUMED to measure EXT REF IN, and that it reads it in standby too. "
    "refoutfreq? measured: 0 in standby, the inner ring's frequency while running on "
    "INNER (100, 150).",
    "refoutfreq? while running: TARGET is the synthesizer's frequency (freq, or f_ext x N / D "
    "in EXT modes); ACTUAL, OUTER and INNER are the measured chopping frequency of that ring; "
    "SUM and DIFF are inner + outer and |outer - inner|.",
    "freq= is accepted in EXT modes too, range-checked against the reference ring, and has no "
    "effect until an INT mode.",
    "Changing ref between rings KEEPS THE BLADE'S SPEED and rescales freq (measured 11-02: "
    "INT-INNER 258 -> INT-OUTER reads 2580), then clamps it into the new ring's range; "
    "changing blade keeps the ref and output codes the new blade has (else 0) and clamps freq "
    "the same way.",
    "The deaf window lasts 90 ms from the prompt (measured only as truncating at 75 ms and not "
    "at 100 ms). It opens after every accepted set of freq, phase and dharmonic (measured), "
    "nharmonic (measured as 'sometimes'; always here), blade, ref, output, oncycle and restore "
    "(not measured; assumed stored the same way); not after intensity (measured), enable, "
    "verbose or text (assumed). A refused set opens none.",
    "Bytes that arrive in the deaf window are acted on when it closes, so their reply comes "
    "then. The first two bytes of whatever arrives are kept and the rest lost; if more than "
    "two arrived, a line ends after the kept bytes (measured: 'freq?' -> 'fr'). A CR among "
    "the two kept ends a line of its own, so the driver's two-byte probe '#<CR>' arrives "
    "whole, and a bare CR then 'freq?' leaves two lines, '' and 'f'.",
    "Replies are instant; the hardware takes 15-30 ms per query and 184 ms for enable=0.",
    "enable= and verbose= take any integer and any nonzero value means on (measured for "
    "enable=2 only); intensity takes 1-10 and oncycle 1-50 on every blade (from the manual; "
    "oncycle? read 50 on blade 6); blade takes 0-14 and refuses others with "
    "CMD_ARG_RANGE_ERR; a leading '+' is CMD_ARG_INVALID, leading zeros are accepted; an "
    "integer of any length is range-checked as its value (the firmware's integer may "
    "overflow instead).",
    "Whitespace inside a set ('freq=258 ', 'freq= 258') is CMD_ARG_INVALID here; whitespace "
    "was measured only on queries, where it is CMD_NOT_DEFINED.",
    "The probe line '#' is CMD_NOT_DEFINED, and a partial line it completes is refused like "
    "any line with trailing junk ('enable=1#' CMD_ARG_INVALID, as 'freq=258.5' is; 'res#' "
    "CMD_NOT_DEFINED, as 'freq? ' is). What firmware 4.16 answers to '#' is not measured: "
    "the driver accepts any error code under the echo '#'.",
    "Only CR ends a line; LF is an ordinary character, so a line with one is CMD_NOT_DEFINED.",
    "verbose=1: the sim sends 'STATUS RUN', 'STATUS STANDBY', 'STATUS LOCKED' and 'STATUS "
    "UNLOCKED' lines (each ending in CR, no prompt) when those change. The real format and "
    "triggers are unknown; only that verbose mode sends unsolicited messages is from the "
    "manual.",
    "restore puts back FACTORY_SETTINGS (freq 100, ref 0, output 0, intensity 10, the rest as "
    "on the rig) and stops the motor; text=N takes any integer. Neither is ever sent to the "
    "rig's chopper, so neither will be measured.",
    "Queries and forms the listing does not have (text?, restore?, restore=N) are "
    "CMD_NOT_DEFINED.",
    "locked? reads 0 from power-up until the first lock (measured 0 in standby, but whether "
    "that unit had run since power-up is not known).",
)

_SETTERS = frozenset({"freq", "blade", "nharmonic", "dharmonic", "phase", "enable", "ref",
                      "output", "intensity", "verbose", "oncycle", "text"})
_PLAIN_QUERIES = frozenset({"freq", "blade", "nharmonic", "dharmonic", "phase", "enable", "ref",
                            "output", "intensity", "verbose", "oncycle"})
_FIXED_RANGES = {"phase": (0, 360), "nharmonic": (1, 15), "dharmonic": (1, 15),
                 "intensity": (1, 10), "oncycle": (1, 50), "blade": (0, 14)}
_INTEGER = re.compile(r"-?[0-9]+")
_CR = 0x0D
_POLL_S = 0.005


class _Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ManualClock:
    """A clock that moves only when something sleeps on it.

    Give it to SimMC2000B as ``clock``: the sim, its SimTransport and a driver
    on that transport then all wait on it, and waiting costs no real time.
    Thread-safe; threads that sleep on it concurrently each move it on.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self._now += max(0.0, float(seconds))


class SimMC2000B:
    """The firmware: bytes in through receive(), bytes out through transmit().

    ``settings`` is live: read it to see what the chopper holds (change it with
    commands). ``lines`` is every line the firmware acted on, as it received
    them; ``truncated`` the ones the deaf window cut short; ``forbidden`` every
    restore or text it carried out; ``input_faults`` every time EXT REF IN was
    driven outside its 0-5 V rating.
    """

    IDN = IDN

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Optional[Callable[[float], None]] = None,
                 external: Optional[Callable[[], dict]] = None,
                 deaf_window: float = DEAF_WINDOW_S,
                 settings: Optional[Dict[str, int]] = None) -> None:
        self.clock = clock
        # A clock that moves only when told (ManualClock) has to be moved by the
        # waiting itself, or a read that waits for a reply would wait forever.
        self.sleep = sleep or getattr(clock, "sleep", None) or time.sleep
        self.external = external
        self.deaf_window = float(deaf_window)
        self.settings: Dict[str, int] = dict(RIG_SETTINGS)
        unknown = set(settings or ()) - set(RIG_SETTINGS)
        if unknown:
            raise ValueError(f"not MC2000B settings: {', '.join(sorted(unknown))}")
        self.settings.update(settings or {})
        self.lines: Deque[str] = deque(maxlen=LOG_LINES)
        self.truncated: Deque[str] = deque(maxlen=LOG_LINES)
        self.forbidden: List[str] = []
        self.input_faults: List[str] = []
        self._lock = threading.RLock()
        self._t = clock()
        self._line = bytearray()
        self._out = bytearray()
        self._deaf_until: Optional[float] = None
        self._kept = bytearray()
        self._overrun = False
        self._rev = 0.0             # blade speed, revolutions per second
        self._live = False          # locked, while enabled
        self._latch = False         # what locked? reads in standby
        self._ext_hz = 0.0          # EXT REF IN as the input measures it (0: no valid signal)
        self._input_latch = 0.0     # what input? reads: 0 from power-on until the first run
        self._faults_now: Tuple[str, ...] = ()
        self._sample_external()

    # -- the wire -------------------------------------------------------------
    def receive(self, data: bytes) -> None:
        """Bytes from the host, all arriving at one instant."""
        with self._lock:
            now = self.clock()
            self._advance(now)
            for byte in bytes(data):
                if self._deaf_until is not None and now < self._deaf_until:
                    if len(self._kept) < 2:
                        self._kept.append(byte)
                    else:
                        self._overrun = True
                else:
                    self._take(byte, now)

    def transmit(self, limit: Optional[int] = None) -> bytes:
        """Bytes for the host: all that are waiting, or at most ``limit``."""
        with self._lock:
            self._advance(self.clock())
            n = len(self._out) if limit is None else max(0, min(int(limit), len(self._out)))
            data = bytes(self._out[:n])
            del self._out[:n]
            return data

    # -- fault injection --------------------------------------------------------
    def deafen(self, seconds: Optional[float] = None) -> None:
        """Go deaf now, as after a stored set (``deaf_window`` unless ``seconds``)."""
        with self._lock:
            now = self.clock()
            self._advance(now)
            self._go_deaf(now, self.deaf_window if seconds is None else float(seconds))

    def inject(self, data: bytes) -> None:
        """Put bytes on the line to the host, as a stray or late reply would."""
        with self._lock:
            self._out += bytes(data)

    # -- receiving --------------------------------------------------------------
    def _take(self, byte: int, now: float) -> None:
        if byte == _CR:
            line = bytes(self._line)
            self._line.clear()
            self._execute(line, now)
        else:
            self._line.append(byte)

    def _go_deaf(self, now: float, seconds: float) -> None:
        until = now + seconds
        self._deaf_until = until if self._deaf_until is None else max(self._deaf_until, until)

    def _advance(self, now: float) -> None:
        while self._deaf_until is not None and now >= self._deaf_until:
            closed = self._deaf_until
            self._integrate(closed)
            self._deaf_until = None
            kept, overrun = bytes(self._kept), self._overrun
            self._kept.clear()
            self._overrun = False
            for byte in kept:
                self._take(byte, closed)
            if overrun and self._line:
                # More arrived than the two bytes kept: the firmware ends the line
                # there, which is how "freq?" came back as "fr".
                self.truncated.append(self._line.decode("latin-1"))
                self._take(_CR, closed)
        self._integrate(now)

    def _execute(self, line: bytes, now: float) -> None:
        text = line.decode("latin-1")
        self.lines.append(text)
        try:
            payload = self._command(text, now)
        except _Refused as exc:
            payload = ERROR_PREFIX + exc.code
        out = line + b"\r"
        if payload is not None:
            out += payload.encode("latin-1") + b"\r"
        self._out += out + b"> "

    def _command(self, text: str, now: float) -> Optional[str]:
        if text == "?":
            return "\r".join(COMMAND_LIST)
        if text.endswith("?"):
            value = self._query(text[:-1])
            if value is None:
                raise _Refused("CMD_NOT_DEFINED")
            return value
        if text == "restore":
            self._restore(now)
            return None
        word, eq, arg = text.partition("=")
        if not eq or word not in _SETTERS:
            raise _Refused("CMD_NOT_DEFINED")
        if not _INTEGER.fullmatch(arg):
            raise _Refused("CMD_ARG_INVALID")
        self._set(word, int(arg), now)
        return None

    # -- the firmware's settings ------------------------------------------------
    def _query(self, word: str) -> Optional[str]:
        s = self.settings
        if word == "id":
            return self.IDN
        if word in _PLAIN_QUERIES:
            return str(s[word])
        if word == "refoutfreq":
            return _whole_hz(self._refout())
        if word == "input":
            return _whole_hz(self._input_hz())
        if word == "locked":
            return "1" if (self._live if s["enable"] else self._latch) else "0"
        return None

    def _range(self, word: str) -> Tuple[int, int]:
        b = BLADES[self.settings["blade"]]
        if word == "freq":
            lo, hi = b.freq_range(self.settings["ref"])
            return int(lo), int(hi)
        if word == "ref":
            return 0, len(b.refs) - 1
        if word == "output":
            return 0, len(b.outputs) - 1
        return _FIXED_RANGES[word]

    def _set(self, word: str, n: int, now: float) -> None:
        s = self.settings
        if word == "enable":
            self._enable(n != 0)
            return
        if word == "verbose":
            s["verbose"] = 1 if n else 0
            return
        if word == "text":
            self.forbidden.append(f"text={n}")
            return
        lo, hi = self._range(word)
        if not lo <= n <= hi:
            raise _Refused("CMD_ARG_RANGE_ERR")
        if s["enable"] and word in STANDBY_ONLY:
            return
        b = BLADES.get(s["blade"]) if word == "ref" else None
        old_ring = b.ref_track(s["ref"]) if b is not None else None
        s[word] = n
        if old_ring is not None:
            # Measured 11-02 on the MC1F10HP: INT-INNER at 258 -> INT-OUTER reads
            # freq? 2580. The firmware keeps the blade's speed and rescales the
            # number to the new reference ring.
            new_ring = b.ref_track(n)
            if new_ring.slots != old_ring.slots:
                s["freq"] = int(round(s["freq"] * new_ring.slots / old_ring.slots))
        if word in ("blade", "ref"):
            self._fit()
        if word in DEAF_AFTER:
            self._go_deaf(now, self.deaf_window)

    def _fit(self) -> None:
        s = self.settings
        b = BLADES[s["blade"]]
        if s["ref"] >= len(b.refs):
            s["ref"] = 0
        if s["output"] >= len(b.outputs):
            s["output"] = 0
        lo, hi = b.freq_range(s["ref"])
        s["freq"] = int(min(max(s["freq"], lo), hi))

    def _enable(self, on: bool) -> None:
        was = bool(self.settings["enable"])
        self.settings["enable"] = 1 if on else 0
        if on and not was:
            self._live = False
            self._status("RUN")
        elif was and not on:
            # _latch stops following _live here: that is the stale locked?.
            self._status("STANDBY")

    def _restore(self, now: float) -> None:
        self.forbidden.append("restore")
        self._enable(False)
        self.settings.clear()
        self.settings.update(FACTORY_SETTINGS)
        self._go_deaf(now, self.deaf_window)

    def _status(self, event: str) -> None:
        if self.settings["verbose"]:
            self._out += f"STATUS {event}\r".encode("ascii")

    # -- the blade --------------------------------------------------------------
    def _reference_hz(self) -> float:
        """The frequency the PLL drives the reference ring to."""
        s = self.settings
        if BLADES[s["blade"]].is_external(s["ref"]):
            return self._ext_hz * s["nharmonic"] / s["dharmonic"]
        return float(s["freq"])

    def _input_hz(self) -> float:
        """What input? answers: the reference the PLL works from, latched.

        Measured 11-02 in INT-INNER: 0 at power-on before any run, the internal
        reference while running (100, then 150 after a retune), and the last
        value held after a stop (150; 258 after the first spin). In EXT modes
        it is taken to be the measured EXT REF IN frequency, which is NOT yet
        measured on hardware.
        """
        s = self.settings
        b = BLADES.get(s["blade"])                 # a test may set a blade the firmware lacks
        external = b is not None and s["ref"] < len(b.refs) and b.is_external(s["ref"])
        if external:
            # Assumed live (0 the moment the signal goes): not measured.
            self._input_latch = self._ext_hz
            return self._ext_hz
        if s["enable"]:
            self._input_latch = float(s["freq"])
        return self._input_latch

    def _target(self) -> Tuple[float, bool]:
        """(revolutions per second the motor heads for, whether the PLL can lock)."""
        s = self.settings
        if not s["enable"]:
            return 0.0, False
        ring = BLADES[s["blade"]].ref_track(s["ref"])
        f = self._reference_hz()
        if f <= 0:
            return 0.0, False
        if not ring.f_min <= f <= ring.f_max:
            return min(max(f, ring.f_min), ring.f_max) / ring.slots, False
        return f / ring.slots, True

    def _integrate(self, t: float) -> None:
        dt = t - self._t
        if dt < 0:
            return
        self._t = t
        self._sample_external()
        target, lockable = self._target()
        on = bool(self.settings["enable"])
        if dt > 0:
            tau = SPIN_TAU_S if on else COAST_TAU_S
            self._rev = target + (self._rev - target) * math.exp(-dt / tau)
        locked = on and lockable and abs(self._rev - target) <= LOCK_TOLERANCE * target
        if locked:
            self._rev = target
        if on:
            if locked != self._live:
                self._status("LOCKED" if locked else "UNLOCKED")
            self._live = locked
            self._latch = locked

    def _refout(self) -> float:
        s = self.settings
        if not s["enable"]:
            return 0.0
        b = BLADES[s["blade"]]
        name = b.output_name(s["output"])
        if name == "TARGET":
            return self._reference_hz()
        ring = {t.name: self._rev * t.slots for t in b.tracks}
        if name == "ACTUAL":
            return ring["single"]
        if name == "SUM":
            return ring["inner"] + ring["outer"]
        if name == "DIFF":
            return abs(ring["outer"] - ring["inner"])
        return ring[name.lower()]

    def _sample_external(self) -> None:
        if self.external is None:
            self._ext_hz = 0.0
            return
        try:
            source = self.external() or {}
            freq = float(source.get("frequency") or 0.0)
            high = float(source.get("high_v", 0.0))
            low = float(source.get("low_v", 0.0))
        except Exception:
            self._ext_hz = 0.0
            return
        faults = []
        if high > INPUT_MAX_V:
            faults.append(f"EXT REF IN driven to {high:.2f} V, above the {INPUT_MAX_V:g} V it is "
                          f"rated for: sustained over-voltage degrades or damages the unit")
        if low < INPUT_MIN_V:
            faults.append(f"EXT REF IN driven to {low:.2f} V, below the {INPUT_MIN_V:g} V it is "
                          f"rated for: sustained under-voltage degrades or damages the unit")
        self.input_faults.extend(f for f in faults if f not in self._faults_now)
        self._faults_now = tuple(faults)
        ttl = high >= TTL_HIGH_MIN_V and low <= TTL_LOW_MAX_V
        self._ext_hz = freq if ttl and freq > 0 else 0.0


def _whole_hz(hz: float) -> str:
    return str(int(round(hz)))


class SimTransport:
    """The simulator behind the Transport interface of mc2000b.transport.

    Duck-typed (it does not import transport.py). It also carries the sim's
    ``clock`` and ``sleep``, which the driver waits on: a simulated deaf window
    and the settle that guards against it then run on one time base. ``writes``
    is every write, as sent.
    """

    backend = "sim"

    def __init__(self, sim: Optional[SimMC2000B] = None, *, name: str = SIM_PORT,
                 max_read: Optional[int] = None) -> None:
        self.sim = sim if sim is not None else SimMC2000B()
        self.name = name
        self.max_read = max_read
        self.writes: Deque[bytes] = deque(maxlen=LOG_LINES)
        self._closed = False

    @property
    def clock(self) -> Callable[[], float]:
        return self.sim.clock

    def sleep(self, seconds: float) -> None:
        self.sim.sleep(seconds)

    def write(self, data: bytes) -> None:
        self._check_open()
        self.writes.append(bytes(data))
        self.sim.receive(data)

    def read(self, timeout: float) -> bytes:
        self._check_open()
        waited = 0.0
        while True:
            data = self.sim.transmit(self.max_read)
            if data:
                return data
            step = min(_POLL_S, float(timeout) - waited)
            if step <= 1e-9:
                return b""
            self.sim.sleep(step)
            waited += step

    def reset_input(self) -> None:
        self._check_open()
        self.sim.transmit()

    def close(self) -> None:
        self._closed = True

    def _check_open(self) -> None:
        if self._closed:
            raise TransportError(f"{self.name} is closed")
