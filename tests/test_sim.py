"""The simulator against docs/transcripts/fw-4.16.md, byte for byte.

The transcript is parsed here, not copied: every code line of it that holds a
"<CR>" is replayed against SimMC2000B and the reply compared exactly, and
test_every_transcript_line_is_replayed fails if a line is added that nothing
replays. The one deliberate difference is the id? line, which says SIMULATED.
"""

import os
import re

import pytest

from mc2000b.blades import BLADES
from mc2000b.errors import TransportError
from mc2000b.sim import (COMMAND_LIST, DEAF_WINDOW_S, IDN, RIG_SETTINGS, SIM_ASSUMPTIONS,
                         SIM_PORT, ManualClock, SimMC2000B, SimTransport)

DOC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "docs", "transcripts", "fw-4.16.md")
PROMPT = b"\r> "
HW_IDN = b"THORLABS MC2000B Optical Chopper vers 4.16"


def _sections():
    """{heading: [code lines, without their 4-space indent]}."""
    sections, current = {}, None
    with open(DOC, encoding="utf-8") as f:
        for line in f.read().splitlines():
            if line.startswith("## "):
                current = line[3:].strip()
                sections[current] = []
            elif current and line.startswith("    "):
                sections[current].append(line[4:])
    return sections


def _section(prefix):
    return next(lines for heading, lines in _sections().items() if heading.startswith(prefix))


def _wire(text):
    """Transcript notation -> bytes: <CR> is CR, \\t a TAB, and the final '>' the prompt."""
    end = text.rindex("<CR>>") + len("<CR>>")
    return (text[:end].replace("<CR>", "\r").replace("\\t", "\t") + " ").encode("ascii")


def _exchange(text):
    """'freq?<CR>258<CR>>   (note)' -> ('freq?', b'freq?\\r258\\r> ', '(note)')."""
    end = text.rindex("<CR>>") + len("<CR>>")
    wire = _wire(text)
    return wire.split(b"\r", 1)[0].decode("ascii"), wire, text[end:].strip()


def _rig(**kwargs):
    clock = ManualClock()
    return SimMC2000B(clock=clock, **kwargs), clock


def _talk(sim, clock, command, *, wait=1.0):
    """Send one line, then collect bytes until a prompt (waiting on the sim's clock)."""
    sim.receive(command.encode("latin-1") + b"\r")
    out, waited = b"", 0.0
    while not out.endswith(PROMPT) and waited < wait:
        out += sim.transmit()
        if not out.endswith(PROMPT):
            clock.sleep(0.005)
            waited += 0.005
    return out


def _simulated(expected):
    return expected.replace(HW_IDN + b"\r", IDN.encode("ascii") + b"\r")


# -- the transcript, section by section --------------------------------------
def test_queries_in_standby():
    lines = _section("Queries")
    assert len(lines) == 20
    sim, clock = _rig()
    for line in lines:
        sent, expected, _ = _exchange(line)
        assert _talk(sim, clock, sent) == _simulated(expected), line
        clock.sleep(1.0)


def test_the_id_line_is_the_only_difference_and_says_simulated():
    sim, clock = _rig()
    reply = _talk(sim, clock, "id?")
    assert reply == b"id?\r" + IDN.encode() + PROMPT
    assert IDN == HW_IDN.decode() + " SIMULATED"
    differing = [line for line in _section("Queries") + _section("Sets")
                 if _simulated(_exchange(line)[1]) != _exchange(line)[1]]
    assert differing == [_section("Queries")[0]]


def test_the_command_list():
    lines = _section("The command list")
    sent, expected, _ = _exchange("".join(lines))
    assert sent == "?" and len(expected) == 918
    sim, clock = _rig()
    assert _talk(sim, clock, "?") == expected
    assert b"\r".join(line.encode() for line in COMMAND_LIST) in expected


def test_sets_and_their_errors_in_order():
    lines = _section("Sets")
    assert len(lines) == 21
    sim, clock = _rig()
    for line in lines:
        sent, expected, _ = _exchange(line)
        assert _talk(sim, clock, sent) == expected, line
        clock.sleep(1.0)
    # The two that move things: "enable=2" started the motor, "enable=0" stopped it.
    assert sim.lines.count("enable=2") == 1 and sim.settings["enable"] == 0
    assert (sim.settings["nharmonic"], sim.settings["dharmonic"]) == (3, 2)


def test_enable_with_any_nonzero_value_starts_the_motor():
    # Faithful on purpose: the driver, not the sim, is what refuses enable=2.
    for value in ("2", "-1", "99999"):
        sim, clock = _rig()
        assert _talk(sim, clock, f"enable={value}") == f"enable={value}".encode() + PROMPT
        assert sim.settings["enable"] == 1
        clock.sleep(1.0)
        assert _talk(sim, clock, "enable?") == b"enable?\r1" + PROMPT


def _deaf_pairs():
    lines = [line for line in _section("The deaf window") if "<CR>>" in line]
    pairs = []
    for first, second in zip(lines[0::2], lines[1::2]):
        intended = re.search(r'"([^"]+)"', _exchange(first)[2] + " " + _exchange(second)[2])
        pairs.append((_exchange(first), intended.group(1), _exchange(second)))
    return pairs


def test_the_deaf_window_truncations():
    pairs = _deaf_pairs()
    assert [intended for _, intended, _ in pairs] == ["freq?", "phase?", "ref=4"]
    for (set_cmd, set_reply, _), intended, (truncated, truncated_reply, _) in pairs:
        sim, clock = _rig()
        assert _talk(sim, clock, set_cmd) == set_reply
        assert _talk(sim, clock, intended) == truncated_reply
        assert list(sim.truncated) == [truncated] and truncated == intended[:2]
    # "ref=4" arrived as "re": nothing ran.
    assert sim.settings["ref"] == RIG_SETTINGS["ref"]


def _timing_rows():
    rows = []
    for line in _section("The deaf window"):
        m = re.match(r"(\S+)\s+([\d, ]+) ms( and more)?\s+->\s+(TRUNCATED|intact)", line)
        if m:
            delays = [int(d) for d in m.group(2).split(",")]
            rows.append((m.group(1), delays, bool(m.group(3)), m.group(4) == "TRUNCATED"))
    return rows


def test_the_deaf_window_timing():
    rows = _timing_rows()
    assert [r[0] for r in rows] == ["phase=0", "phase=0", "intensity=9"]
    truncated_reply = _wire(re.search(r'"(id<CR>[^"]*)"', " ".join(
        _section("The deaf window"))).group(1) + "<CR>>")
    assert truncated_reply == b"id\rCommand error> CMD_NOT_DEFINED" + PROMPT
    intact_reply = b"id?\r" + IDN.encode() + PROMPT
    for set_cmd, delays, and_more, truncates in rows:
        if and_more:
            delays = delays + [delays[0] + 50, delays[0] + 400]
        for delay_ms in delays:
            sim, clock = _rig()
            assert _talk(sim, clock, set_cmd) == set_cmd.encode() + PROMPT
            clock.sleep(delay_ms / 1000)
            expected = truncated_reply if truncates else intact_reply
            assert _talk(sim, clock, "id?") == expected, (set_cmd, delay_ms)
    assert 0.075 < DEAF_WINDOW_S < 0.100


def test_a_bare_cr_in_the_deaf_window_is_answered_once_it_closes():
    sim, clock = _rig()
    _talk(sim, clock, "phase=0")
    sent_at = clock()
    assert _talk(sim, clock, "") == b"\rCommand error> CMD_NOT_DEFINED" + PROMPT
    assert clock() - sent_at >= DEAF_WINDOW_S - 0.005
    assert list(sim.truncated) == []
    assert _talk(sim, clock, "id?") == b"id?\r" + IDN.encode() + PROMPT


def test_the_lock_flag_is_stale_in_standby():
    lines = _section("Lock flag")
    exchanges = [_exchange(line) for line in lines if "<CR>>" in line]
    assert [sent for sent, _, _ in exchanges] == ["enable?", "locked?", "refoutfreq?"]
    sim, clock = _rig()
    assert _talk(sim, clock, "enable=1") == b"enable=1" + PROMPT
    clock.sleep(60.0)                              # "running ~1 min at 258 Hz INT-INNER"
    assert _talk(sim, clock, "locked?") == b"locked?\r1" + PROMPT
    assert _talk(sim, clock, "refoutfreq?") == b"refoutfreq?\r258" + PROMPT
    assert _talk(sim, clock, "enable=0") == b"enable=0" + PROMPT
    clock.sleep(1.0)
    for sent, expected, _ in exchanges:
        assert _talk(sim, clock, sent) == expected


def test_the_initial_settings_are_the_rigs():
    text = " ".join(_section("Initial settings"))
    assert {k: int(v) for k, v in re.findall(r"(\w+) (\d+)", text)} == RIG_SETTINGS
    assert SimMC2000B().settings == RIG_SETTINGS


def test_every_transcript_line_is_replayed():
    replayed = (len(_section("Queries")) + len(_section("The command list"))
                + len(_section("Sets")) + 2 * len(_deaf_pairs())
                + sum("<CR>" in line for line in _section("The deaf window") if "->" in line)
                + sum("<CR>>" in line for line in _section("Lock flag")))
    with_cr = sum("<CR>" in line for lines in _sections().values() for line in lines)
    assert replayed == with_cr == 64


# -- beyond the transcript ---------------------------------------------------
def test_ranges_follow_the_blade_and_ring():
    sim, clock = _rig()
    for command, code in [("ref=0", ""), ("freq=5000", ""), ("freq=10001", "CMD_ARG_RANGE_ERR"),
                          ("ref=4", "CMD_ARG_RANGE_ERR"), ("blade=15", "CMD_ARG_RANGE_ERR"),
                          ("blade=5", ""), ("ref=2", "CMD_ARG_RANGE_ERR"),
                          ("output=2", "CMD_ARG_RANGE_ERR"), ("freq=199", "CMD_ARG_RANGE_ERR"),
                          ("intensity=0", "CMD_ARG_RANGE_ERR"),
                          ("intensity=11", "CMD_ARG_RANGE_ERR"),
                          ("oncycle=51", "CMD_ARG_RANGE_ERR"), ("freq=+5", "CMD_ARG_INVALID"),
                          ("freq=0300", ""), ("text?", "CMD_NOT_DEFINED"),
                          ("restore?", "CMD_NOT_DEFINED"), ("freq?\n", "CMD_NOT_DEFINED")]:
        error = f"\rCommand error> {code}".encode() if code else b""
        assert _talk(sim, clock, command) == command.encode() + error + PROMPT, command
        clock.sleep(1.0)
    assert sim.settings["blade"] == 5 and sim.settings["freq"] == 300


def test_standby_only_sets_are_ignored_while_running():
    sim, clock = _rig()
    _talk(sim, clock, "enable=1")
    for command in ("ref=0", "output=0", "nharmonic=2", "dharmonic=2", "blade=1", "oncycle=20"):
        assert _talk(sim, clock, command) == command.encode() + PROMPT
    assert {k: sim.settings[k] for k in ("ref", "output", "nharmonic", "dharmonic", "blade",
                                         "oncycle")} == \
        {k: RIG_SETTINGS[k] for k in ("ref", "output", "nharmonic", "dharmonic", "blade",
                                      "oncycle")}
    # freq and phase do change in run mode.
    assert _talk(sim, clock, "freq=300") == b"freq=300" + PROMPT
    clock.sleep(1.0)
    assert _talk(sim, clock, "phase=90") == b"phase=90" + PROMPT
    assert (sim.settings["freq"], sim.settings["phase"]) == (300, 90)


def test_the_pll_spins_up_locks_and_relocks():
    sim, clock = _rig()
    _talk(sim, clock, "enable=1")
    clock.sleep(1.0)
    assert _talk(sim, clock, "locked?") == b"locked?\r0" + PROMPT
    clock.sleep(4.0)
    assert _talk(sim, clock, "locked?") == b"locked?\r1" + PROMPT
    _talk(sim, clock, "freq=500")
    clock.sleep(0.2)
    assert _talk(sim, clock, "locked?") == b"locked?\r0" + PROMPT
    clock.sleep(5.0)
    assert _talk(sim, clock, "locked?") == b"locked?\r1" + PROMPT
    assert _talk(sim, clock, "refoutfreq?") == b"refoutfreq?\r500" + PROMPT


@pytest.mark.parametrize("output, hz", [(0, 258), (1, 2580), (2, 258)])
def test_refout_follows_its_mode(output, hz):
    sim, clock = _rig(settings={"output": output})
    _talk(sim, clock, "enable=1")
    clock.sleep(10.0)
    assert _talk(sim, clock, "refoutfreq?") == f"refoutfreq?\r{hz}".encode() + PROMPT


def test_a_dual_blade_reports_sum_and_difference():
    blade = next(b for b in BLADES.values() if b.model == "MC2F57B")
    for output, hz in [(1, 70), (2, 50), (3, 120), (4, 20)]:
        sim, clock = _rig(settings={"blade": blade.index, "ref": 0, "freq": 70,
                                    "output": output})
        _talk(sim, clock, "enable=1")
        clock.sleep(10.0)
        assert _talk(sim, clock, "refoutfreq?") == f"refoutfreq?\r{hz}".encode() + PROMPT


def test_blade_and_ring_changes_fit_the_other_settings():
    sim, clock = _rig(settings={"ref": 0, "freq": 5000})     # MC1F10HP, INT-OUTER
    _talk(sim, clock, "ref=1")                 # INT-INNER: the same blade speed is 500 Hz
    assert sim.settings["freq"] == 500
    clock.sleep(1.0)
    _talk(sim, clock, "blade=1")               # MC1F10: refs 0-1, outputs 0-1
    assert (sim.settings["ref"], sim.settings["output"], sim.settings["freq"]) == (1, 0, 500)
    clock.sleep(1.0)
    _talk(sim, clock, "blade=5")               # MC1F100: 200-10000 Hz
    clock.sleep(1.0)
    _talk(sim, clock, "freq=200")
    clock.sleep(1.0)
    _talk(sim, clock, "blade=1")               # back to 20-1000 Hz: 200 fits
    assert sim.settings["freq"] == 200


class _Source:
    def __init__(self, frequency=258.0, high_v=3.3, low_v=0.0):
        self.frequency, self.high_v, self.low_v = frequency, high_v, low_v

    def __call__(self):
        return {"frequency": self.frequency, "high_v": self.high_v, "low_v": self.low_v}


def test_ext_ref_in_reads_only_ttl():
    source = _Source()
    # In an INT mode input? is the internal reference, latched (measured 11-02);
    # EXT REF IN is what it reads in an EXT mode (assumed: CH2 has not driven it yet).
    sim, clock = _rig(external=source, settings={"ref": 3})
    assert _talk(sim, clock, "input?") == b"input?\r258" + PROMPT
    source.high_v = 1.5                         # not a TTL high
    assert _talk(sim, clock, "input?") == b"input?\r0" + PROMPT
    source.high_v, source.low_v = 3.3, 1.2      # not a TTL low
    assert _talk(sim, clock, "input?") == b"input?\r0" + PROMPT
    source.low_v, source.frequency = 0.0, 0
    assert _talk(sim, clock, "input?") == b"input?\r0" + PROMPT
    assert sim.input_faults == []


def test_ext_ref_in_records_every_rating_violation():
    source = _Source(high_v=6.0)
    sim, clock = _rig(external=source)
    _talk(sim, clock, "input?")
    _talk(sim, clock, "input?")
    assert len(sim.input_faults) == 1 and "6.00 V" in sim.input_faults[0]
    source.high_v, source.low_v = 3.3, -0.5
    _talk(sim, clock, "input?")
    assert len(sim.input_faults) == 2 and "-0.50 V" in sim.input_faults[1]


@pytest.mark.parametrize("frequency, n, d, locks", [
    (258, 1, 1, True), (86, 3, 1, True), (516, 1, 2, True),
    (5000, 1, 1, False), (10, 1, 1, False), (0, 1, 1, False),
])
def test_external_mode_locks_only_in_range(frequency, n, d, locks):
    sim, clock = _rig(external=_Source(frequency), settings={"ref": 3, "nharmonic": n,
                                                             "dharmonic": d})
    _talk(sim, clock, "enable=1")
    clock.sleep(10.0)
    assert _talk(sim, clock, "locked?") == (b"locked?\r1" if locks else b"locked?\r0") + PROMPT
    if locks:
        hz = round(frequency * n / d)
        assert _talk(sim, clock, "refoutfreq?") == f"refoutfreq?\r{hz}".encode() + PROMPT


def test_losing_the_external_reference_unlocks():
    source = _Source(258)
    sim, clock = _rig(external=source, settings={"ref": 3})
    _talk(sim, clock, "enable=1")
    clock.sleep(10.0)
    assert _talk(sim, clock, "locked?") == b"locked?\r1" + PROMPT
    source.frequency = 0
    clock.sleep(1.0)
    assert _talk(sim, clock, "locked?") == b"locked?\r0" + PROMPT


def test_restore_and_text_are_faithful_and_recorded():
    sim, clock = _rig()
    assert _talk(sim, clock, "text=1") == b"text=1" + PROMPT
    assert _talk(sim, clock, "restore") == b"restore" + PROMPT
    assert sim.forbidden == ["text=1", "restore"]
    assert sim.settings["freq"] == 100 and sim.settings["ref"] == 0


def test_verbose_sends_unsolicited_status_lines():
    sim, clock = _rig(settings={"verbose": 1})
    assert _talk(sim, clock, "enable=1").startswith(b"STATUS RUN\r")
    clock.sleep(10.0)
    assert sim.transmit() == b"STATUS LOCKED\r"


def test_sim_transport():
    clock = ManualClock()
    transport = SimTransport(SimMC2000B(clock=clock), max_read=4)
    assert (transport.name, transport.backend) == (SIM_PORT, "sim")
    assert transport.clock is clock
    before = clock()
    assert transport.read(0.5) == b""
    assert clock() - before == pytest.approx(0.5)
    transport.write(b"id?\r")
    assert transport.read(1.0) == b"id?\r"
    transport.reset_input()
    assert transport.read(0.0) == b""
    assert list(transport.writes) == [b"id?\r"]
    transport.close()
    transport.close()
    with pytest.raises(TransportError):
        transport.write(b"id?\r")


def test_assumptions_are_written_down():
    assert len(SIM_ASSUMPTIONS) >= 10
    assert all(isinstance(a, str) and a.strip() for a in SIM_ASSUMPTIONS)
