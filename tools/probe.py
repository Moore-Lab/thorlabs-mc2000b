"""A read-only dump of an MC2000B: every query, its reply and what it means.

    python tools/probe.py               # the one MC2000B on USB
    python tools/probe.py --com COM9
    python tools/probe.py --com COM9 --json
    python tools/probe.py --com sim    # the simulator

It writes the lines in QUERIES and nothing else, framed and parsed by the
package's protocol layer (mc2000b.protocol) over its transport
(mc2000b.transport). Each of them ends in "?" and holds no "=", and Link.ask()
is the one place anything is written and refuses every other line, so this
cannot send a set, the driver's probe, a bare CR, restore or text. That is why it exists: on
2026-11-02 an earlier probe of this chopper, writing raw lines, sent enable=2,
and firmware 4.16 started the motor (docs/DESIGN.md).

It does not connect through the driver (mc2000b.driver.MC2000B) either,
because connecting the driver is not read-only: a driver that finds verbose on
turns it off. This reports verbose, and leaves it.

Windows opens a COM port for one program at a time, so press disconnect on the
panel's Chopper page first (the blade keeps doing what it was doing) and
connect again afterwards. Exit code 0 when every query was answered, 1 when one
was not, 2 for bad arguments, 3 when there is no chopper to ask.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Dict, List, Optional, Tuple

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from mc2000b import protocol                                     # noqa: E402
from mc2000b.blades import Blade, blade                          # noqa: E402
from mc2000b.errors import (ChopperError, ChopperTimeout, NotAllowed,  # noqa: E402
                            ProtocolError, TransportError)
from mc2000b.sim import COMMAND_LIST                             # noqa: E402

FIRMWARE = "4.16"
IDN_PREFIX = "THORLABS MC2000B"

# Every line this tool can write, in the order it asks. id? goes first, and an
# answer that is not an MC2000B's ends the run: nothing else is sent to an
# instrument this was not written for.
QUERIES = ("id?", "blade?", "ref?", "output?", "freq?", "phase?", "nharmonic?",
           "dharmonic?", "enable?", "locked?", "refoutfreq?", "input?", "intensity?",
           "oncycle?", "verbose?", "?")

# A line that reaches the chopper damaged (inside the deaf window after
# another program's last set, or glued to a fragment it left on the line)
# runs nothing and is answered with an error under the damaged echo. This is
# past the measured 75-100 ms window; the query is then asked once more.
RETRY_AFTER_S = 0.2

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_UNAVAILABLE, EXIT_INTERRUPTED = 0, 1, 2, 3, 130


class Link:
    """One open port, read one prompt-terminated reply at a time."""

    def __init__(self, transport, timeout: float) -> None:
        self.transport = transport
        self.timeout = timeout
        # The simulator brings its own time base; a real port has none.
        self.clock = getattr(transport, "clock", time.monotonic)
        self.sleep = getattr(transport, "sleep", time.sleep)
        self.dropped: List[str] = []
        self._rx = b""

    def ask(self, query: str) -> Tuple[str, float]:
        """``query``'s value, and the seconds its reply took."""
        # Checked at the one write rather than trusted from the tuple: whatever
        # is edited above, a line that ends in "?" and holds no "=" is a query.
        if query not in QUERIES or not query.endswith("?") or "=" in query:
            raise NotAllowed(f"{query!r} is not one of this tool's queries, and it sends "
                             f"nothing else")
        data = protocol.frame(query)
        for attempt in (1, 2):
            if attempt == 2:
                self.sleep(RETRY_AFTER_S)
            damaged = ""
            self.transport.reset_input()
            self._rx = b""
            sent = self.clock()
            self.transport.write(data)
            while True:
                raw = self._reply(sent + self.timeout)
                if raw is None:
                    break
                unsolicited, raw = protocol.own_reply(query, raw)
                if unsolicited:
                    self.dropped.append(f"unsolicited {unsolicited!r} before the reply to "
                                        f"{query!r}")
                reply = protocol.unpack(raw)
                if reply.echo == query:
                    return protocol.parse(query, raw), self.clock() - sent
                if reply.error:
                    damaged = f"it arrived as {reply.echo!r} ({reply.error})"
                    break
                # A late reply to an earlier query, or a stray line: this one's
                # own reply may still come.
                self.dropped.append(f"a reply to {reply.echo!r} while waiting for {query!r}")
        if damaged:
            raise ProtocolError(f"{query!r} was asked twice, and the second time {damaged}",
                                sent=query)
        raise ChopperTimeout(f"no reply to {query!r} within {self.timeout:g} s on the second "
                             f"try: is the chopper switched on?")

    def _reply(self, deadline: float) -> Optional[bytes]:
        """The next reply through its prompt, or None once ``deadline`` passes."""
        while True:
            end = self._rx.find(protocol.PROMPT)
            if end >= 0:
                end += len(protocol.PROMPT)
                raw, self._rx = self._rx[:end], self._rx[end:]
                return raw
            left = deadline - self.clock()
            # read() comes back empty only once its timeout has passed, so an
            # empty read is the deadline; asking a stepped clock again could spin.
            chunk = self.transport.read(left) if left > 0 else b""
            if not chunk:
                return None
            self._rx += chunk


def probe(transport, timeout: float = 1.0) -> dict:
    """Ask every query in QUERIES over ``transport``: the report, as a dict."""
    link = Link(transport, timeout)
    replies: List[dict] = []
    values: Dict[str, str] = {}
    error = ""
    for query in QUERIES:
        entry = {"query": query, "reply": None, "error": None, "ms": None, "meaning": ""}
        replies.append(entry)
        try:
            value, took = link.ask(query)
        except TransportError as exc:
            # No reply twice, or the link itself failed: whatever comes next
            # would only wait out the same timeout.
            entry["error"] = error = str(exc)
            break
        except ChopperError as exc:
            entry["error"] = str(exc)
            continue
        entry.update(reply=value, ms=round(took * 1000.0, 1))
        values[query] = value
        if query == "id?" and not value.startswith(IDN_PREFIX):
            entry["error"] = error = (f"{getattr(transport, 'name', 'the port')} answered id? with "
                                      f"{value!r}: not an MC2000B, so nothing more was sent")
            break
    meaning, settings, warnings, summary = interpret(values)
    for entry in replies:
        entry["meaning"] = meaning.get(entry["query"], "")
    idn = values.get("id?", "")
    match = re.search(r"\bvers\s+(\S+)", idn)
    return {
        "ok": not error and all(e["error"] is None for e in replies)
              and len(values) == len(QUERIES),
        "port": getattr(transport, "name", "?"),
        "backend": getattr(transport, "backend", "?"),
        "simulated": "SIMULATED" in idn,
        "idn": idn,
        "firmware": match.group(1) if match else "",
        "summary": summary,
        "settings": settings,
        "replies": replies,
        "warnings": warnings,
        "dropped": link.dropped,
        "error": error or next((e["error"] for e in replies if e["error"]), None),
    }


def _where(ring) -> str:
    return "blade" if ring.name == "single" else f"{ring.name} ring"


def _rings(b: Blade) -> str:
    return ", ".join(f"{'' if t.name == 'single' else t.name + ' '}{t.slots} slots "
                     f"{t.f_min:g}-{t.f_max:g} Hz" for t in b.tracks)


def _hz(value: float) -> str:
    return f"{round(value, 2):g} Hz"


def interpret(values: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, int], List[str], str]:
    """(what each reply means on the installed blade, the settings as integers,
    what looks wrong, a one-line summary)."""
    meaning: Dict[str, str] = {}
    warnings: List[str] = []
    settings: Dict[str, int] = {}
    for query, text in values.items():
        if query in ("id?", "?"):
            continue
        if re.fullmatch(r"[0-9]+", text):
            settings[query[:-1]] = int(text)
        else:
            warnings.append(f"{query} answered {text!r}, not a whole number")
    s = settings

    idn = values.get("id?", "")
    if idn:
        match = re.search(r"\bvers\s+(\S+)", idn)
        firmware = match.group(1) if match else ""
        meaning["id?"] = "simulated: no hardware" if "SIMULATED" in idn else ""
        if firmware != FIRMWARE:
            warnings.append(f"firmware {firmware or '(none in id?)'}: the deaf window and the "
                            f"enable quirk were measured on {FIRMWARE}; measure them again "
                            f"before trusting the driver with this one")

    b = ring = None
    ref_name = ""
    if "blade" in s:
        try:
            b = blade(s["blade"])
            meaning["blade?"] = f"{b.model} ({b.kind}: {_rings(b)})"
        except NotAllowed as exc:
            warnings.append(str(exc))
    if b is not None and "ref" in s:
        try:
            ref_name = b.ref_name(s["ref"])
            ring = b.ref_track(s["ref"])
        except NotAllowed as exc:
            warnings.append(str(exc))
    external = ring is not None and b.is_external(s["ref"])
    if ring is not None:
        meaning["ref?"] = (f"{ref_name}: the {_where(ring)} follows EXT REF IN x N / D" if external
                           else f"{ref_name}: freq sets the {_where(ring)}")
    if b is not None and "output" in s:
        try:
            meaning["output?"] = f"REF OUT emits {b.output_name(s['output'])}"
        except NotAllowed as exc:
            warnings.append(str(exc))
    if ring is not None and "freq" in s:
        if external:
            meaning["freq?"] = f"Hz, unused in {ref_name}: the ring follows EXT REF IN"
        else:
            meaning["freq?"] = (f"Hz on the {_where(ring)}: {ring.f_min:g}-{ring.f_max:g} Hz "
                                f"in {ref_name}")
            if not ring.f_min <= s["freq"] <= ring.f_max:
                warnings.append(f"freq? reads {s['freq']} Hz, outside the {ring.f_min:g}-"
                                f"{ring.f_max:g} Hz blades.py gives the {b.model}'s {_where(ring)}: "
                                f"blades.py and this firmware disagree")
    meaning["phase?"] = "degrees, 0-360"
    meaning["nharmonic?"] = "N: in EXT modes the ring runs at f_ext x N / D"
    meaning["dharmonic?"] = "D"
    running = s.get("enable") == 1
    if "enable" in s:
        meaning["enable?"] = {0: "standby", 1: "running"}.get(s["enable"], "")
        if s["enable"] not in (0, 1):
            warnings.append(f"enable? reads {s['enable']}: only 0 and 1 were expected")
    if "locked" in s:
        meaning["locked?"] = (("locked" if s["locked"] else "not locked") if running else
                              "means nothing in standby: it keeps its value after a stop")
    meaning["refoutfreq?"] = "Hz at REF OUT" + ("" if running else " (0 in standby)")
    if "input" in s:
        meaning["input?"] = "Hz measured at EXT REF IN" + (" (no signal)" if s["input"] == 0
                                                           else "")
    meaning["intensity?"] = "display brightness, 1-10"
    if b is not None:
        meaning["oncycle?"] = ("% on cycle: set it to the blade's physical setting"
                               if b.adjustable_duty else "% on cycle, used only by the MC1F10A")
    if "verbose" in s:
        meaning["verbose?"] = "off" if s["verbose"] == 0 else "on"
        if s["verbose"] != 0:
            warnings.append("verbose is on: the chopper sends unsolicited status lines that land "
                            "inside replies (the driver turns it off when it connects; this "
                            "leaves it)")
    if "?" in values:
        listing = values["?"].split("\r")
        if listing == list(COMMAND_LIST):
            meaning["?"] = f"firmware {FIRMWARE}'s list, line for line"
        else:
            added = [line for line in listing if line not in COMMAND_LIST]
            gone = [line for line in COMMAND_LIST if line not in listing]
            meaning["?"] = f"differs from firmware {FIRMWARE}'s list"
            warnings.append(f"the command list is not firmware {FIRMWARE}'s: new {added}, "
                            f"gone {gone}")

    summary = ""
    if b is not None and ring is not None and {"freq", "nharmonic", "dharmonic"} <= set(s):
        n, d = s["nharmonic"], s["dharmonic"]
        if external:
            f_ref = s.get("input", 0) * n / d
            source = f"following EXT REF IN x {n}/{d} on the {_where(ring)} ({ref_name})"
        else:
            f_ref = float(s["freq"])
            source = f"set to {s['freq']} Hz on the {_where(ring)} ({ref_name})"
        state = "running" if running else "standby"
        summary = f"{b.model} {state}, {source}"
        if running:
            chop = ", ".join(f"{name} {_hz(hz)}" for name, hz in
                             b.chop_frequencies(s["ref"], f_ref).items())
            lock = "locked" if s.get("locked") else "not locked"
            summary += f": chopping {chop}, {lock}"
    return meaning, settings, warnings, summary


def _open(spec: str):
    """The transport for ``--com``: "sim", "auto" or a port name."""
    if spec.lower() == "sim":
        from mc2000b.sim import SimMC2000B, SimTransport
        return SimTransport(SimMC2000B())
    if spec.lower() in ("", "auto"):
        from mc2000b.ports import find_choppers
        found = find_choppers()
        if not found:
            raise TransportError("no MC2000B found on USB (is it plugged in and switched on?)")
        if len(found) > 1:
            ports = ", ".join(str(c["port"]) for c in found)
            raise TransportError(f"{len(found)} MC2000B choppers found ({ports}): name one "
                                 f"with --com")
        spec = str(found[0]["port"])
    from mc2000b.transport import open_transport
    return open_transport(spec)


def run(spec: str, timeout: float) -> Tuple[dict, int]:
    """Open, probe, close: the report and the exit code. Never raises a ChopperError."""
    try:
        transport = _open(spec.strip())
    except ChopperError as exc:
        return {"ok": False, "port": spec, "error": str(exc)}, EXIT_UNAVAILABLE
    try:
        report = probe(transport, timeout)
    finally:
        transport.close()
    if report["ok"]:
        return report, EXIT_OK
    # No answer to id?, or an instrument that is not an MC2000B: no chopper to ask.
    return report, EXIT_FAIL if report["idn"].startswith(IDN_PREFIX) else EXIT_UNAVAILABLE


def render(report: dict) -> List[str]:
    """The report for a person to read."""
    if "replies" not in report:
        return []
    lines = [f"{report['port']} ({report['backend']}): {report['idn'] or 'no identification'}"]
    if report["summary"]:
        lines.append(report["summary"])
    lines.append("")
    for e in report["replies"]:
        if e["query"] == "id?" and e["error"] is None:
            continue
        if e["error"] is not None and e["reply"] is None:
            lines.append(f"  {e['query']:<12} {'-':<10} {'':>8}  {e['error']}")
            continue
        shown = e["reply"]
        if e["query"] == "?":
            count = len(shown.split("\r"))
            shown = f"{count} lines"
        lines.append(f"  {e['query']:<12} {shown:<10} {e['ms']:>5.0f} ms  {e['meaning']}")
    for warning in report["warnings"]:
        lines.append(f"warning: {warning}")
    for dropped in report["dropped"]:
        lines.append(f"dropped: {dropped}")
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tools/probe.py",
        description="Read every setting of a Thorlabs MC2000B and print it. Sends queries "
                    "only: no set, ever.")
    parser.add_argument("--com", default="auto", metavar="auto|sim|COMn",
                        help="the chopper: auto (default) is the one MC2000B on USB, found by "
                             "its USB descriptor; COM9 names it; sim is the simulator")
    parser.add_argument("--json", action="store_true",
                        help="print the report as one JSON object, and nothing else")
    parser.add_argument("--timeout", type=float, default=1.0, metavar="S",
                        help="seconds to wait for each reply (default 1; the chopper answers "
                             "in 15-30 ms)")
    args = parser.parse_args(argv)
    if not 0 < args.timeout <= 60:
        parser.error("--timeout must be above 0 and at most 60 s")
    try:
        report, code = run(args.com, args.timeout)
    except KeyboardInterrupt:
        report, code = {"ok": False, "port": args.com, "error": "interrupted (Ctrl+C)"}, \
            EXIT_INTERRUPTED
    except Exception as exc:
        # A bug here, not a diagnosis of the chopper: still one line, not a traceback.
        report, code = {"ok": False, "port": args.com,
                        "error": f"{type(exc).__name__}: {exc}"}, EXIT_FAIL
    if args.json:
        print(json.dumps(report))
        return code
    for line in render(report):
        print(line)
    if report.get("error"):
        print(f"error: {report['error']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
