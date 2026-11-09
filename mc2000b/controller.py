"""The chopper as the DAQ holds it: one Chopper, which never raises at the lifecycle.

    from mc2000b import Chopper

    chopper = Chopper("auto")            # or "COM9", or "sim"; opens nothing yet
    if chopper.connect():                # False, with chopper.error saying why
        chopper.apply({"frequency": 300})
        chopper.start(wait_lock=10)
        print(chopper.describe())        # MC1F10HP running, chopping at 300 Hz on the
                                         # inner ring (INT-INNER), locked; REF OUT 300 Hz
    chopper.close()

The CLI, the web page and the xsphere-daq panel each hold one. Constructing it
opens nothing, so the panel can build it before its lifespan runs. connect(),
disconnect(), close() and state() never raise: no chopper, a port in use or an
unplugged cable become ``connected: false`` and an ``error`` that says why. The
actions (start, stop, apply, set_blade) raise ChopperError subclasses for the
caller to show: NotAllowed for a refusal made before anything was sent,
CommandError when the chopper refused, TransportError when the link is gone (and
the Chopper has then disconnected).

``port`` is ``"auto"`` (find_choppers(): exactly one MC2000B on USB, else a
reason), ``"sim"`` (the simulator, which is handed ``external``, a callable
describing what drives its EXT REF IN; see mc2000b.sim) or a port name such as
``"COM9"``. ``sim`` hands in a SimMC2000B to use instead of a new one.
``timeout`` is the driver's wait for each reply, the connect handshake included.

state() is the dict the web API returns, with exactly STATE_KEYS. It is cached
and coalesced: callers within ``max_age`` of the last read share it, so many
browser tabs cost the serial link one read. The readings are re-read every
max_age; the settings change only when someone sets them (here, or at the
front panel), so they are re-read every SETTINGS_EVERY_S, and every set keeps
them current in between.

``locked`` in STATE is more than the raw locked?, which latches across a stop
and has not been measured clearing at a start: it needs the blade running and
REF OUT reading what a locked blade gives in its REF OUT mode (a blade still
spinning up reads low). wait_locked() also wants it held for LOCK_HOLD_S.

``blade.beam_ring`` names the ring that chops the beam: on the MC1F10HP the
inner one, whatever the reference ring is. In INT-OUTER the frequency is the
outer ring's and the beam is chopped at a tenth of it, so describe() and the
notes from apply() give the beam's rate, not just the frequency setting.

Closing does not stop the blade. The chopper is a stand-alone instrument that
holds its own lock, and a CLI command that exits or a page that closes must
not change the light on the experiment. (The xsphere-daq panel stops the blade
on its own shutdown, before it closes: its call, made in its panel.py.)
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Dict, List, Optional

from .blades import blade
from .driver import MC2000B, SETTLE_S, STANDBY_ONLY, code_of, validate
from .errors import ChopperError, NotAllowed, NotInStandby, TransportError
from .sim import SIM_PORT

# -- nudge ------------------------------------------------------------------
# How long Controller.nudge runs the motor. Not an angle, and it cannot be one:
# see that method for why. The floor is the firmware's deaf window, below which
# the stop command would be truncated and the blade left spinning.
NUDGE_MIN_S = SETTLE_S
NUDGE_DEFAULT_S = 0.25
NUDGE_MAX_S = 2.0

log = logging.getLogger(__name__)

SETTINGS_EVERY_S = 5.0
LOCK_POLL_S = 0.2
# locked? may still read 1 from before a stop when the blade starts again (it
# latches), so wait_locked() wants the lock to hold this long.
LOCK_HOLD_S = 0.5
# How far REF OUT may be from what a locked blade gives, before locked? is not
# believed: whole-hertz readings, so at least 1 Hz. A blade spinning up from a
# stop is far outside this for most of the spin-up.
REFOUT_TOLERANCE = 0.02

STATE_KEYS = ("connected", "simulated", "port", "backend", "idn", "firmware", "error", "notes",
              "age_s", "running", "locked", "blade", "frequency", "reference", "output",
              "nharmonic", "dharmonic", "phase", "intensity", "oncycle", "ext_input_hz",
              "refout_hz", "chop_hz", "freq_range", "standby_only")

# apply()'s names for the firmware's settings, and the order they are sent in:
# the reference first, because it decides the ring whose range freq must fit.
_KEYWORDS = {"reference": "ref", "output": "output", "nharmonic": "nharmonic",
             "dharmonic": "dharmonic", "oncycle": "oncycle", "frequency": "freq",
             "phase": "phase", "intensity": "intensity"}
_NAMES = {keyword: name for name, keyword in _KEYWORDS.items()}
_NAMES["blade"] = "blade"
STANDBY_ONLY_KEYS = ("blade", "reference", "output", "nharmonic", "dharmonic", "oncycle")


def port_spec(port: Optional[str]) -> str:
    """``"auto"``, ``"sim"`` or a port name, as Chopper(port) understands it."""
    text = "" if port is None else str(port).strip()
    if text.lower() in ("", "auto"):
        return "auto"
    if text.lower() == "sim":
        return "sim"
    return text.upper() if text.lower().startswith("com") else text


def _reason(exc: BaseException) -> str:
    return str(exc) if isinstance(exc, ChopperError) else f"{type(exc).__name__}: {exc}"


def _hz(value: float) -> str:
    return f"{round(float(value), 2):g}"


def _reword(exc: ChopperError, text: str) -> None:
    # The message changes and the class does not: the front ends map the class
    # to an exit code and an HTTP status.
    exc.args = (text,) + exc.args[1:]


def _explain_partial(exc: ChopperError, done: List[str], stopped: bool) -> None:
    """Say, in the error itself, what an apply() that failed part way left behind."""
    parts = []
    if done:
        parts.append("already changed before it: " + ", ".join(_NAMES[kw] for kw in done))
    if stopped:
        parts.append("the blade was stopped for the change and is LEFT STOPPED: start it "
                     "again once the settings are what you want")
    if parts:
        _reword(exc, f"{exc}; " + "; ".join(parts))


def _locked_refout(b, output: int, f_ref: float, chop: Dict[str, float]) -> float:
    """What refoutfreq? reads with the blade locked, in REF OUT mode ``output``.

    TARGET is the synthesizer and says nothing about the blade's speed; every
    other mode is a ring as it chops (mc2000b.sim.SIM_ASSUMPTIONS: the spin in
    tests/test_hardware.py is what checks it on the unit).
    """
    name = b.output_name(output)
    if name == "TARGET":
        return f_ref
    if name == "ACTUAL":
        return chop["single"]
    if name == "SUM":
        return chop["inner"] + chop["outer"]
    if name == "DIFF":
        return abs(chop["outer"] - chop["inner"])
    return chop[name.lower()]


def _ring_notes(before: Dict[str, int], after: Dict[str, int], plan: Dict[str, int]) -> List[str]:
    """What a change of reference did to the frequency and to the beam's chopping rate."""
    notes = []
    if "freq" not in plan and after.get("freq") not in (None, before["freq"]):
        notes.append(f"the chopper moved the frequency from {before['freq']} to "
                     f"{after['freq']} Hz to fit the new reference ring")
    if "ref" not in plan:
        return notes
    b = blade(after["blade"])
    beam = b.beam_ring
    old, new = b.ref_track(before["ref"]), b.ref_track(after["ref"])
    if not beam or beam == "single" or old.name == new.name:
        return notes
    if b.is_external(after["ref"]):
        if new.name == beam:
            notes.append(f"the reference ring is now the {beam} ring, which chops the beam: "
                         f"the beam is chopped at EXT REF IN x N/D")
        else:
            ratio = b.track(beam).slots / new.slots
            notes.append(f"the reference ring is now the {new.name} ring: it locks to EXT REF "
                         f"IN x N/D, and the beam ({beam} ring) is chopped at {ratio:g} x that")
        return notes
    now = b.chop_frequencies(after["ref"], after["freq"])[beam]
    was = ("" if b.is_external(before["ref"]) else
           f" (it was {_hz(b.chop_frequencies(before['ref'], before['freq'])[beam])} Hz)")
    notes.append(f"the frequency, {after['freq']} Hz, is now the {new.name} ring's: the beam "
                 f"({beam} ring) is chopped at {_hz(now)} Hz{was}")
    return notes


class Chopper:
    """One MC2000B for the DAQ. See the module docstring."""

    def __init__(self, port: Optional[str] = "auto", *,
                 external: Optional[Callable[[], dict]] = None, sim=None,
                 timeout: float = 1.0) -> None:
        self._spec = "sim" if sim is not None else port_spec(port)
        self.timeout = float(timeout)
        self._external = external
        self.sim = sim
        # _act: one action at a time. _io: one refresh at a time, which is what
        # coalesces state() callers. Always taken in that order.
        self._act = threading.RLock()
        self._io = threading.RLock()
        self._driver: Optional[MC2000B] = None
        self.error = ""
        self._readings: Optional[dict] = None
        self._readings_at: Optional[float] = None
        self._settings_at: Optional[float] = None
        self._stale = False
        #: One measured nudge: {"seconds", "freq", "degrees", "at"}. There is
        #: no position feedback in this instrument, so until something measures
        #: a nudge there is no honest way to ask it for an angle.
        self.nudge_cal: Optional[dict] = None

    # -- what it is -------------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._driver is not None

    @property
    def simulated(self) -> bool:
        d = self._driver
        return d.backend == "sim" if d is not None else self._spec == "sim"

    @property
    def driver(self) -> Optional[MC2000B]:
        """The driver underneath while connected, else None: for one-off
        exchanges (tests, the CLI's selftest) that the Chopper has no verb for."""
        return self._driver

    @property
    def spec(self) -> str:
        """What connect() opens: "auto", "sim" or a port name."""
        return self._spec

    @property
    def port(self) -> str:
        d = self._driver
        if d is not None:
            return d.port
        return SIM_PORT if self._spec == "sim" else self._spec

    # -- lifecycle: never raises ------------------------------------------------
    def connect(self, port: Optional[str] = None) -> bool:
        """Open the chopper (``port`` switches to another one first). True when it
        answers; False, with ``error`` saying why, when it cannot be reached."""
        with self._act, self._io:
            try:
                if port is not None and port_spec(port) != self._spec:
                    self._drop()
                    self._spec = port_spec(port)
                if self._driver is not None:
                    return True
                transport = self._open()
                try:
                    driver = MC2000B(transport, timeout=self.timeout)
                except BaseException:
                    try:
                        transport.close()
                    except Exception:
                        pass
                    raise
                self._driver = driver
                self._settings_at = driver.clock()
                self._readings = driver.readings()
                self._readings_at = driver.clock()
                self.error = ""
                log.info("chopper connected on %s: %s", driver.port, driver.idn)
                return True
            except Exception as exc:
                self._drop()
                self.error = _reason(exc)
                log.warning("chopper not connected: %s", self.error)
                return False

    def disconnect(self) -> None:
        """Release the port. The blade keeps doing what it was doing."""
        try:
            with self._act, self._io:
                if self._driver is not None:
                    self._drop()
                    self.error = "disconnected"
        except Exception as exc:
            log.warning("chopper disconnect: %s", _reason(exc))

    def close(self) -> None:
        """The lifecycle's name for disconnect()."""
        self.disconnect()

    def state(self, refresh: bool = True, max_age: float = 0.5) -> dict:
        """The chopper's STATE (STATE_KEYS), read again if older than ``max_age``."""
        try:
            with self._io:
                d = self._driver
                if refresh and d is not None and (self._readings_at is None or self._stale
                                                  or d.clock() - self._readings_at >= max_age):
                    self._refresh(d)
                return self._snapshot()
        except Exception as exc:
            if isinstance(exc, ChopperError):
                log.warning("chopper state unreadable: %s", exc)
            else:
                log.exception("chopper state failed")
            reason = f"the chopper's state could not be read: {_reason(exc)}"
            # Dropped, not kept: a blank connected:false over a driver still
            # holding the port would make connect() answer True without trying,
            # and leave the port held by a link nothing can use.
            try:
                with self._io:
                    if self._driver is not None:
                        self._drop()
                    self.error = reason
            except Exception:
                pass
            return self._blank(reason)

    # -- actions: raise ChopperError --------------------------------------------
    def start(self, wait_lock: float = 0.0) -> dict:
        """Start the blade; with ``wait_lock``, wait up to that many seconds for the lock.

        A blade that is already running is left alone: what firmware 4.16 does with
        enable=1 while it runs has not been measured, and a PLL that re-acquires
        would cost the experiment its chopping for seconds."""
        notes = []
        with self._act:
            d = self._need()
            if self._run(d.readings)["enabled"]:
                notes.append("already running: left as it was")
            else:
                self._run(d.start)
        if wait_lock and wait_lock > 0 and not self.wait_locked(wait_lock):
            notes.append(f"not locked within {wait_lock:g} s")
        return self._after(notes)

    def stop(self) -> dict:
        with self._act:
            self._run(self._need().stop)
        return self._after([])

    def slot_geometry(self) -> dict:
        """Degrees per slot on the ring the reference is set to, and half of it.

        The MC1F10HP's inner ring has 10 slots, so one slot period is 36 deg
        and the step from "blocked" to "clear" is half of that, 18 deg. That
        18 is the number a nudge is usually trying to hit.
        """
        d = self._driver
        if d is None:
            return {}
        try:
            s = d.last_settings
            b = blade(int(s["blade"]))
            track = b.ref_track(int(s["ref"]))
        except Exception:
            return {}
        per_slot = 360.0 / track.slots
        return {"ring": track.name, "slots": track.slots,
                "degrees_per_slot": per_slot,
                "degrees_blocked_to_clear": per_slot / 2.0,
                "min_rev_per_s": track.f_min / track.slots,
                "max_rev_per_s": track.f_max / track.slots}

    def calibrate_nudge(self, seconds: float, freq: int, degrees: float) -> dict:
        """Record how far one measured nudge actually turned the blade.

        There is no position feedback in this instrument, so the only way to
        know what a nudge does is to measure one. The rig already has the means:
        REF OUT is cabled to PicoScope input E and pulses once per slot of the
        ring ``output`` selects, so counting edges across a nudge gives the
        travel — 36 deg per edge on the MC1F10HP's inner ring, 3.6 deg on its
        outer. Measure once, record it here, and :meth:`nudge` can then be
        asked for an angle instead of a duration.

        The scaling from that one point is LINEAR and therefore approximate:
        most of a short pulse is spent accelerating, so twice the duration is
        rather more than twice the travel. It is good enough to get a beam
        unblocked and is always reported as an estimate.
        """
        d = float(degrees)
        if not d > 0:
            raise ValueError("a calibration needs a positive measured angle")
        s = float(seconds)
        if not NUDGE_MIN_S <= s <= NUDGE_MAX_S:
            raise ValueError(f"the calibrating nudge must be "
                             f"{NUDGE_MIN_S:g}-{NUDGE_MAX_S:g} s")
        self.nudge_cal = {"seconds": s, "freq": int(freq), "degrees": d,
                          "at": time.time()}
        return dict(self.nudge_cal)

    def nudge(self, seconds: Optional[float] = None, *,
              freq: Optional[int] = None,
              degrees: Optional[float] = None) -> dict:
        """Pulse the motor briefly to move a stopped blade off where it sits.

        Two knobs, which are the only two the instrument offers:

        ``seconds``
            how long the motor is driven. The floor is the firmware's deaf
            window (:data:`NUDGE_MIN_S`); below it the stop command would be
            truncated and the blade left spinning.
        ``freq``
            how hard it is pushed: the speed the motor is told to reach during
            the pulse, in the reference ring's chopping Hz. Lower is gentler —
            less acceleration, so less travel for the same duration. Defaults
            to the ring's minimum, the gentlest the controller allows, which
            on the MC1F10HP's inner ring is 20 Hz = 2 rev/s. The configured
            frequency is put back afterwards, always.

        ``degrees`` asks for an angle instead, which works only once
        :meth:`calibrate_nudge` has been given a measured point — see there.

        Firmware 4.16 has **no position command** — no jog, no move-to-angle,
        no readout of where the blade is (see the command list in
        docs/transcripts/fw-4.16.md; ``phase`` shifts REF OUT's timing while
        the blade RUNS and does nothing to a stopped one). The motor is a
        spindle driven at a frequency, not a positioner. So the only way to
        move a stopped blade is to run it for a moment and let it coast.

        So an angle can be *measured*, never *commanded*, and three numbers
        set what is achievable:

        - The motor's slowest setting is 2 rev/s (blades.py: every range is
          the track's slots x 2-100 rev/s), i.e. 720 deg/s. At that speed
          18 deg — the MC1F10HP's blocked-to-clear step — is 25 ms.
        - The firmware goes deaf for ~75-100 ms after it stores a set, so the
          shortest ``enable=1`` ... ``enable=0`` this driver can send is
          :data:`~mc2000b.driver.SETTLE_S` (150 ms). That is the quantum: no
          smaller nudge exists.
        - But the blade does not reach 2 rev/s in 150 ms — most of so short a
          pulse is spent accelerating, and the blade coasts after the stop. How
          far it actually goes is motor dynamics, not arithmetic, and the only
          honest way to know is to measure it.

        Which the rig can: REF OUT is cabled to PicoScope input E and pulses
        once per slot of whichever ring ``output`` selects — 36 deg per edge on
        the MC1F10HP's inner ring, 3.6 deg on its outer. Count edges across one
        nudge, hand the result to :meth:`calibrate_nudge`, and ``degrees`` works
        from then on (linearly scaled from that point, so always an estimate).

        Until then it is a **re-roll**: the blade lands somewhere else. On a
        10-slot ring at about half open, roughly every other nudge clears a
        blocked beam; two or three settle it. Nudge, look, nudge again.

        Refuses while the blade is already running: a nudge means nothing
        then, and ``enable=1`` on a running PLL is unmeasured (see
        :meth:`start`). Leaves the blade stopped.
        """
        estimate = None
        if degrees is not None:
            cal = self.nudge_cal
            if not cal:
                raise ValueError(
                    "this chopper has no nudge calibration, so an angle cannot "
                    "be turned into a pulse: there is no position feedback to "
                    "derive one from. Nudge by duration, measure how far it "
                    "actually went (REF OUT on PicoScope input E pulses once "
                    "per slot), then POST that to /api/nudge/calibrate.")
            want = float(degrees)
            if not want > 0:
                raise ValueError("degrees must be positive: a nudge has no direction")
            dwell = cal["seconds"] * want / cal["degrees"]
            if freq is None:
                freq = cal["freq"]
            estimate = want
            if not NUDGE_MIN_S <= dwell <= NUDGE_MAX_S:
                raise ValueError(
                    f"{want:g} deg works out as a {dwell:.3f} s pulse, outside the "
                    f"{NUDGE_MIN_S:g}-{NUDGE_MAX_S:g} s a nudge may be. The "
                    f"shortest pulse this firmware accepts already moves the "
                    f"blade about {cal['degrees'] * NUDGE_MIN_S / cal['seconds']:.0f} "
                    f"deg, which is the finest step there is.")
        else:
            try:
                dwell = float(NUDGE_DEFAULT_S if seconds is None else seconds)
            except (TypeError, ValueError):
                raise ValueError(f"nudge seconds must be a number, got {seconds!r}")
            if not (NUDGE_MIN_S <= dwell <= NUDGE_MAX_S):
                raise ValueError(
                    f"a nudge is {NUDGE_MIN_S:g}-{NUDGE_MAX_S:g} s; "
                    f"{seconds!r} is outside that. Below {NUDGE_MIN_S:g} s the "
                    f"firmware's deaf window swallows the stop command; above "
                    f"{NUDGE_MAX_S:g} s it is not a nudge, it is a run.")
            cal = self.nudge_cal
            if cal:
                estimate = cal["degrees"] * dwell / cal["seconds"]

        notes = []
        with self._act:
            d = self._need()
            if self._run(d.readings)["enabled"]:
                raise ChopperError(
                    "the blade is running: stop it before nudging. A nudge "
                    "moves a STOPPED blade off a position that blocks the beam.")
            before = self._run(d.settings)
            kept = int(before.get("freq", 0))

            # "How hard": the speed the motor aims for during the pulse. The
            # ring's own minimum is the gentlest the controller will take.
            push = freq
            if push is None:
                try:
                    b = blade(int(before["blade"]))
                    push = int(b.freq_range(int(before["ref"]))[0])
                except Exception:
                    push = kept
            push = int(push)
            if push != kept:
                validate("freq", push, self._run(d._rules_for, "freq"))

            restore_needed = push != kept and kept > 0
            if push != kept:
                self._run(d.set_frequency, push)
            try:
                self._run(d.start)
                try:
                    # The driver's sleep, not time.sleep: a ManualClock test
                    # then measures simulated seconds, as every other wait here.
                    d.sleep(dwell)
                finally:
                    # Always, even if the wait was interrupted: a blade left
                    # spinning because a nudge was cancelled is the one outcome
                    # this must never produce.
                    self._run(d.stop)
            finally:
                # And the operator's chopping frequency goes back, whatever
                # happened: a nudge must not quietly retune the experiment.
                if restore_needed:
                    try:
                        self._run(d.set_frequency, kept)
                    except ChopperError as exc:
                        notes.append(f"could not put the frequency back to "
                                     f"{kept} Hz: {exc}")

            how = (f"nudged {dwell:g} s at {push} Hz"
                   + (f" (frequency put back to {kept} Hz)" if restore_needed else ""))
            if estimate is not None:
                notes.append(
                    f"{how} — about {estimate:.0f} deg by the calibration "
                    f"({self.nudge_cal['degrees']:g} deg measured at "
                    f"{self.nudge_cal['seconds']:g} s). An estimate, not a "
                    f"commanded angle: look at the beam.")
            else:
                notes.append(
                    f"{how} — the blade has moved, by an amount nothing here "
                    f"measured. Look at the beam; nudge again if still blocked, "
                    f"or calibrate once to get an angle out of this.")
        return self._after(notes)

    def apply(self, changes: dict, *, restart: bool = False) -> dict:
        """Change any of frequency, phase, reference, output, nharmonic, dharmonic,
        intensity, oncycle (a value of None leaves that one alone).

        Everything is checked before anything is sent, and only what differs from
        the chopper's present setting is sent. Standby-only settings while the
        blade runs are refused, naming them, unless ``restart``: then the blade is
        stopped, changed and started again, and the notes say so.

        When a set fails part way, the error says which settings had already
        changed, and a blade stopped for a restart is LEFT STOPPED: started
        again in a half-applied configuration it would chop at a rate nobody
        asked for (an EXT mode at the old N, say) while the caller saw only the
        error.
        """
        if not isinstance(changes, dict):
            raise NotAllowed(f"apply takes a dict of settings, not {type(changes).__name__}")
        notes: List[str] = []
        with self._act:
            d = self._need()
            current = self._run(d.settings)
            plan = self._plan(changes, current)
            standby = [kw for kw in plan if kw in STANDBY_ONLY]
            stopped = False
            names = ", ".join(_NAMES[kw] for kw in standby)
            if current["enable"] and standby:
                if not restart:
                    verb = "changes" if len(standby) == 1 else "change"
                    raise NotInStandby(f"the blade is running and {names} {verb} only in "
                                       f"standby: stop it first, or apply with restart")
                self._run(d.stop)
                stopped = True
            done: List[str] = []
            try:
                for kw, value in plan.items():
                    self._run(d.set, kw, value)
                    done.append(kw)
            except ChopperError as exc:
                _explain_partial(exc, done, stopped)
                raise
            if stopped:
                try:
                    self._run(d.start)
                except ChopperError as exc:
                    _reword(exc, f"every setting was applied, but the blade could not be "
                                 f"started again: {exc}")
                    raise
                notes.append(f"stopped the blade to change {names} (standby only), then "
                             f"started it again")
            notes += _ring_notes(current, d.last_settings, plan)
        return self._after(notes)

    def commands(self) -> str:
        """The chopper's own command list (its "?" reply), one command per line."""
        with self._act:
            return self._run(self._need().commands)

    def clock(self) -> float:
        """Now, on the time base the chopper's waits run on (the simulator's own
        clock when simulated, so a ManualClock run measures simulated seconds)."""
        d = self._driver
        return d.clock() if d is not None else time.monotonic()

    def set_blade(self, index_or_model, *, confirm: bool) -> dict:
        """Tell the chopper which blade is mounted (standby only). ``confirm`` must
        be True: the setting has to match the blade physically on the head."""
        with self._act:
            sent = self._run(self._need().set_blade, index_or_model, confirm=confirm)
        return self._after([] if sent else ["the blade setting already was that blade: "
                                            "nothing sent"])

    def wait_locked(self, timeout: float) -> bool:
        """True once the blade runs locked and has stayed so for LOCK_HOLD_S; False
        if it stops, the link goes, or ``timeout`` seconds pass first. Holds no
        lock while it waits."""
        d = self._driver
        if d is None:
            return False
        deadline = d.clock() + max(0.0, float(timeout))
        since = None
        while True:
            st = self.state(refresh=True, max_age=LOCK_POLL_S / 2)
            if not st["connected"] or not st["running"]:
                return False
            now = d.clock()
            if not st["locked"]:
                since = None
            elif since is None:
                since = now
            elif now - since >= LOCK_HOLD_S:
                return True
            left = deadline - now
            if left <= 0:
                return False
            # At least a millisecond: a sleep too short to move a stepped clock
            # would leave ``left`` where it is, forever.
            d.sleep(max(min(LOCK_POLL_S, left), 0.001))

    def describe(self) -> str:
        """One line for logs and the AI. It leads with the rate the BEAM is chopped
        at (blade.beam_ring), which in INT-OUTER is not the frequency setting::

            MC1F10HP running, chopping at 258 Hz on the inner ring (INT-INNER), locked;
            REF OUT 258 Hz
            MC1F10HP standby, set to chop at 30 Hz on the inner ring (INT-OUTER: 300 Hz
            on the outer ring)
        """
        st = self.state()
        if not st["connected"]:
            return f"chopper unavailable: {st['error']}"
        b, ref = st["blade"], st["reference"]
        model, ring = b["model"], ref["ring"]
        harmonic = f"x {st['nharmonic']}/{st['dharmonic']}"
        # A dual blade chops two beams, one per ring: both rates are the answer.
        rings = [b["beam_ring"]] if b["beam_ring"] else list(st["chop_hz"])
        chopping = " and ".join(
            f"{_hz(st['chop_hz'][name])} Hz" + ("" if name == "single" else f" on the {name} ring")
            for name in rings)
        on_ring = "" if ring in rings else f" on the {ring} ring"
        source = ref["name"]
        if ref["external"]:
            source += f": EXT REF IN {_hz(st['ext_input_hz'])} Hz {harmonic}{on_ring}"
        elif on_ring:
            source += f": {st['frequency']} Hz{on_ring}"
        if st["running"]:
            lock = "locked" if st["locked"] else "not locked"
            text = (f"{model} running, chopping at {chopping} ({source}), {lock}; "
                    f"REF OUT {_hz(st['refout_hz'])} Hz")
        elif ref["external"]:
            on = "" if ring == "single" else f" on the {ring} ring"
            text = (f"{model} standby, set to follow EXT REF IN {harmonic}{on} ({ref['name']}); "
                    f"EXT REF IN {_hz(st['ext_input_hz'])} Hz")
        else:
            text = f"{model} standby, set to chop at {chopping} ({source})"
        return text + (" (simulated)" if st["simulated"] else "")

    # -- inside -------------------------------------------------------------------
    def _open(self):
        if self._spec == "sim":
            from .sim import SimMC2000B, SimTransport
            if self.sim is None:
                # Kept across reconnects, as a real chopper keeps its settings.
                self.sim = SimMC2000B(external=self._external)
            return SimTransport(self.sim)
        port = self._discover() if self._spec == "auto" else self._spec
        try:
            from .transport import open_transport
        except ImportError as exc:
            raise TransportError(f"no serial transport ({exc})") from exc
        return open_transport(port)

    @staticmethod
    def _discover() -> str:
        try:
            from .ports import find_choppers
        except ImportError as exc:
            raise TransportError(f"cannot look for choppers ({exc})") from exc
        found = find_choppers()
        if not found:
            raise TransportError("no MC2000B found on USB (is it plugged in and switched on?)")
        if len(found) > 1:
            ports = ", ".join(str(d.get("port")) for d in found)
            raise TransportError(f"{len(found)} MC2000B choppers found ({ports}): name the one "
                                 f"to use as the port")
        return str(found[0]["port"])

    def _drop(self) -> None:
        d, self._driver = self._driver, None
        self._readings = self._readings_at = self._settings_at = None
        if d is not None:
            d.close()

    def _need(self) -> MC2000B:
        d = self._driver
        if d is None:
            raise TransportError(f"the chopper is not connected ({self.error or 'connect first'})")
        return d

    def _run(self, fn, *args, **kwargs):
        """One driver call for an action. A dead link disconnects; any other
        failure leaves the settings to be read again."""
        try:
            return fn(*args, **kwargs)
        except TransportError as exc:
            with self._io:
                self._drop()
                self.error = f"lost the chopper: {exc}"
            raise
        except ChopperError:
            # Whatever ran before the failure (a stop, say) shows at the next state().
            self._settings_at = None
            self._stale = True
            raise

    def _after(self, notes: List[str]) -> dict:
        st = self.state(refresh=True, max_age=0.0)
        st["notes"] = st["notes"] + notes
        return st

    def _refresh(self, d: MC2000B) -> None:
        try:
            if (not d.last_settings or self._settings_at is None
                    or d.clock() - self._settings_at >= SETTINGS_EVERY_S):
                d.settings()
                self._settings_at = d.clock()
            self._readings = d.readings()
            self._readings_at = d.clock()
            self._stale = False
            self.error = ""
        except TransportError as exc:
            self._drop()
            self.error = f"lost the chopper: {exc}"
        except ChopperError as exc:
            self._settings_at = None
            self.error = str(exc)

    def _plan(self, changes: dict, current: Dict[str, int]) -> Dict[str, int]:
        """The sets to send, in sending order: every value checked, no-ops dropped.

        Except a frequency asked for alongside a new reference: it is sent even
        when it equals the present number, because the number is compared with
        the OLD ring, and what the firmware does to freq on a ring change is not
        measured (it may keep the blade's speed, and so another number)."""
        b = blade(current["blade"])
        asked: Dict[str, object] = {}
        for key, value in changes.items():
            kw = _KEYWORDS.get(key)
            if kw is None:
                raise NotAllowed(f"{key!r} is not a setting apply() takes (it takes "
                                 f"{', '.join(sorted(_KEYWORDS))})")
            if value is None:
                continue
            if kw == "ref":
                value = code_of(value, b.ref_code)
            elif kw == "output":
                value = code_of(value, b.output_code)
            asked[kw] = value
        # Checked as if in standby: whether the blade runs is decided by apply().
        target = dict(current, enable=0)
        plan: Dict[str, int] = {}
        for kw in _KEYWORDS.values():
            if kw in asked:
                target[kw] = validate(kw, asked[kw], target)
                if target[kw] != current[kw] or (kw == "freq" and "ref" in plan):
                    plan[kw] = target[kw]
        return plan

    def _snapshot(self) -> dict:
        d, r = self._driver, self._readings
        s = d.last_settings if d is not None else {}
        if d is None or r is None or not s:
            return self._blank(self.error or "not connected")
        b = blade(s["blade"])
        ref, n, div = s["ref"], s["nharmonic"], s["dharmonic"]
        ring = b.ref_track(ref)
        external = b.is_external(ref)
        f_ref = r["input_hz"] * n / div if external else float(s["freq"])
        chop = b.chop_frequencies(ref, f_ref)
        running = bool(r["enabled"])
        notes = list(d.notes)
        if d.backend == "sim":
            notes.append("simulated chopper: no hardware is being driven")
        locked = running and bool(r["locked"])
        expected = _locked_refout(b, s["output"], f_ref, chop)
        if locked and abs(r["refout_hz"] - expected) > max(1.0, REFOUT_TOLERANCE * expected):
            # locked? latches, so on its own it can be left over from before a
            # stop; a blade still spinning up reads REF OUT low.
            locked = False
            notes.append(f"locked? reads 1 but REF OUT ({b.output_name(s['output'])}) reads "
                         f"{_hz(r['refout_hz'])} Hz where a locked blade gives {_hz(expected)} "
                         f"Hz: not counted as locked")
        if external:
            if r["input_hz"] <= 0:
                notes.append("EXT REF IN reads 0 Hz: no reference signal, so the blade has "
                             "nothing to lock to")
            elif not ring.f_min <= f_ref <= ring.f_max:
                notes.append(f"EXT REF IN {_hz(r['input_hz'])} Hz x {n}/{div} = {_hz(f_ref)} Hz "
                             f"is outside the {ring.name} ring's {ring.f_min:g}-{ring.f_max:g} "
                             f"Hz: the blade cannot follow it")
        return {
            "connected": True,
            "simulated": d.backend == "sim",
            "port": d.port,
            "backend": d.backend,
            "idn": d.idn,
            "firmware": d.firmware(),
            "error": self.error,
            "notes": notes,
            "age_s": round(max(0.0, d.clock() - self._readings_at), 3),
            "running": running,
            "locked": locked,
            "blade": {"index": b.index, "model": b.model, "kind": b.kind,
                      "rings": {t.name: {"slots": t.slots, "range": [t.f_min, t.f_max]}
                                for t in b.tracks},
                      "beam_ring": b.beam_ring},
            "frequency": s["freq"],
            "reference": {"code": ref, "name": b.ref_name(ref), "external": external,
                          "ring": ring.name, "choices": list(b.refs)},
            "output": {"code": s["output"], "name": b.output_name(s["output"]),
                       "choices": list(b.outputs)},
            "nharmonic": n,
            "dharmonic": div,
            "phase": s["phase"],
            "intensity": s["intensity"],
            "oncycle": s["oncycle"] if b.adjustable_duty else None,
            # input? is EXT REF IN only in an EXT mode. In an INT mode it reports
            # the internal reference, latched after a stop (measured 11-02: 258 Hz
            # with CH2 off, left by an earlier spin), which must not pass for a
            # signal arriving on the BNC.
            "ext_input_hz": float(r["input_hz"]) if external else None,
            "refout_hz": float(r["refout_hz"]),
            "chop_hz": {name: round(hz, 3) for name, hz in chop.items()},
            "freq_range": list(b.external_range(ref, n, div) if external else b.freq_range(ref)),
            "standby_only": list(STANDBY_ONLY_KEYS),
        }

    def _blank(self, error: str) -> dict:
        st = dict.fromkeys(STATE_KEYS)
        st.update(connected=False, simulated=self.simulated, port=self.port, backend="", idn="",
                  firmware="", error=error, notes=[], standby_only=list(STANDBY_ONLY_KEYS))
        return st
