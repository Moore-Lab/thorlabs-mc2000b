"""The MC2000B driver: the only code that talks to a chopper's byte pipe.

    from mc2000b.driver import MC2000B

    with MC2000B.open("COM9") as chopper:          # or "sim"
        chopper.set_frequency(300)
        chopper.start()
        print(chopper.readings())

Firmware 4.16 has three habits that shape all of it (measured on the rig,
docs/transcripts/fw-4.16.md).

The deaf window. After a set it stores, the firmware stops reading for 75-100
ms AFTER its prompt, and a command sent in that time arrives as its first two
characters: ``freq?`` becomes ``fr``. That is how a test meant to send
``ref=4`` sent nothing and the next ``enable=2`` started the motor. So after
every set the driver waits SETTLE_S from the prompt, then sends the probe
(``#`` and CR, protocol.PROBE) and reads until the probe's own error comes
back. Two bytes survive the window whole, and the firmware can only answer
once it reads again, so the next command goes after that answer, never before.
The lock is held from the set to that answer: no other thread can put a command
in the window. An exchange that does not finish cleanly (a timeout, a bad
echo, an exception in the middle, Ctrl+C) leaves the link marked out of step,
and the next exchange probes first.

The probe also opens every connection, and it is ``#`` rather than a bare CR
because a CR would complete whatever partial line is waiting in the chopper's
input (a write cut short before a reconnect, a line typed by hand and never
sent): a leftover ``enable=1`` would start the motor. ``#`` turns it into a
line no command matches, and the driver warns that it found one.

The echo. The chopper echoes what it RECEIVED, and every echo is checked:

- an error under another echo (a truncated ``fr``, a stray line) means nothing
  ran: the driver resynchronises (drains, probes, reads until the probe's
  reply) and sends again, up to RETRIES times. A set is an absolute value, so
  sending it twice leaves the chopper where sending it once would;
- no reply in time: a query is sent again the same way. A set may have run
  with its reply merely late, so the driver resynchronises and reads the value
  back first, and sends it again only if the chopper does not hold it (a late
  ``enable=1`` must not become four);
- a reply without an error under another echo means some OTHER command ran:
  the stream is not what the driver thought, so it raises ProtocolError naming
  both, after resynchronising and re-reading the settings;
- lines in front of the echo (verbose mode's own messages) are dropped.

enable=N starts the motor for ANY nonzero N. ``enable`` takes True or False (or
0 and 1), and protocol.frame() refuses every other ``enable=``.

Every set is checked before anything is sent (NotAllowed: a value the installed
blade cannot do, a standby-only setting while the blade runs) and read back
after (ProtocolError when the chopper holds something else). On connect the
driver checks id? and turns verbose off if it is on: verbose mode sends
unsolicited messages that would land inside replies.
"""

from __future__ import annotations

import logging
import numbers
import re
import threading
import time
from typing import Callable, Dict, List, Optional

from . import protocol
from .blades import Blade, blade, by_model
from .errors import (ChopperError, ChopperTimeout, CommandError, NotAllowed, NotInStandby,
                     ProtocolError, TransportError)

log = logging.getLogger(__name__)

# From a set's prompt to the next command. The measured deaf window ends 75-100
# ms after the prompt; the probe sent after this is what proves it is over.
SETTLE_S = 0.150

RETRIES = 3
SYNC_TRIES = 3

# The shortest reply timeout accepted. enable=0 took 184 ms on firmware 4.16; a
# timeout under that turns every slow reply into a resync and a read-back.
MIN_TIMEOUT_S = 0.5

FIRMWARE = "4.16"
IDN_PREFIX = "THORLABS MC2000B"

QUERIES = ("id", "freq", "refoutfreq", "blade", "nharmonic", "dharmonic", "phase", "enable",
           "ref", "output", "intensity", "input", "verbose", "locked", "oncycle")

SETTINGS = ("blade", "ref", "output", "freq", "phase", "nharmonic", "dharmonic", "intensity",
            "oncycle", "verbose", "enable")
SETTABLE = frozenset(SETTINGS)

# The user guide: run mode takes only freq and phase. (intensity, enable and
# verbose are not motor settings.)
STANDBY_ONLY = frozenset({"blade", "ref", "output", "nharmonic", "dharmonic", "oncycle"})

_LIMITS = {"phase": (0, 360), "nharmonic": (1, 15), "dharmonic": (1, 15), "intensity": (1, 10)}
ONCYCLE_RANGE = (1, 50)
_WHAT = {"blade": "the blade", "ref": "the reference", "output": "REF OUT",
         "nharmonic": "the harmonic multiplier N", "dharmonic": "the harmonic divider D",
         "oncycle": "the on cycle"}
_DIGITS = re.compile(r"\s*-?[0-9]+\s*")


def whole_number(keyword: str, value) -> int:
    """``value`` as an int, when it is one: firmware 4.16 takes integers only."""
    if isinstance(value, bool):
        raise NotAllowed(f"{keyword} takes a whole number, not {value!r}")
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real) and float(value).is_integer():
        return int(value)
    if isinstance(value, str) and _DIGITS.fullmatch(value):
        return int(value)
    raise NotAllowed(f"{keyword} takes a whole number, not {value!r} (firmware 4.16 refuses "
                     f"fractions such as 258.5)")


def code_of(value, by_name: Callable[[str], int]):
    """A reference or REF OUT given by name (``"INT-INNER"``) as its code; a code as is."""
    if isinstance(value, str) and not _DIGITS.fullmatch(value):
        return by_name(value)
    return value


def validate(keyword: str, value, settings: Dict[str, int]) -> int:
    """The integer to send for ``keyword=value``, or NotAllowed saying why not.

    ``settings`` holds what the rules depend on: ``enable`` for standby-only
    settings, ``blade`` for the blade-dependent ones, ``ref`` for freq. Nothing
    is sent; the controller checks a whole change with this before sending any
    of it, and the driver checks every set with it again.
    """
    if keyword == "enable":
        if isinstance(value, bool) or (isinstance(value, numbers.Integral) and value in (0, 1)):
            return int(value)
        raise NotAllowed(f"enable takes True or False, not {value!r}: the MC2000B starts its "
                         f"motor on any nonzero value, so nothing else is ever sent")
    if keyword == "verbose":
        if value is False or (isinstance(value, numbers.Integral)
                              and not isinstance(value, bool) and value == 0):
            return 0
        raise NotAllowed("verbose stays 0: in verbose mode the chopper sends unsolicited status "
                         "messages that would corrupt every reply")
    if keyword not in SETTABLE:
        raise NotAllowed(f"{keyword!r} is not a setting this driver sends (it sends "
                         f"{', '.join(SETTINGS)})")
    n = whole_number(keyword, value)
    if keyword in STANDBY_ONLY and settings.get("enable"):
        raise NotInStandby(f"the blade is running: the MC2000B changes {_WHAT[keyword]} only "
                           f"in standby (stop it first)")
    if keyword == "blade":
        return blade(n).index
    if keyword in _LIMITS:
        lo, hi = _LIMITS[keyword]
        if not lo <= n <= hi:
            raise NotAllowed(f"{keyword} {n} is outside {lo}-{hi}")
        return n
    b = blade(settings["blade"])
    if keyword == "freq":
        ref = settings["ref"]
        lo, hi = b.freq_range(ref)
        if not lo <= n <= hi:
            ring = b.ref_track(ref).name
            where = "" if ring == "single" else f" on the {ring} ring"
            raise NotAllowed(f"{n} Hz is outside the {b.model}'s {lo:g}-{hi:g} Hz{where} in "
                             f"{b.ref_name(ref)}")
    elif keyword in ("ref", "output"):
        # Bounds-checked here rather than by looking the name up: a negative code
        # indexes the names from the end and would pass.
        names = b.refs if keyword == "ref" else b.outputs
        if not 0 <= n < len(names):
            what = "reference" if keyword == "ref" else "REF OUT"
            raise NotAllowed(f"{what} code {n} does not exist for the {b.model} (it has "
                             f"{', '.join(f'{i}={name}' for i, name in enumerate(names))})")
    else:
        if not b.adjustable_duty:
            raise NotAllowed(f"oncycle is for the MC1F10A adjustable-duty blade; the chopper is "
                             f"set to the {b.model}")
        lo, hi = ONCYCLE_RANGE
        if not lo <= n <= hi:
            raise NotAllowed(f"oncycle {n} % is outside {lo}-{hi} %")
    return n


class MC2000B:
    """One MC2000B on one Transport.

    Construction is the connect: it resynchronises the link, checks id?, turns
    verbose off if needed and reads every setting. ``notes`` says what it found
    worth saying; ``last_settings`` is what the chopper held at the last read,
    kept current by every set.
    """

    def __init__(self, transport, *, timeout: float = 1.0) -> None:
        self._transport = transport
        self.port: str = getattr(transport, "name", "?")
        self.backend: str = getattr(transport, "backend", "?")
        self.timeout = float(timeout)
        if not self.timeout >= MIN_TIMEOUT_S:
            raise NotAllowed(f"a reply timeout of {timeout!r} s is too short: the chopper takes "
                             f"up to 0.2 s to answer, so it must be at least "
                             f"{MIN_TIMEOUT_S:g} s")
        # A transport may carry its own time base (the simulator does). The
        # settle has to be measured on the clock the deaf window runs on.
        self.clock: Callable[[], float] = getattr(transport, "clock", time.monotonic)
        self.sleep: Callable[[float], None] = getattr(transport, "sleep", time.sleep)
        self._lock = threading.RLock()
        self._rx = b""
        self._need_sync = True
        self._rereading = False
        self._prompt_at = 0.0
        self.idn = ""
        self.notes: List[str] = []
        self.last_settings: Dict[str, int] = {}
        self._handshake()

    @classmethod
    def open(cls, port: str, *, timeout: float = 1.0) -> "MC2000B":
        """Connect to ``port``: ``"COM9"``, or ``"sim"`` for the simulator."""
        if str(port).strip().lower() == "sim":
            from .sim import SimTransport
            transport = SimTransport()
        else:
            try:
                from .transport import open_transport
            except ImportError as exc:
                raise TransportError(f"no serial transport ({exc})") from exc
            transport = open_transport(port)
        try:
            return cls(transport, timeout=timeout)
        except BaseException:
            try:
                transport.close()
            except Exception:
                pass
            raise

    def close(self) -> None:
        """Release the port. Idempotent; the blade keeps doing what it was doing."""
        with self._lock:
            try:
                self._transport.close()
            except Exception as exc:
                log.warning("%s: closing the port failed: %s", self.port, exc)

    def __enter__(self) -> "MC2000B":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- the generic API ------------------------------------------------------
    def query(self, keyword: str) -> str:
        """The chopper's answer to ``keyword?``, as text."""
        if keyword not in QUERIES:
            raise NotAllowed(f"{keyword!r} is not a query the MC2000B has (it has "
                             f"{', '.join(QUERIES)})")
        with self._lock:
            return self._exchange(keyword + "?")

    def set(self, keyword: str, value) -> None:
        """Send ``keyword=value``: checked first, read back after.

        Not the blade: that goes through set_blade(), which needs the caller to
        confirm what is on the optical head."""
        if keyword == "blade":
            raise NotAllowed("the blade setting is changed with set_blade(..., confirm=True): "
                             "it must match the blade on the optical head")
        self._set(keyword, value)

    def _set(self, keyword: str, value) -> None:
        with self._lock:
            n = validate(keyword, value, self._rules_for(keyword))
            command = f"{keyword}={n}"
            try:
                self._exchange(command)
            except CommandError:
                self._settle()
                raise
            self._settle()
            held = self._query_int(keyword)
            if held != n:
                raise ProtocolError(f"the chopper took {command!r} but holds {keyword}={held}",
                                    sent=command, echo=command)
            if keyword in ("blade", "ref"):
                # The firmware fits the other settings to a new blade or ring.
                self.settings()

    # -- typed API --------------------------------------------------------------
    def identity(self) -> str:
        with self._lock:
            self.idn = self.query("id")
            return self.idn

    def firmware(self) -> str:
        """The version in id? (``"4.16"``), without asking the chopper again."""
        match = re.search(r"\bvers\s+(\S+)", self.idn or self.identity())
        return match.group(1) if match else ""

    def settings(self) -> Dict[str, int]:
        """Every setting, as the firmware's integers, read now."""
        with self._lock:
            held = {k: self._query_int(k) for k in SETTINGS}
            self.last_settings = dict(held)
            return held

    def readings(self) -> Dict[str, object]:
        """What changes by itself. ``locked`` is the raw locked?, which is stale in
        standby: it means something only while ``enabled``."""
        with self._lock:
            return {"enabled": self._query_int("enable") != 0,
                    "locked": self._query_int("locked") != 0,
                    "input_hz": self._query_float("input"),
                    "refout_hz": self._query_float("refoutfreq")}

    def commands(self) -> str:
        """The chopper's own command list (the "?" reply), one command per line."""
        with self._lock:
            return self._exchange("?").replace("\r", "\n")

    def start(self) -> None:
        self.set("enable", True)

    def stop(self) -> None:
        self.set("enable", False)

    def set_frequency(self, hz: int) -> None:
        self.set("freq", hz)

    def set_phase(self, deg: int) -> None:
        self.set("phase", deg)

    def set_reference(self, code_or_name) -> None:
        with self._lock:
            b = blade(self._query_int("blade"))
            self.set("ref", code_of(code_or_name, b.ref_code))

    def set_output(self, code_or_name) -> None:
        with self._lock:
            b = blade(self._query_int("blade"))
            self.set("output", code_of(code_or_name, b.output_code))

    def set_harmonics(self, n: int, d: int) -> None:
        with self._lock:
            rules = self._rules_for("nharmonic")
            validate("nharmonic", n, rules)
            validate("dharmonic", d, rules)
            self.set("nharmonic", n)
            self.set("dharmonic", d)

    def set_intensity(self, n: int) -> None:
        self.set("intensity", n)

    def set_oncycle(self, pct: int) -> None:
        self.set("oncycle", pct)

    def set_blade(self, index_or_model, *, confirm: bool) -> bool:
        """Tell the chopper which blade is mounted. ``confirm`` must be True: the
        setting has to match the blade on the optical head, which only a person
        at the rig can see. False when the chopper already had that blade, and
        nothing was sent: what firmware 4.16 does to ref, output and freq on a
        blade set is not measured, so it gets none it does not need."""
        if confirm is not True:
            raise NotAllowed("the blade setting must match the blade on the optical head: "
                             "pass confirm=True to say it does")
        index = _blade_of(index_or_model).index
        with self._lock:
            if self._query_int("blade") == index:
                return False
            self._set("blade", index)
            return True

    # -- the link -----------------------------------------------------------------
    def _handshake(self) -> None:
        with self._lock:
            idn = self.identity()
            if not idn.startswith(IDN_PREFIX):
                raise ProtocolError(f"{self.port} answered id? with {idn!r}: that is not an "
                                    f"MC2000B")
            firmware = self.firmware()
            if firmware != FIRMWARE:
                self.notes.append(f"firmware {firmware}: this driver was measured on {FIRMWARE}; "
                                  f"its deaf window and enable quirk may differ")
            if self._query_int("verbose") != 0:
                log.warning("%s: verbose was on; turning it off", self.port)
                self.set("verbose", 0)
                self.notes.append("verbose was on: turned it off, because its unsolicited "
                                  "status messages would corrupt replies")
            self.settings()

    def _rules_for(self, keyword: str) -> Dict[str, int]:
        """What validate() needs for ``keyword``, read fresh: the front panel can
        have started the blade or changed the reference since the last read."""
        need = []
        if keyword in STANDBY_ONLY:
            need.append("enable")
        if keyword in ("freq", "ref", "output", "oncycle"):
            need.append("blade")
        if keyword == "freq":
            need.append("ref")
        return {k: self._query_int(k) for k in need}

    def _query_int(self, keyword: str) -> int:
        text = self.query(keyword)
        try:
            value = int(text)
        except ValueError:
            self._need_sync = True
            raise ProtocolError(f"{keyword}? answered {text!r}, not a whole number",
                                sent=keyword + "?", echo=keyword + "?") from None
        if keyword in SETTABLE:
            self.last_settings[keyword] = value
        return value

    def _query_float(self, keyword: str) -> float:
        text = self.query(keyword)
        try:
            return float(text)
        except ValueError:
            self._need_sync = True
            raise ProtocolError(f"{keyword}? answered {text!r}, not a number",
                                sent=keyword + "?", echo=keyword + "?") from None

    def _exchange(self, command: str) -> Optional[str]:
        data = protocol.frame(command)
        tries = 1 + RETRIES
        attempt = 0
        query = protocol.is_query(command)
        while True:
            attempt += 1
            if self._need_sync:
                self._sync()
            self._discard()
            # Out of step until this exchange ends cleanly: an exception between
            # the write and the reply (Ctrl+C, a dying port) must leave the next
            # exchange to probe first, since a set may have opened a deaf window.
            self._need_sync = True
            self._transport.write(data)
            try:
                raw = self._read_reply(self.clock() + self.timeout)
            except ChopperTimeout as exc:
                log.warning("%s: no reply to %r (try %d of %d)", self.port, command, attempt,
                            tries)
                # A late reply does not mean the set did not run: re-sending
                # enable=1 to a motor it already started is what this prevents.
                if not query and self._holds(command):
                    log.warning("%s: %r took although its reply was late: not sent again",
                                self.port, command)
                    return None
                if attempt == tries:
                    raise ChopperTimeout(f"no reply to {command!r} from the chopper on "
                                         f"{self.port}: is it switched on?", exc.partial) from None
                continue
            reply = protocol.unpack(raw)
            if reply.echo != command:
                unsolicited, raw = protocol.own_reply(command, raw)
                if unsolicited:
                    log.info("%s: dropped unsolicited %r", self.port, unsolicited)
                    reply = protocol.unpack(raw)
            if reply.echo == command:
                value = protocol.parse(command, raw)
                # A query's reply leaves the stream in step. A set's leaves the
                # deaf window open: _settle()'s probe is what clears this.
                self._need_sync = not query
                return value
            if not reply.error:
                self._reread()
                raise ProtocolError(f"sent {command!r} but the chopper ran {reply.echo!r}: the "
                                    f"reply stream was out of step (settings re-read)",
                                    sent=command, echo=reply.echo)
            log.warning("%s: sent %r, the chopper received %r (%s): nothing ran, sending again",
                        self.port, command, reply.echo, reply.error)
            if attempt == tries:
                raise ProtocolError(f"{command!r} kept reaching the chopper damaged ({tries} "
                                    f"tries, the last as {reply.echo!r})",
                                    sent=command, echo=reply.echo)

    def _holds(self, command: str) -> bool:
        """Whether the chopper holds the value the set ``command`` sends."""
        keyword, _, value = command.partition("=")
        return self._query_int(keyword) == int(value)

    def _reread(self) -> None:
        """After a command ran that was not sent now: learn where the chopper is.
        If that fails too, last_settings keeps what was known, key by key."""
        # Once, not recursively: the re-read's own queries can meet the same
        # foreign echoes, and each would start another re-read without end.
        if self._rereading:
            return
        self._rereading = True
        try:
            self.settings()
        except ChopperError as exc:
            log.warning("%s: could not re-read the settings: %s", self.port, exc)
        finally:
            self._rereading = False

    def _settle(self) -> None:
        """Wait out the deaf window after a set, then prove the chopper reads again."""
        wait = self._prompt_at + SETTLE_S - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._sync()

    def _sync(self) -> None:
        """Get the reply stream back in step: drain, send the probe, read until its
        own reply. Every reply still in flight comes before it and is dropped."""
        probe = protocol.frame(protocol.PROBE)
        for _ in range(SYNC_TRIES):
            self._discard()
            self._need_sync = True
            self._transport.write(probe)
            deadline = self.clock() + self.timeout
            try:
                while True:
                    raw = self._read_reply(deadline)
                    found = protocol.probe_reply(raw)
                    if found is None:
                        log.warning("%s: dropped %r while resynchronising", self.port, raw)
                        continue
                    fragment, code = found
                    if fragment and code:
                        log.warning("%s: a partial line %r was waiting in the chopper; the "
                                    "probe ended it as %r, which it refused (%s), so it did "
                                    "not run", self.port, fragment, fragment + protocol.PROBE,
                                    code)
                    self._need_sync = False
                    if not code:
                        log.error("%s: the chopper ACCEPTED %r, a partial line ended by the "
                                  "probe: its settings are re-read", self.port,
                                  fragment + protocol.PROBE)
                        self._reread()
                    return
            except ChopperTimeout:
                continue
        raise ChopperTimeout(f"the chopper on {self.port} does not answer (the probe got no "
                             f"reply in {SYNC_TRIES} tries): is it switched on?")

    def _discard(self) -> None:
        self._rx = b""
        self._transport.reset_input()

    def _read_reply(self, deadline: float) -> bytes:
        """One reply, through its prompt, or ChopperTimeout (with what came) at ``deadline``."""
        buf = self._rx
        while True:
            end = buf.find(protocol.PROMPT)
            if end >= 0:
                end += len(protocol.PROMPT)
                self._rx = buf[end:]
                self._prompt_at = self.clock()
                return buf[:end]
            chunk = self._transport.read(max(deadline - self.clock(), 0.0))
            if not chunk:
                # read() comes back empty only once its timeout has passed, so the
                # deadline has. Asking the clock again instead can spin: a clock that
                # moves in steps may stop a hair short of the deadline for good.
                self._rx = b""
                raise ChopperTimeout(f"no complete reply from the chopper on {self.port} within "
                                     f"{self.timeout:g} s", buf)
            buf += chunk


def _blade_of(index_or_model) -> Blade:
    if isinstance(index_or_model, Blade):
        return index_or_model
    if isinstance(index_or_model, str) and not _DIGITS.fullmatch(index_or_model):
        found = by_model(index_or_model)
        if found is None:
            raise NotAllowed(f"{index_or_model!r} is not a blade the MC2000B knows (see "
                             f"mc2000b.blades.BLADES)")
        return found
    return blade(whole_number("blade", index_or_model))
