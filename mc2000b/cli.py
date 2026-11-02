"""Command-line control of the Thorlabs MC2000B optical chopper: for scripts and AI agents.

Every command connects, acts and releases the port. The chopper is a stand-alone
instrument that holds its own settings and its own lock, so what a command did
outlasts it: a blade started by ``start`` keeps spinning after the process exits,
until ``stop``. Run it from the repository root::

    python -m mc2000b.cli discover                      # which COM port; opens none
    python -m mc2000b.cli status                        # --com auto: the one MC2000B on USB
    python -m mc2000b.cli --com COM9 set --freq 300 --phase 90
    python -m mc2000b.cli start --wait-lock 10
    python -m mc2000b.cli set --ref EXT-INNER --harmonic 1 --divider 1 --restart
    python -m mc2000b.cli wait-lock --timeout 10
    python -m mc2000b.cli stop
    python -m mc2000b.cli blade                         # show; "blade MC1F10HP --yes" changes
    python -m mc2000b.cli --com sim selftest           # the whole exercise, simulator only

``--json`` is the mode for an agent: exactly one JSON object on stdout and
nothing else (``--help`` alone prints help text), the exit code 0 on success
and non-zero with the reason in ``error`` and its kind in ``error_type`` (one
of ERROR_TYPES, the same word whichever command met it). status, start, stop,
set, blade and wait-lock carry the chopper's whole state (the web API's STATE,
see mc2000b.controller) and a ``summary`` line, on success and failure alike;
discover, id, commands and selftest carry their own fields::

    $ python -m mc2000b.cli --com sim --json status
    {"ok": true, "command": "status", "connected": true, "simulated": true,
     "port": "SIM", "backend": "sim", "idn": "THORLABS MC2000B Optical Chopper vers
     4.16 SIMULATED", ..., "running": false, "locked": false, "frequency": 258, ...,
     "summary": "MC1F10HP standby, set to chop at 258 Hz on the inner ring (INT-INNER)
     (simulated)"}

    $ python -m mc2000b.cli --json status               # nothing plugged in
    {"ok": false, "command": "status", "error": "no MC2000B found on USB (is it
     plugged in and switched on?)", "error_type": "unavailable", "connected": false, ...}

Nothing leaves the process as a traceback: an absent chopper, a port held by
another program, an unplugged cable, a refused value or garbage arguments each
become one readable line and an exit code (0 ok, 1 refused or failed, 2 bad
arguments and nothing sent, 3 chopper unavailable, 130 interrupted).

``--com sim`` drives the in-process simulator (mc2000b.sim), which starts from
the rig's settings on every command and forgets them when the command exits:
``start`` then ``status`` on the simulator shows standby again, which hardware
never would. ``selftest`` runs its whole sequence on one simulator in one
process, and always on the simulator, whatever ``--com`` says.

On the rig, EXT REF IN is driven by the Rigol DG822's CH2 and REF OUT goes to
the PicoScope 4824A's channel E. This CLI drives neither: the xsphere-daq panel
couples them.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import textwrap
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .blades import BLADES
from .controller import Chopper
from .driver import MIN_TIMEOUT_S
from .errors import (ChopperError, CommandError, NotAllowed, NotInStandby, ProtocolError,
                     TransportError)
from .sim import RIG_SETTINGS, SIM_ASSUMPTIONS, SIM_DEVICE, ManualClock, SimMC2000B

PROG = "python -m mc2000b.cli"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_UNAVAILABLE = 3
EXIT_INTERRUPTED = 130

DEFAULT_TIMEOUT_S = 1.0
MAX_TIMEOUT_S = 60.0
MAX_WAIT_S = 3600.0
DEFAULT_LOCK_WAIT_S = 10.0

# The firmware's fixed ranges, checked here so that a value it would refuse is a
# usage error before any port is opened. The frequency's range depends on the
# blade and the reference, so only the chopper's own state can check it.
PHASE_RANGE = (0, 360)
HARMONIC_RANGE = (1, 15)
INTENSITY_RANGE = (1, 10)
ONCYCLE_RANGE = (1, 50)

# --json's "error_type": the kind of failure in one word, the same whichever
# command or layer met it, so an agent can branch on it.
ERROR_TYPES = {
    "usage": "bad arguments; nothing was sent (exit 2)",
    "unavailable": "no chopper, port in use, link lost, no reply (exit 3)",
    "not_in_standby": "standby-only, the blade runs: stop or --restart (exit 1)",
    "refused": "refused before sending: a value out of range (exit 1)",
    "rejected": "the chopper refused it with an error code (exit 1)",
    "protocol": "a reply that does not fit the protocol (exit 1)",
    "not_locked": "the blade runs but did not lock in time (exit 1)",
    "not_running": "the blade is not running (exit 1)",
    "failed": "selftest steps failed (exit 1)",
    "interrupted": "Ctrl+C (exit 130)",
    "internal": "a bug in this program (exit 1)",
}


def error_type(exc: ChopperError) -> str:
    """The ERROR_TYPES word for one of the driver's exceptions."""
    if isinstance(exc, TransportError):
        return "unavailable"
    if isinstance(exc, NotInStandby):
        return "not_in_standby"
    if isinstance(exc, NotAllowed):
        return "refused"
    if isinstance(exc, CommandError):
        return "rejected"
    if isinstance(exc, ProtocolError):
        return "protocol"
    return "failed"


# set's flags, as the controller's apply() names them.
SET_KEYS = (("freq", "frequency"), ("phase", "phase"), ("ref", "reference"),
            ("output", "output"), ("harmonic", "nharmonic"), ("divider", "dharmonic"),
            ("intensity", "intensity"), ("oncycle", "oncycle"))


class CliError(Exception):
    """A diagnosis for the caller, shown as one line."""

    def __init__(self, message: str, code: int = EXIT_FAIL, kind: str = "failed") -> None:
        super().__init__(message)
        self.code = code
        self.kind = kind


class UsageError(CliError):
    def __init__(self, message: str) -> None:
        super().__init__(message, EXIT_USAGE, "usage")


class Result:
    """What a handler returns: the JSON payload, and the lines a person reads.

    A command that ran but did not get what was asked (a blade that started and
    did not lock) reports through ``error`` instead of raising, so the payload
    saying where the chopper is survives.
    """

    def __init__(self, payload: Dict[str, Any], lines: Optional[List[str]] = None,
                 error: Optional[str] = None, code: int = EXIT_OK, kind: str = "") -> None:
        self.payload = payload
        self.lines = lines or []
        self.error = error
        self.code = code if error is None or code != EXIT_OK else EXIT_FAIL
        self.kind = kind or ("failed" if error else "")


class Outcome:
    """One finished command: exit code, the JSON document, the text lines."""

    def __init__(self, code: int, document: Optional[Dict[str, Any]],
                 lines: Optional[List[str]] = None) -> None:
        self.code = code
        self.document = document
        self.lines = lines or []


class Ctx:
    """One invocation: its flags, and the chopper it connects to when it needs one."""

    def __init__(self, args: argparse.Namespace, chopper: Optional[Chopper] = None) -> None:
        self.args = args
        self._given = chopper
        self._chopper: Optional[Chopper] = None

    def chopper(self) -> Chopper:
        if self._chopper is None:
            self._chopper = self._given or make_chopper(self.args.com)
            self._chopper.timeout = self.args.timeout
            if not self._chopper.connect():
                st = self._chopper.state(refresh=False)
                raise Unavailable(st)
        return self._chopper

    def state(self) -> Optional[dict]:
        """The chopper's state after a failure, if a chopper was reached at all."""
        if self._chopper is None or not self._chopper.connected:
            return None
        st = self._chopper.state(refresh=True, max_age=0.0)
        return dict(st, summary=self._chopper.describe())

    def close(self) -> None:
        if self._chopper is not None and self._given is None:
            self._chopper.close()


class Unavailable(CliError):
    def __init__(self, state: dict) -> None:
        super().__init__(state.get("error") or "the chopper is not connected",
                         EXIT_UNAVAILABLE, "unavailable")
        self.state = state


def make_chopper(port: str) -> Chopper:
    """The chopper a command talks to (tests replace this with a simulated one)."""
    return Chopper(port)


def _driver(chopper: Chopper):
    d = chopper.driver
    if d is None:
        raise TransportError(f"the chopper is not connected ({chopper.error or 'connect first'})")
    return d


# -- values -----------------------------------------------------------------------------
def _whole(unit: str, lo: Optional[int] = None, hi: Optional[int] = None):
    def parse(text: str) -> int:
        try:
            value = float(str(text).strip())
        except ValueError:
            value = math.nan
        if not value.is_integer():
            of = f" of {unit}" if unit else ""
            raise argparse.ArgumentTypeError(
                f"{text!r} is not a whole number{of} (firmware 4.16 takes integers only, so "
                f"258.5 is refused)")
        n = int(value)
        shown = f"{n} {unit}" if unit else str(n)
        if hi is None and n < lo:
            raise argparse.ArgumentTypeError(f"{shown} is below {lo}")
        if hi is not None and not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"{shown} is outside {lo}-{hi}")
        return n
    return parse


def _seconds(what: str, lo: float, hi: float, inclusive_lo: bool = True):
    def parse(text: str) -> float:
        try:
            value = float(str(text).strip())
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
        low_ok = value >= lo if inclusive_lo else value > lo
        if not math.isfinite(value) or not low_ok or value > hi:
            bound = f"{lo:g}" if inclusive_lo else f"more than {lo:g}"
            raise argparse.ArgumentTypeError(f"{what} {text} s is outside {bound} to {hi:g} s")
        return value
    return parse


def _jsonable(obj: Any) -> Any:
    # json.dumps writes NaN and Infinity, which are not JSON: an agent's parser
    # would reject the whole object over one reading.
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    return str(obj)


# -- text -------------------------------------------------------------------------------
def kv(pairs: Sequence[Tuple[str, Any]]) -> List[str]:
    rows = [(str(k), "" if v is None else str(v)) for k, v in pairs]
    width = max((len(k) for k, _ in rows), default=0)
    return [f"{k.ljust(width)}  {v}".rstrip() for k, v in rows]


def _hz(value: Optional[float]) -> str:
    return "-" if value is None else f"{round(float(value), 3):g} Hz"


def _rings(rings: Dict[str, dict]) -> str:
    return "; ".join(f"{name} {r['slots']} slots {r['range'][0]:g}-{r['range'][1]:g} Hz"
                     for name, r in rings.items())


def _state_lines(st: dict, summary: str) -> List[str]:
    lines = [summary]
    if not st.get("connected"):
        return lines
    b, ref, out = st["blade"], st["reference"], st["output"]
    external = ref["external"]
    lo, hi = st["freq_range"]
    if st["running"]:
        motion = "running, " + ("locked" if st["locked"] else "not locked")
    else:
        motion = "standby"
    allowed = (f"EXT REF IN {lo:g}-{hi:g} Hz keeps the blade in range (given N/D)" if external
               else f"{lo:g}-{hi:g} Hz on the {ref['ring']} ring")
    chops = ", ".join(f"{name} {_hz(hz)}" for name, hz in st["chop_hz"].items())
    rows = [
        ("port", f"{st['port']} ({st['backend']})"),
        ("identity", st["idn"]),
        ("state", motion),
        ("blade setting", f"{b['index']} = {b['model']} ({b['kind']}): {_rings(b['rings'])}"),
        ("reference", f"{ref['name']} (code {ref['code']}; choices {', '.join(ref['choices'])})"),
        ("frequency", f"{st['frequency']} Hz" + (" (not used: EXT mode follows EXT REF IN)"
                                                 if external else "")),
        ("allowed", allowed),
        ("harmonics", f"N {st['nharmonic']} / D {st['dharmonic']}"
                      + (" (f = EXT REF IN x N / D)" if external else " (EXT modes only)")),
        ("phase", f"{st['phase']} deg"),
        ("chops at", chops + ("" if st["running"] else " (when running)")),
        ("EXT REF IN", _hz(st["ext_input_hz"])),
        ("REF OUT", f"{_hz(st['refout_hz'])}, mode {out['name']} (code {out['code']}; "
                    f"choices {', '.join(out['choices'])})"),
        ("intensity", f"{st['intensity']} of 10"),
        ("on cycle", "n/a (MC1F10A only)" if st["oncycle"] is None else f"{st['oncycle']} %"),
    ]
    if st.get("error"):
        rows.append(("last error", st["error"]))
    lines += kv(rows)
    lines += [f"note: {note}" for note in st.get("notes") or []]
    return lines


def _state_result(chopper: Chopper, st: dict, extra: Optional[Dict[str, Any]] = None,
                  error: Optional[str] = None, kind: str = "") -> Result:
    summary = chopper.describe() if st.get("connected") else (
        f"chopper unavailable: {st.get('error')}")
    payload = dict(st, summary=summary, **(extra or {}))
    if not st.get("connected"):
        return Result(payload, [summary], error=st.get("error") or "the chopper is not connected",
                      code=EXIT_UNAVAILABLE, kind="unavailable")
    return Result(payload, _state_lines(st, summary), error=error, kind=kind)


def _blade_catalogue() -> List[dict]:
    return [{"index": b.index, "model": b.model, "kind": b.kind,
             "rings": {t.name: {"slots": t.slots, "range": [t.f_min, t.f_max]} for t in b.tracks},
             "references": list(b.refs), "outputs": list(b.outputs)}
            for b in BLADES.values()]


def _blade_table() -> str:
    rows = ["  index  model     kind       rings (slots, chopping range)"]
    for b in BLADES.values():
        rings = "; ".join(f"{t.name} {t.slots} {t.f_min:g}-{t.f_max:g} Hz" for t in b.tracks)
        rows.append(f"  {b.index:<5}  {b.model:<8}  {b.kind:<9}  {rings}")
    return "\n".join(rows)


# -- commands ---------------------------------------------------------------------------
def cmd_discover(ctx: Ctx) -> Result:
    from .ports import find_choppers
    found = [dict(d) for d in find_choppers()]
    if len(found) == 1:
        reason = ""
    elif not found:
        reason = "no MC2000B found on USB (is it plugged in and switched on?)"
    else:
        ports = ", ".join(str(d.get("port")) for d in found)
        reason = f"{len(found)} MC2000B choppers found ({ports}): name the one to use with --com"
    devices = found + [dict(SIM_DEVICE)]
    lines = []
    for d in found:
        lines.append(f"{d.get('port')}  {d.get('description')}  serial {d.get('serial')}  "
                     f"(VID {int(d.get('vid') or 0):04X} PID {int(d.get('pid') or 0):04X})")
    lines.append("sim   simulated MC2000B (no hardware)")
    lines.append(f"--com auto uses {found[0]['port']}" if len(found) == 1 else
                 f"--com auto: {reason}")
    return Result({"devices": devices, "reason": reason,
                   "auto": found[0]["port"] if len(found) == 1 else None}, lines)


def cmd_status(ctx: Ctx) -> Result:
    c = ctx.chopper()
    return _state_result(c, c.state(refresh=True, max_age=0.0))


def cmd_id(ctx: Ctx) -> Result:
    c = ctx.chopper()
    st = c.state(refresh=True, max_age=0.0)
    if not st["connected"]:
        return _state_result(c, st)
    payload = {k: st[k] for k in ("idn", "firmware", "port", "backend", "simulated")}
    return Result(payload, [st["idn"]])


def cmd_commands(ctx: Ctx) -> Result:
    c = ctx.chopper()
    listing = c.commands()
    lines = [line.expandtabs(14) for line in listing.split("\n")]
    return Result({"commands": listing, "port": c.port, "simulated": c.simulated}, lines)


def cmd_start(ctx: Ctx) -> Result:
    c = ctx.chopper()
    wait = ctx.args.wait_lock or 0.0
    st = c.start(wait_lock=wait)
    error = None
    if wait > 0 and st["connected"] and not st["locked"]:
        error = f"the blade started but did not lock within {wait:g} s"
        why = [n for n in st["notes"] if "EXT REF IN" in n]
        if why:
            error += f" ({why[0]})"
    return _state_result(c, st, error=error, kind="not_locked" if error else "")


def cmd_stop(ctx: Ctx) -> Result:
    c = ctx.chopper()
    return _state_result(c, c.stop())


def cmd_set(ctx: Ctx) -> Result:
    args = ctx.args
    changes = {key: getattr(args, flag) for flag, key in SET_KEYS
               if getattr(args, flag) is not None}
    if not changes:
        raise UsageError("set needs at least one of --freq, --phase, --ref, --output, "
                         "--harmonic, --divider, --intensity, --oncycle")
    c = ctx.chopper()
    try:
        st = c.apply(changes, restart=args.restart)
    except NotAllowed as exc:
        # Reworded in place: the class (NotInStandby, say) is the error_type.
        exc.args = (str(exc).replace("apply with restart", "add --restart"),) + exc.args[1:]
        raise
    return _state_result(c, st, {"changed": changes})


def cmd_blade(ctx: Ctx) -> Result:
    args = ctx.args
    if args.blade is None:
        c = ctx.chopper()
        st = c.state(refresh=True, max_age=0.0)
        result = _state_result(c, st, {"blades": _blade_catalogue()})
        if st["connected"]:
            b = st["blade"]
            result.lines = [f"blade setting {b['index']} = {b['model']} ({b['kind']}): "
                            f"{_rings(b['rings'])}",
                            "it must match the blade on the optical head; change it with "
                            "'blade INDEX|MODEL --yes' (standby only)"]
        return result
    if not args.yes:
        raise UsageError(f"changing the blade setting to {args.blade} needs --yes: it must match "
                         f"the blade physically mounted on the optical head (look at it first), "
                         f"or every frequency the chopper reports and sets is wrong")
    c = ctx.chopper()
    return _state_result(c, c.set_blade(args.blade, confirm=True))


def cmd_wait_lock(ctx: Ctx) -> Result:
    c = ctx.chopper()
    timeout = ctx.args.lock_timeout
    st = c.state(refresh=True, max_age=0.0)
    if st["connected"] and not st["running"]:
        return _state_result(c, st, error="the blade is not running: start it first",
                             kind="not_running")
    t0 = c.clock()
    locked = c.wait_locked(timeout)
    waited = round(c.clock() - t0, 3)
    st = c.state(refresh=True, max_age=0.0)
    error = None if locked else f"not locked within {timeout:g} s"
    if error:
        why = [n for n in st.get("notes") or [] if "EXT REF IN" in n]
        if why:
            error += f" ({why[0]})"
    result = _state_result(c, st, {"waited_s": waited}, error=error,
                           kind="not_locked" if error else "")
    if locked:
        result.lines.insert(1, f"locked after {waited:g} s")
    return result


def cmd_selftest(ctx: Ctx) -> Result:
    steps = selftest()
    passed = sum(1 for s in steps if s["ok"])
    failed = len(steps) - passed
    lines = [f"[{'PASS' if s['ok'] else 'FAIL'}] {s['step']:<34} {s['detail']}" for s in steps]
    lines.append("")
    lines += kv([("steps", len(steps)), ("passed", passed), ("failed", failed),
                 ("hardware", "none: simulator only (id reads ...SIMULATED)"),
                 ("assumed", f"{len(SIM_ASSUMPTIONS)} simulator behaviours not yet measured "
                             f"(mc2000b.sim.SIM_ASSUMPTIONS)")])
    payload = {"steps": steps, "passed": passed, "failed": failed, "simulated": True,
               "sim_assumptions": list(SIM_ASSUMPTIONS)}
    if failed:
        names = ", ".join(s["step"] for s in steps if not s["ok"])
        return Result(payload, lines, error=f"selftest: {failed} of {len(steps)} steps failed "
                                            f"({names})")
    return Result(payload, lines)


# -- selftest ---------------------------------------------------------------------------
class _Check(Exception):
    pass


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise _Check(message)


def selftest() -> List[dict]:
    """Every command, through this CLI's own parser and handlers, on one simulator.

    One SimMC2000B on a ManualClock holds its state across the whole sequence the
    way hardware would, and spin-ups and deaf windows cost no wall time.
    """
    source = {"frequency": 0.0, "high_v": 0.0, "low_v": 0.0}
    sim = SimMC2000B(clock=ManualClock(), external=lambda: dict(source))
    chopper = Chopper(sim=sim)
    steps: List[dict] = []

    def cli(*argv: str) -> Tuple[int, dict]:
        outcome = execute(["--json", *argv], chopper=chopper)
        return outcome.code, outcome.document or {}

    def ok(*argv: str) -> dict:
        code, doc = cli(*argv)
        _expect(code == EXIT_OK and doc.get("ok") is True,
                f"{' '.join(argv)} -> exit {code}: {doc.get('error')}")
        return doc

    def refused(code_wanted: int, *argv: str) -> dict:
        code, doc = cli(*argv)
        _expect(code == code_wanted and doc.get("ok") is False,
                f"{' '.join(argv)} should be refused with exit {code_wanted}, got exit {code}")
        return doc

    def step(name: str, fn) -> None:
        try:
            detail = fn()
            steps.append({"step": name, "ok": True, "detail": detail or ""})
        except _Check as exc:
            steps.append({"step": name, "ok": False, "detail": str(exc)})
        except Exception as exc:
            steps.append({"step": name, "ok": False, "detail": f"{type(exc).__name__}: {exc}"})

    def s_id():
        doc = ok("id")
        _expect(doc["idn"].endswith("SIMULATED"), f"id? read {doc['idn']!r}")
        return doc["idn"]

    def s_status():
        doc = ok("status")
        got = (doc["blade"]["model"], doc["frequency"], doc["reference"]["name"],
               doc["output"]["name"], doc["running"])
        _expect(got == ("MC1F10HP", 258, "INT-INNER", "INNER", False),
                f"expected the rig's settings, read {got}")
        return doc["summary"]

    def s_commands():
        doc = ok("commands")
        _expect("oncycle?" in doc["commands"] and "restore" in doc["commands"],
                "the listing lacks oncycle? or restore")
        return f"{len(doc['commands'].splitlines())} lines from the chopper's '?'"

    def s_set_freq():
        doc = ok("set", "--freq", "300")
        _expect(doc["frequency"] == 300, f"reads back {doc['frequency']}")
        return "freq 300 Hz set and read back"

    def s_fraction():
        doc = refused(EXIT_USAGE, "set", "--freq", "258.5")
        return doc["error"]

    def s_range():
        doc = refused(EXIT_FAIL, "set", "--freq", "1001")
        _expect(doc["frequency"] == 300, "the frequency moved")
        return doc["error"]

    def s_enable2():
        try:
            _driver(chopper).set("enable", 2)
        except NotAllowed as exc:
            _expect(sim.settings["enable"] == 0, "the motor started")
            return str(exc)
        raise _Check("enable=2 was not refused")

    def s_start():
        doc = ok("start", "--wait-lock", "10")
        _expect(doc["locked"] and doc["refout_hz"] == 300,
                f"locked={doc['locked']}, REF OUT {doc['refout_hz']} Hz")
        return doc["summary"]

    def s_run_changes():
        doc = ok("set", "--phase", "90", "--freq", "400")
        _expect(doc["phase"] == 90 and doc["frequency"] == 400 and doc["running"],
                "phase/freq not taken while running")
        doc = ok("wait-lock", "--timeout", "10")
        _expect(doc["refout_hz"] == 400, f"REF OUT {doc['refout_hz']} Hz")
        return f"re-locked at 400 Hz after {doc['waited_s']:g} s, phase 90 deg"

    def s_standby_only():
        doc = refused(EXIT_FAIL, "set", "--ref", "INT-OUTER")
        _expect("--restart" in doc["error"] and doc["reference"]["name"] == "INT-INNER",
                doc["error"])
        return doc["error"]

    def s_restart_ext():
        source.update(frequency=250.0, high_v=3.3, low_v=0.0)
        doc = ok("set", "--ref", "EXT-INNER", "--restart")
        _expect(doc["reference"]["external"] and doc["running"], "not running in EXT-INNER")
        _expect(any("stopped the blade" in n for n in doc["notes"]), "no restart note")
        doc = ok("wait-lock", "--timeout", "10")
        _expect(doc["ext_input_hz"] == 250 and doc["refout_hz"] == 250,
                f"EXT REF IN {doc['ext_input_hz']}, REF OUT {doc['refout_hz']}")
        return doc["summary"]

    def s_ext_out_of_range():
        source.update(frequency=1500.0)
        doc = refused(EXIT_FAIL, "wait-lock", "--timeout", "5")
        _expect(not doc["locked"], "locked to an impossible reference")
        source.update(frequency=250.0)
        return doc["error"]

    def s_harmonics():
        ok("stop")
        doc = ok("set", "--harmonic", "3", "--divider", "2")
        lo, hi = doc["freq_range"]
        _expect(abs(lo - 40 / 3) < 1e-9 and abs(hi - 2000 / 3) < 1e-9, f"range {lo}-{hi}")
        doc = ok("start", "--wait-lock", "10")
        _expect(doc["chop_hz"]["inner"] == 375, f"inner chops at {doc['chop_hz']['inner']}")
        return doc["summary"]

    def s_stop():
        doc = ok("stop")
        raw = _driver(chopper).query("locked")
        _expect(not doc["running"] and not doc["locked"], "still running or locked")
        return f"standby; raw locked? reads {raw} (stale latch), reported unlocked"

    def s_blade():
        doc = ok("blade")
        _expect(doc["blade"]["model"] == "MC1F10HP", doc["blade"]["model"])
        refused(EXIT_USAGE, "blade", "1")
        ok("start")
        doc = refused(EXIT_FAIL, "blade", "1", "--yes")
        ok("stop")
        doc2 = ok("blade", "MC1F10HP", "--yes")
        _expect(doc2["blade"]["index"] == 6, "blade setting moved")
        return f"refused while running: {doc['error']}"

    def s_restore():
        ok("set", "--ref", "INT-INNER", "--freq", "258", "--phase", "0", "--harmonic", "1",
           "--divider", "1")
        differ = {k: v for k, v in RIG_SETTINGS.items() if sim.settings[k] != v}
        _expect(not differ, f"differs from the rig's settings: {differ}")
        return "back to the rig's settings"

    def s_no_truncation():
        _expect(not sim.truncated, f"the deaf window cut {list(sim.truncated)}")
        return f"{len(sim.lines)} lines sent, none cut short by a deaf window"

    def s_deaf_retry():
        before = len(sim.truncated)
        sim.deafen()
        doc = ok("set", "--phase", "45")
        _expect(len(sim.truncated) > before and doc["phase"] == 45,
                "the deafened command was not cut short and resent")
        ok("set", "--phase", "0")
        return (f"cut to {sim.truncated[-1]!r} and resent (the driver's warning about it is "
                f"this step), phase 45 deg read back")

    def s_never_sent():
        enables = {line for line in sim.lines if line.startswith("enable=")}
        bad = [line for line in sim.lines
               if line.startswith(("restore", "text", "verbose=")) and line != "verbose=0"]
        _expect(enables <= {"enable=0", "enable=1"}, f"sent {sorted(enables)}")
        _expect(not bad and not sim.forbidden, f"sent {bad or sim.forbidden}")
        return "only enable=0/1; no restore, text or verbose=1"

    def s_input_rating():
        _expect(not sim.input_faults, "; ".join(sim.input_faults))
        return "EXT REF IN stayed within 0-5 V"

    try:
        step("id reads SIMULATED", s_id)
        step("status: the rig's settings", s_status)
        step("commands: the '?' listing", s_commands)
        step("set --freq 300", s_set_freq)
        step("set --freq 258.5 refused", s_fraction)
        step("set --freq 1001 refused", s_range)
        step("enable=2 refused by the driver", s_enable2)
        step("start --wait-lock", s_start)
        step("freq and phase while running", s_run_changes)
        step("standby-only while running", s_standby_only)
        step("set --ref EXT-INNER --restart", s_restart_ext)
        step("EXT REF IN out of range", s_ext_out_of_range)
        step("harmonics N/D in EXT-INNER", s_harmonics)
        step("stop", s_stop)
        step("blade show and change", s_blade)
        step("restore the rig's settings", s_restore)
        step("no deaf-window truncation", s_no_truncation)
        step("deaf window: truncated, resent", s_deaf_retry)
        step("never sent", s_never_sent)
        step("EXT REF IN rating", s_input_rating)
    finally:
        chopper.close()
    return steps


# -- arguments ----------------------------------------------------------------------------
class _Parser(argparse.ArgumentParser):
    """argparse, but a bad argument is a UsageError the caller reports, not an exit."""

    def error(self, message: str):
        raise UsageError(f"{message} (see {self.prog} --help)")


def _error_types() -> str:
    width = max(len(k) for k in ERROR_TYPES)
    return "\n".join(f"    {k.ljust(width)}  {v}" for k, v in ERROR_TYPES.items())


DESCRIPTION = """\
Drive a Thorlabs MC2000B optical chopper (firmware 4.16) over USB.

Every command connects, acts and releases the port. The chopper keeps what a
command did: a blade started by 'start' keeps spinning after this exits, until
'stop'. Global options go before or after the command."""

EPILOG = f"""\
the blade:
  While the blade runs the MC2000B changes only frequency and phase. The
  reference, REF OUT, harmonic N, divider D, on cycle and blade setting change
  only in standby: 'set' refuses them while the blade runs unless --restart is
  given, and then it stops the blade, changes them and starts it again (the
  blade coasts down, spins up and re-locks: a few seconds without chopping).
  In an EXT reference mode the blade follows EXT REF IN (TTL 0-5 V): the
  reference ring runs at f_ext x N / D, and it cannot lock with no signal there
  or when that is outside the ring's range ('status' shows the allowed EXT REF
  IN range as freq_range).

ranges on the rig's blade, the MC1F10HP (other blades: 'blade --help'):
  --freq    whole Hz: 20-1000 in INT-INNER (inner ring, 10 slots: the rig's
            setting), 200-10000 in INT-OUTER (outer ring, 100 slots). The BEAM
            goes through the inner ring, so in INT-OUTER it is chopped at a
            tenth of --freq: INT-OUTER --freq 300 chops it at 30 Hz. The
            summary line gives the beam's rate.
  --phase   0-360 deg, whole degrees
  --harmonic N, --divider D   1-15 each
  --intensity 1-10 (display brightness)   --oncycle 1-50 % (MC1F10A blade only)

--com:
  auto (default) uses the one MC2000B on USB, found by its USB descriptor, and
  fails with the reason when there is none or several; COM9 names a port; sim
  drives an in-process simulator, which starts from the rig's settings on every
  command and forgets them when it exits. A simulated id reads ...SIMULATED.

--json:
  exactly one JSON object on stdout (--help alone prints help text). Success:
  {{"ok": true, "command": ..., ...}}: status, start, stop, set, blade and
  wait-lock carry the chopper's state and "summary" (the beam's chopping
  rate in words); discover, id, commands and selftest their own fields.
  Failure: {{"ok": false, "command": ..., "error": "<why>", "error_type":
  ..., ...the state when the chopper was reached}}. Warnings from the driver
  go in "log". In the state, freq_range is the range of --freq in an INT
  mode, and in an EXT mode the EXT REF IN frequencies the blade can follow
  at the present N/D. error_type is one of:
{_error_types()}

exit codes:
  0 ok; 1 refused or failed (the chopper was reached; nothing unsafe was sent);
  2 bad arguments (nothing was sent); 3 chopper unavailable (not found, port in
  use, link lost); 130 interrupted.

never sent, by design: restore (a factory reset), text (the menu language),
  verbose=1 (its unsolicited messages corrupt replies), and any enable other
  than 0 or 1 (the firmware starts the motor on ANY nonzero value).

examples:
  {PROG} discover
  {PROG} --json status
  {PROG} set --freq 300 --phase 90
  {PROG} start --wait-lock 10
  {PROG} set --ref EXT-INNER --restart
  {PROG} --com sim selftest"""

SET_DESCRIPTION = """\
Change any of the settings below in one command. Every value is checked
against the installed blade before anything is sent, only what differs from
the chopper's present setting is sent, and every set is read back.

While the blade runs, --freq and --phase take effect at once (after a
frequency change the PLL re-locks within seconds). --ref, --output,
--harmonic, --divider and --oncycle change only in standby: while the blade
runs they are refused unless --restart is given, which stops the blade,
changes them and starts it again (a few seconds without chopping)."""

BLADE_DESCRIPTION = f"""\
With no argument: show the blade setting. With INDEX or MODEL: change it, which
needs --yes and standby. The setting must match the blade physically mounted
on the optical head (look at it): the chopper computes every frequency from
it, so a wrong setting chops at the wrong frequency. The rig's blade is the
MC1F10HP (index 6).

blades the MC2000B knows:
{_blade_table()}"""


def _add_global_flags(parser: argparse.ArgumentParser, suppress: bool,
                      timeout: bool = True) -> None:
    # Declared on the main parser and again (defaulting to SUPPRESS) on every
    # command, so a flag after the command does not reset one given before it.
    def default(value):
        return argparse.SUPPRESS if suppress else value

    group = parser.add_argument_group("global options")
    group.add_argument("--com", default=default("auto"), metavar="auto|sim|COMn",
                       help="which chopper: auto (default) is the one MC2000B on USB; COM9 "
                            "names it; sim is the in-process simulator (no hardware)")
    group.add_argument("--json", action="store_true", default=default(False),
                       help="print exactly one JSON object on stdout and nothing else")
    if timeout:
        group.add_argument("--timeout", type=_seconds("--timeout", MIN_TIMEOUT_S, MAX_TIMEOUT_S),
                           default=default(DEFAULT_TIMEOUT_S), metavar="S",
                           help=f"seconds to wait for each reply from the chopper, "
                                f"{MIN_TIMEOUT_S:g}-{MAX_TIMEOUT_S:g} (default "
                                f"{DEFAULT_TIMEOUT_S:g}; it answers in 15-30 ms, enable=0 in "
                                f"about 0.2 s)")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROG, description=DESCRIPTION, epilog=EPILOG,
                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_global_flags(parser, suppress=False)
    common = _Parser(add_help=False)
    _add_global_flags(common, suppress=True)
    # wait-lock has a --timeout of its own (how long to wait for the lock), so
    # the global reply timeout is accepted only before that command.
    common_no_timeout = _Parser(add_help=False)
    _add_global_flags(common_no_timeout, suppress=True, timeout=False)

    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)
    sub.required = True

    def add(name: str, handler, help_text: str, description: Optional[str] = None,
            parent: argparse.ArgumentParser = common) -> argparse.ArgumentParser:
        text = description or help_text
        if "\n" not in text:
            text = textwrap.fill(text, 79)
        p = sub.add_parser(name, help=help_text, description=text,
                           parents=[parent],
                           formatter_class=argparse.RawDescriptionHelpFormatter)
        p.set_defaults(handler=handler)
        return p

    add("discover", cmd_discover,
        "list MC2000B choppers on USB, by USB descriptor only: opens no port, sends nothing")
    add("status", cmd_status,
        "every setting and reading of the chopper, and a one-line summary; changes nothing")
    add("id", cmd_id, "the chopper's identification string and firmware version (id?)")
    add("commands", cmd_commands, "the chopper's own command list (its '?' reply)")

    p = add("start", cmd_start,
            "start the blade (enable=1); it keeps running after this exits, until 'stop'",
            "Start the blade (enable=1). From standstill it spins up and the PLL locks in a "
            "few seconds. It keeps running after this command exits, until 'stop'. In an "
            "EXT mode it locks only to a valid TTL signal at EXT REF IN whose f x N / D is in "
            "the ring's range. Already running: left as it is.")
    p.add_argument("--wait-lock", type=_seconds("--wait-lock", 0.0, MAX_WAIT_S), default=0.0,
                   metavar="S",
                   help="then wait up to S seconds for the PLL to lock (10 is ample from "
                        "standstill); exit 1 if it does not, with the blade left running")

    add("stop", cmd_stop,
        "stop the blade (enable=0): the motor turns off and the blade coasts to a halt")

    p = add("set", cmd_set,
            "change frequency, phase, reference, REF OUT, N/D, intensity or on cycle",
            SET_DESCRIPTION)
    p.add_argument("--freq", type=_whole("Hz", 1), metavar="HZ",
                   help="the REFERENCE ring's chopping frequency in whole Hz (INT modes). "
                        "MC1F10HP: 20-1000 in INT-INNER, 200-10000 in INT-OUTER, where the "
                        "beam (inner ring) is chopped at a tenth of it. Allowed while running")
    p.add_argument("--phase", type=_whole("deg", *PHASE_RANGE), metavar="DEG",
                   help="phase of the blade relative to the reference, 0-360 whole degrees. "
                        "Allowed while running")
    p.add_argument("--ref", metavar="NAME",
                   help="the reference the PLL locks to, by name or code. MC1F10HP and the "
                        "other precision blades: INT-OUTER, INT-INNER, EXT-OUTER, EXT-INNER "
                        "(INT: the chopper's own synthesizer at --freq; EXT: EXT REF IN x N/D; "
                        "INNER/OUTER: the ring locked). Other blades: INTERNAL, EXTERNAL. "
                        "Standby only (else --restart)")
    p.add_argument("--output", metavar="NAME",
                   help="what REF OUT emits, by name or code. Precision blades: TARGET (the "
                        "synthesizer), OUTER, INNER (that ring's measured chopping); single: "
                        "TARGET, ACTUAL; dual: TARGET, OUTER, INNER, SUM, DIFF. Standby only "
                        "(else --restart)")
    p.add_argument("--harmonic", type=_whole("", *HARMONIC_RANGE), metavar="N",
                   help="harmonic multiplier N, 1-15: in EXT modes the ring runs at f_ext x "
                        "N / D. Standby only (else --restart)")
    p.add_argument("--divider", type=_whole("", *HARMONIC_RANGE), metavar="D",
                   help="harmonic divider D, 1-15 (see --harmonic). Standby only (else "
                        "--restart)")
    p.add_argument("--intensity", type=_whole("", *INTENSITY_RANGE), metavar="N",
                   help="front-panel display brightness, 1-10; the blade is unaffected. "
                        "Allowed while running")
    p.add_argument("--oncycle", type=_whole("%", *ONCYCLE_RANGE), metavar="PCT",
                   help="on cycle of the MC1F10A adjustable-duty blade, 1-50 %%: set it to the "
                        "blade's physical setting. Refused on other blades. Standby only (else "
                        "--restart)")
    p.add_argument("--restart", action="store_true",
                   help="if the blade runs and a standby-only setting is asked for: stop the "
                        "blade, change the settings, start it again (a few seconds without "
                        "chopping; the notes say it happened)")

    p = add("blade", cmd_blade,
            "show the blade setting; with INDEX or MODEL and --yes, change it (standby only)",
            BLADE_DESCRIPTION)
    p.add_argument("blade", nargs="?", metavar="INDEX|MODEL",
                   help="the blade on the optical head: an index 0-14 or a model such as "
                        "MC1F10HP")
    p.add_argument("--yes", action="store_true",
                   help="confirm that this is the blade physically mounted (required to change)")

    p = add("wait-lock", cmd_wait_lock,
            "wait for the running blade's PLL to lock",
            "Wait for the running blade's PLL to lock; exit 1 if it does not in time or the "
            "blade is not running. Changes nothing. (The global reply --timeout goes before "
            "the command here: this command's --timeout is the wait.)",
            parent=common_no_timeout)
    p.add_argument("--timeout", dest="lock_timeout",
                   type=_seconds("--timeout", 0.0, MAX_WAIT_S), default=DEFAULT_LOCK_WAIT_S,
                   metavar="S",
                   help=f"seconds to wait for the lock (default {DEFAULT_LOCK_WAIT_S:g})")

    add("selftest", cmd_selftest,
        "exercise every command on the simulator; never touches hardware, whatever --com says",
        "Run every command through this CLI against one simulated MC2000B, kept across the "
        "whole sequence: settings, refusals, start and lock, run-mode changes, --restart, "
        "EXT REF IN and harmonics, the deaf window, and that nothing unsafe is ever sent. "
        "Always the simulator, whatever --com says. Exit 1 if any step fails.")
    return parser


# -- running ----------------------------------------------------------------------------
class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # The message only: a record logged with exc_info would otherwise bring
        # its traceback into the output.
        try:
            self.lines.append(f"{record.levelname.lower()}: {record.getMessage()}")
        except Exception:
            pass


@contextmanager
def _captured_log() -> Iterator[List[str]]:
    logger = logging.getLogger("mc2000b")
    handler = _LogCapture()
    propagate = logger.propagate
    logger.addHandler(handler)
    logger.propagate = False
    try:
        yield handler.lines
    finally:
        logger.removeHandler(handler)
        logger.propagate = propagate


def _command_name(argv: Sequence[str]) -> str:
    for arg in argv:
        if arg in COMMANDS:
            return arg
    return ""


COMMANDS = ("discover", "status", "id", "commands", "start", "stop", "set", "blade",
            "wait-lock", "selftest")


def execute(argv: Sequence[str], *, chopper: Optional[Chopper] = None) -> Outcome:
    """Run one command line and return its outcome. Never raises.

    ``chopper`` is a connected Chopper to use instead of making one from --com
    (selftest's simulator); it is left open.
    """
    argv = [str(a) for a in argv]
    command = _command_name(argv)
    try:
        args = build_parser().parse_args(argv)
    except UsageError as exc:
        return Outcome(exc.code, {"ok": False, "command": command, "error": str(exc),
                                  "error_type": exc.kind}, [])
    except SystemExit as exc:
        # --help: argparse has printed it.
        return Outcome(exc.code if isinstance(exc.code, int) else EXIT_OK, None)
    command = args.command
    ctx = Ctx(args, chopper)
    payload: Dict[str, Any] = {}
    lines: List[str] = []
    error: Optional[str] = None
    kind = ""
    code = EXIT_OK
    try:
        try:
            result = args.handler(ctx)
            payload, lines = result.payload, result.lines
            if result.error:
                error, code, kind = result.error, result.code, result.kind
        except Unavailable as exc:
            payload = dict(exc.state)
            error, code, kind = str(exc), exc.code, exc.kind
        except CliError as exc:
            error, code, kind = str(exc), exc.code, exc.kind
            payload = ctx.state() or {}
        except TransportError as exc:
            error, code, kind = str(exc), EXIT_UNAVAILABLE, error_type(exc)
            payload = ctx.state() or {}
        except ChopperError as exc:
            error, code, kind = str(exc), EXIT_FAIL, error_type(exc)
            payload = ctx.state() or {}
            if payload:
                lines = _state_lines(payload, payload["summary"])
        except KeyboardInterrupt:
            error, code, kind = "interrupted (Ctrl+C)", EXIT_INTERRUPTED, "interrupted"
            payload = ctx.state() or {}
        except Exception as exc:
            # A bug, not a diagnosis; still one line, never a traceback an agent
            # would have to parse.
            error, code, kind = f"{type(exc).__name__}: {exc}", EXIT_FAIL, "internal"
    finally:
        ctx.close()
    document: Dict[str, Any] = {"ok": error is None, "command": command}
    if error is not None:
        document["error"] = error
        document["error_type"] = kind
    for key, value in payload.items():
        if key not in document:
            document[key] = value
    return Outcome(code, document, lines)


def _emit(outcome: Outcome, json_mode: bool, log: List[str]) -> None:
    doc = outcome.document
    if doc is None:
        return
    if json_mode:
        if log:
            doc = dict(doc, log=log)
        sys.stdout.write(json.dumps(_jsonable(doc)) + "\n")
        return
    for line in log:
        print(line, file=sys.stderr)
    if not doc["ok"]:
        print(f"error: {doc['error']}", file=sys.stderr)
    for line in outcome.lines:
        print(line)


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in argv
    try:
        with _captured_log() as log:
            outcome = execute(argv)
        error = (outcome.document or {}).get("error")
        if error:
            # The controller logs a failed connect, which would only repeat the error.
            log = [line for line in log if error not in line]
        _emit(outcome, json_mode, log)
        return outcome.code
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        if json_mode:
            sys.stdout.write(json.dumps({"ok": False, "command": _command_name(argv),
                                         "error": message, "error_type": "internal"}) + "\n")
        else:
            print(f"error: {message}", file=sys.stderr)
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
