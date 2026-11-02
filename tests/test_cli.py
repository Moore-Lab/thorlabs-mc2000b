"""cli.py: every command on the simulator, the --json shape, exit codes, and no tracebacks.

The port finder and the serial transport are replaced in sys.modules by fakes
backed by simulators, so "auto" and "COMn" run through the real code paths
while no real port can be opened. ``--com sim`` is pointed at one simulator
per test on a ManualClock: it keeps its state across commands the way hardware
does, and spin-ups and deaf windows cost no wall time. Two tests run the real
``python -m mc2000b.cli`` in a subprocess, on the simulator only.
"""

import json
import logging
import os
import subprocess
import sys
import types

import pytest

from mc2000b import cli
from mc2000b.controller import STATE_KEYS, Chopper
from mc2000b.errors import TransportError
from mc2000b.sim import COMMAND_LIST, RIG_SETTINGS, ManualClock, SimMC2000B, SimTransport

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READINGS = [k for k in STATE_KEYS if k not in ("connected", "simulated", "port", "backend",
                                               "idn", "firmware", "error", "notes",
                                               "standby_only")]


class FakePort(SimTransport):
    backend = "fake"


class Usb:
    """The USB bus: simulated choppers behind what look like real ports."""

    def __init__(self):
        self.devices = {}
        self.failures = {}
        self.opened = []
        self.searches = 0

    def plug(self, port):
        self.devices[port] = SimMC2000B(clock=ManualClock())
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


@pytest.fixture(autouse=True)
def usb(monkeypatch):
    fake = Usb()
    monkeypatch.setitem(sys.modules, "mc2000b.ports",
                        types.SimpleNamespace(find_choppers=fake.find_choppers))
    monkeypatch.setitem(sys.modules, "mc2000b.transport",
                        types.SimpleNamespace(open_transport=fake.open_transport))
    return fake


class Source:
    def __init__(self, frequency=0.0, high_v=3.3, low_v=0.0):
        self.frequency, self.high_v, self.low_v = frequency, high_v, low_v

    def __call__(self):
        return {"frequency": self.frequency, "high_v": self.high_v, "low_v": self.low_v}


@pytest.fixture
def source():
    return Source()


@pytest.fixture
def sim(monkeypatch, source):
    """The simulator behind --com sim, kept across the commands of one test."""
    s = SimMC2000B(clock=ManualClock(), external=source)
    real = cli.make_chopper

    def make(port):
        if str(port).strip().lower() == "sim":
            return Chopper(sim=s)
        return real(port)

    monkeypatch.setattr(cli, "make_chopper", make)
    return s


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    assert "Traceback" not in out + err
    return code, out, err


def jrun(capsys, *argv):
    code, out, err = run(capsys, "--json", *argv)
    lines = out.splitlines()
    assert len(lines) == 1, out
    doc = json.loads(lines[0])
    assert doc["ok"] is (code == 0)
    assert isinstance(doc["command"], str)
    if not doc["ok"]:
        assert doc["error"] and doc["error_type"]
    return code, doc


def sim_run(capsys, *argv):
    return jrun(capsys, "--com", "sim", *argv)


def _sets(s):
    return [line for line in s.lines if "=" in line]


# -- help -----------------------------------------------------------------------------
def test_help_names_every_command_and_the_rules(capsys):
    code, out, _ = run(capsys, "--help")
    assert code == 0
    out = " ".join(out.split())
    for command in cli.COMMANDS:
        assert command in out
    for text in ("--restart", "standby", "EXT REF IN", "20-1000", "0-360", "1-15", "1-10",
                 "1-50 %", "restore", "ANY nonzero", "exit codes", "--json", "SIMULATED"):
        assert text in out, text


@pytest.mark.parametrize("command,needles", [
    ("discover", ["opens no port"]),
    ("status", ["changes nothing"]),
    ("id", ["id?"]),
    ("commands", ["'?'"]),
    ("start", ["--wait-lock", "seconds", "keeps running"]),
    ("stop", ["coasts"]),
    ("set", ["--freq HZ", "whole Hz", "20-1000", "0-360", "1-15", "1-10", "1-50 %",
             "Standby only", "--restart", "Allowed while running", "INT-INNER", "EXT-INNER",
             "TARGET"]),
    ("blade", ["--yes", "MC1F10HP", "MC2F5360", "optical head", "standby"]),
    ("wait-lock", ["--timeout S", "seconds to wait for the lock"]),
    ("selftest", ["simulated MC2000B", "Always the simulator", "nothing unsafe"]),
])
def test_every_command_help_states_what_it_does(capsys, command, needles):
    code, out, _ = run(capsys, command, "--help")
    assert code == 0
    out = " ".join(out.split())
    for needle in needles:
        assert needle in out, needle


# -- reading ----------------------------------------------------------------------------
def test_status_json_is_the_state(capsys, sim):
    code, doc = sim_run(capsys, "status")
    assert code == 0
    assert set(doc) == {"ok", "command", "summary"} | set(STATE_KEYS)
    assert doc["command"] == "status"
    assert doc["connected"] and doc["simulated"] and doc["port"] == "SIM"
    assert doc["idn"] == "THORLABS MC2000B Optical Chopper vers 4.16 SIMULATED"
    assert (doc["blade"]["model"], doc["frequency"], doc["reference"]["name"],
            doc["output"]["name"], doc["running"]) == ("MC1F10HP", 258, "INT-INNER", "INNER",
                                                       False)
    assert doc["summary"] == "MC1F10HP standby, set to chop at 258 Hz on the inner ring (INT-INNER) (simulated)"
    assert _sets(sim) == []


def test_status_text(capsys, sim):
    code, out, err = run(capsys, "--com", "sim", "status")
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert lines[0] == "MC1F10HP standby, set to chop at 258 Hz on the inner ring (INT-INNER) (simulated)"
    assert any(line.startswith("frequency") and "258 Hz" in line for line in lines)
    assert any(line.startswith("allowed") and "20-1000 Hz on the inner ring" in line
               for line in lines)
    assert "note: simulated chopper: no hardware is being driven" in lines


def test_global_flags_after_the_command(capsys, sim):
    code, out, _ = run(capsys, "status", "--json", "--com", "sim")
    assert code == 0 and json.loads(out)["simulated"] is True


def test_id(capsys, sim):
    code, doc = sim_run(capsys, "id")
    assert code == 0
    assert doc["idn"].endswith("SIMULATED") and doc["firmware"] == "4.16"
    code, out, _ = run(capsys, "--com", "sim", "id")
    assert out.strip() == "THORLABS MC2000B Optical Chopper vers 4.16 SIMULATED"


def test_commands_is_the_chopper_listing(capsys, sim):
    code, doc = sim_run(capsys, "commands")
    assert code == 0
    assert doc["commands"] == "\n".join(COMMAND_LIST)
    code, out, _ = run(capsys, "--com", "sim", "commands")
    assert "\t" not in out and "oncycle?" in out


def test_timeout_reaches_the_driver(sim):
    args = cli.build_parser().parse_args(["--com", "sim", "--timeout", "2.5", "status"])
    chopper = Chopper(sim=sim)
    ctx = cli.Ctx(args, chopper)
    assert ctx.chopper().driver.timeout == 2.5
    chopper.close()


def test_wait_lock_timeout_is_its_own(capsys):
    args = cli.build_parser().parse_args(["--timeout", "2", "wait-lock", "--timeout", "7"])
    assert (args.timeout, args.lock_timeout) == (2.0, 7.0)
    args = cli.build_parser().parse_args(["wait-lock"])
    assert (args.timeout, args.lock_timeout) == (cli.DEFAULT_TIMEOUT_S, cli.DEFAULT_LOCK_WAIT_S)


# -- the blade running --------------------------------------------------------------------
def test_start_and_stop_persist_on_one_chopper(capsys, sim):
    code, doc = sim_run(capsys, "start", "--wait-lock", "10")
    assert code == 0 and doc["running"] and doc["locked"] and doc["refout_hz"] == 258
    assert doc["summary"].startswith("MC1F10HP running, chopping at 258 Hz on the inner ring (INT-INNER), locked")
    code, doc = sim_run(capsys, "status")
    assert doc["running"] and doc["locked"]
    code, doc = sim_run(capsys, "stop")
    assert code == 0 and not doc["running"] and not doc["locked"]
    assert sim.settings["enable"] == 0


def test_start_when_running_sends_nothing(capsys, sim):
    sim_run(capsys, "start")
    code, doc = sim_run(capsys, "start", "--wait-lock", "10")
    assert code == 0 and doc["locked"]
    assert any("already running" in n for n in doc["notes"])
    assert [line for line in sim.lines if line.startswith("enable=")] == ["enable=1"]


def test_start_without_lock_fails_and_leaves_it_running(capsys, sim):
    sim_run(capsys, "set", "--ref", "EXT-INNER")
    code, doc = sim_run(capsys, "start", "--wait-lock", "3")
    assert code == cli.EXIT_FAIL and doc["error_type"] == "not_locked"
    assert "did not lock within 3 s" in doc["error"] and "EXT REF IN reads 0 Hz" in doc["error"]
    assert doc["running"] and not doc["locked"]


def test_wait_lock(capsys, sim):
    code, doc = sim_run(capsys, "wait-lock")
    assert code == cli.EXIT_FAIL and doc["error"] == "the blade is not running: start it first"
    sim_run(capsys, "start")
    code, doc = sim_run(capsys, "wait-lock", "--timeout", "10")
    assert code == 0 and doc["locked"] and 0 < doc["waited_s"] <= 10
    code, out, _ = run(capsys, "--com", "sim", "wait-lock")
    assert code == 0 and "locked after" in out


def test_wait_lock_out_of_range_says_why(capsys, sim, source):
    source.frequency = 250.0
    sim_run(capsys, "set", "--ref", "EXT-INNER")
    code, doc = sim_run(capsys, "start", "--wait-lock", "10")
    assert code == 0 and doc["ext_input_hz"] == 250 and doc["refout_hz"] == 250
    source.frequency = 1500.0
    code, doc = sim_run(capsys, "wait-lock", "--timeout", "4")
    assert code == cli.EXIT_FAIL and "outside the inner ring" in doc["error"]
    assert sim.input_faults == []


# -- settings -----------------------------------------------------------------------------
def test_set_reads_back(capsys, sim):
    code, doc = sim_run(capsys, "set", "--freq", "300", "--phase", "90", "--intensity", "5")
    assert code == 0
    assert (doc["frequency"], doc["phase"], doc["intensity"]) == (300, 90, 5)
    assert doc["changed"] == {"frequency": 300, "phase": 90, "intensity": 5}
    assert sim.settings["freq"] == 300 and not sim.truncated


def test_set_by_name_any_case_or_code(capsys, sim):
    sim_run(capsys, "set", "--freq", "100")
    code, doc = sim_run(capsys, "set", "--ref", "int-outer", "--output", "0")
    assert code == 0
    assert doc["reference"]["name"] == "INT-OUTER" and doc["output"]["name"] == "TARGET"
    assert doc["freq_range"] == [200.0, 10000.0]
    assert doc["frequency"] == 1000            # the same blade speed, on the outer ring
    assert any("moved the frequency from 100 to 1000 Hz" in n for n in doc["notes"])


def test_set_unknown_name_refused(capsys, sim):
    code, doc = sim_run(capsys, "set", "--ref", "SIDEWAYS")
    assert code == cli.EXIT_FAIL and doc["error_type"] == "refused"
    assert "INT-INNER" in doc["error"] and doc["connected"]
    assert _sets(sim) == []


def test_out_of_range_refused_before_sending(capsys, sim):
    code, doc = sim_run(capsys, "set", "--freq", "1001")
    assert code == cli.EXIT_FAIL and doc["error_type"] == "refused"
    assert "20-1000 Hz" in doc["error"]
    assert doc["frequency"] == 258 and doc["summary"].startswith("MC1F10HP standby")
    assert _sets(sim) == []


def test_oncycle_on_the_wrong_blade(capsys, sim):
    code, doc = sim_run(capsys, "set", "--oncycle", "20")
    assert code == cli.EXIT_FAIL and "MC1F10A" in doc["error"]


def test_standby_only_while_running_needs_restart(capsys, sim):
    sim_run(capsys, "start", "--wait-lock", "10")
    code, doc = sim_run(capsys, "set", "--ref", "INT-OUTER")
    assert code == cli.EXIT_FAIL and "--restart" in doc["error"]
    assert doc["running"] and doc["reference"]["name"] == "INT-INNER"
    code, doc = sim_run(capsys, "set", "--ref", "INT-OUTER", "--restart")
    assert code == 0 and doc["running"] and doc["reference"]["name"] == "INT-OUTER"
    assert any("stopped the blade" in n for n in doc["notes"])
    code, doc = sim_run(capsys, "set", "--freq", "500", "--phase", "45")
    assert code == 0 and doc["running"] and doc["frequency"] == 500


def test_set_with_nothing_is_usage(capsys, sim):
    code, doc = sim_run(capsys, "set")
    assert code == cli.EXIT_USAGE and "at least one" in doc["error"]
    assert list(sim.lines) == []


# -- the blade setting ----------------------------------------------------------------------
def test_blade_show(capsys, sim):
    code, doc = sim_run(capsys, "blade")
    assert code == 0 and doc["blade"]["index"] == 6
    assert len(doc["blades"]) == 15 and doc["blades"][6]["model"] == "MC1F10HP"
    code, out, _ = run(capsys, "--com", "sim", "blade")
    assert out.startswith("blade setting 6 = MC1F10HP (precision)")


def test_blade_change_needs_yes_standby_and_a_real_blade(capsys, sim):
    code, doc = sim_run(capsys, "blade", "1")
    assert code == cli.EXIT_USAGE and "--yes" in doc["error"]
    assert list(sim.lines) == []
    code, doc = sim_run(capsys, "blade", "FOO", "--yes")
    assert code == cli.EXIT_FAIL and "not a blade" in doc["error"]
    code, doc = sim_run(capsys, "blade", "99", "--yes")
    assert code == cli.EXIT_FAIL and "0-14" in doc["error"]
    sim_run(capsys, "start")
    code, doc = sim_run(capsys, "blade", "1", "--yes")
    assert code == cli.EXIT_FAIL and "standby" in doc["error"]
    sim_run(capsys, "stop")
    code, doc = sim_run(capsys, "blade", "MC1F10", "--yes")
    assert code == 0 and doc["blade"]["model"] == "MC1F10"
    assert doc["reference"]["choices"] == ["INTERNAL", "EXTERNAL"]
    code, doc = sim_run(capsys, "blade", "6", "--yes")
    assert code == 0 and doc["blade"]["model"] == "MC1F10HP"


# -- discovery and the unavailable ----------------------------------------------------------
def test_discover_opens_nothing(capsys, usb):
    usb.plug("COM9")
    code, doc = jrun(capsys, "discover")
    assert code == 0
    assert [d["port"] for d in doc["devices"]] == ["COM9", "sim"]
    assert doc["devices"][0]["description"] == "MC2000 Optical Chopper"
    assert doc["auto"] == "COM9" and doc["reason"] == ""
    code, out, _ = run(capsys, "discover")
    assert "COM9  MC2000 Optical Chopper  serial 1904305195-05  (VID 0403 PID 6001)" in out
    assert "--com auto uses COM9" in out
    assert usb.opened == []


@pytest.mark.parametrize("ports,reason", [
    ([], "no MC2000B found on USB"),
    (["COM9", "COM12"], "2 MC2000B choppers found (COM12, COM9)"),
])
def test_discover_says_why_auto_would_fail(capsys, usb, ports, reason):
    for port in ports:
        usb.plug(port)
    code, doc = jrun(capsys, "discover")
    assert code == 0 and doc["auto"] is None and reason in doc["reason"]
    assert usb.opened == []


def test_auto_with_one_chopper(capsys, usb):
    usb.plug("COM9")
    code, doc = jrun(capsys, "status")
    assert code == 0
    assert (doc["port"], doc["backend"], doc["simulated"]) == ("COM9", "fake", False)
    assert usb.opened == ["COM9"]


@pytest.mark.parametrize("argv,ports,message", [
    (["status"], [], "no MC2000B found on USB (is it plugged in and switched on?)"),
    (["status"], ["COM9", "COM12"], "2 MC2000B choppers found"),
    (["--com", "COM250", "status"], [], "COM250 does not exist"),
    (["--com", "com250", "start"], [], "COM250 does not exist"),
    (["--com", "COM250", "set", "--freq", "300"], [], "COM250 does not exist"),
    (["--com", "COM250", "blade"], [], "COM250 does not exist"),
    (["--com", "COM250", "wait-lock"], [], "COM250 does not exist"),
    (["--com", "COM250", "commands"], [], "COM250 does not exist"),
    (["--com", "COM250", "id"], [], "COM250 does not exist"),
])
def test_unavailable_is_exit_3_and_readable(capsys, usb, argv, ports, message):
    for port in ports:
        usb.plug(port)
    code, doc = jrun(capsys, *argv)
    assert code == cli.EXIT_UNAVAILABLE and doc["error_type"] == "unavailable"
    assert message in doc["error"] and doc["connected"] is False
    assert all(doc[k] is None for k in READINGS)
    code, out, err = run(capsys, *argv)
    assert code == cli.EXIT_UNAVAILABLE and err.startswith("error: ") and message in err
    assert out == ""


def test_port_in_use(capsys, usb):
    usb.plug("COM9")
    usb.failures["COM9"] = TransportError("COM9 is in use by another program (another DAQ "
                                          "panel, or Thorlabs' own software?)")
    code, doc = jrun(capsys, "--com", "COM9", "status")
    assert code == cli.EXIT_UNAVAILABLE and "in use by another program" in doc["error"]


def test_link_lost_mid_command(capsys, sim, monkeypatch):
    def unplugged(self, changes, *, restart=False):
        raise TransportError("the chopper stopped answering (unplugged?)")
    monkeypatch.setattr(Chopper, "apply", unplugged)
    code, doc = sim_run(capsys, "set", "--freq", "300")
    assert code == cli.EXIT_UNAVAILABLE and doc["error_type"] == "unavailable"
    assert "stopped answering" in doc["error"]


def test_a_bug_is_one_line(capsys, sim, monkeypatch):
    def broken(self):
        raise RuntimeError("boom")
    monkeypatch.setattr(Chopper, "stop", broken)
    code, doc = sim_run(capsys, "stop")
    assert code == cli.EXIT_FAIL and doc["error"] == "RuntimeError: boom"
    assert doc["error_type"] == "internal"
    code, out, err = run(capsys, "--com", "sim", "stop")
    assert err.strip() == "error: RuntimeError: boom"


def test_ctrl_c(capsys, sim, monkeypatch):
    def interrupted(self, timeout):
        raise KeyboardInterrupt
    monkeypatch.setattr(Chopper, "wait_locked", interrupted)
    sim_run(capsys, "start")
    code, doc = sim_run(capsys, "wait-lock")
    assert code == cli.EXIT_INTERRUPTED and doc["error_type"] == "interrupted"
    assert doc["running"] is True


# -- bad arguments --------------------------------------------------------------------------
USAGE = [
    [], ["bogus"], ["status", "--bogus"], ["set", "--freq"], ["set", "--freq", "abc"],
    ["set", "--freq", "258.5"], ["set", "--freq", "0"], ["set", "--freq", "-5"],
    ["set", "--freq", "nan"], ["set", "--freq", "1e400"], ["set", "--phase", "361"],
    ["set", "--phase", "-1"], ["set", "--phase", "10.5"], ["set", "--harmonic", "0"],
    ["set", "--divider", "16"], ["set", "--intensity", "11"], ["set", "--oncycle", "51"],
    ["set", "--oncycle", "0"], ["start", "--wait-lock", "-1"], ["start", "--wait-lock", "inf"],
    ["start", "--wait-lock", "x"], ["wait-lock", "--timeout", "x"],
    ["wait-lock", "--timeout", "-2"],
    ["--timeout", "0", "status"], ["--timeout", "abc", "status"], ["--timeout", "1e9", "id"],
    ["blade", "1"], ["blade", "MC1F10"], ["blade", "1", "2"], ["stop", "now"], ["set"],
]


@pytest.mark.parametrize("argv", USAGE, ids=lambda a: " ".join(a) or "(nothing)")
def test_bad_arguments_are_exit_2_and_send_nothing(capsys, sim, usb, argv):
    code, doc = sim_run(capsys, *argv)
    assert code == cli.EXIT_USAGE and doc["error_type"] == "usage"
    assert list(sim.lines) == [] and usb.opened == []
    code, out, err = run(capsys, "--com", "sim", *argv)
    assert code == cli.EXIT_USAGE and err.startswith("error: ") and out == ""


GARBAGE = [
    ["--com"], ["--com", ""], ["--com", "COMé", "status"], ["--com", "sim", "--json"],
    ["set", "--ref", ""], ["set", "--output", "µ"], ["set", "--ref", "999"],
    ["set", "--output", "-1"], ["blade", "", "--yes"], ["blade", "-3", "--yes"],
    ["blade", "6.5", "--yes"], ["\x00"], ["--json", "--json", "status"], ["-h", "bogus"],
]


@pytest.mark.parametrize("argv", GARBAGE, ids=repr)
@pytest.mark.parametrize("json_mode", [True, False])
def test_garbage_never_tracebacks(capsys, sim, argv, json_mode):
    argv = (["--json"] if json_mode else []) + ["--com", "sim"] + argv
    code, out, err = run(capsys, *argv)
    assert isinstance(code, int)
    if json_mode and "-h" not in argv:
        doc = json.loads(out)
        assert doc["ok"] is (code == 0)
    assert sim.input_faults == [] and not sim.forbidden


# -- logging and JSON hygiene -----------------------------------------------------------------
def test_driver_warnings_go_to_log_without_tracebacks(capsys, sim, monkeypatch):
    def noisy(ctx):
        log = logging.getLogger("mc2000b.driver")
        log.warning("sent 'freq?', the chopper received 'fr': sending again")
        try:
            raise ValueError("inside")
        except ValueError:
            log.exception("state failed")
        return cli.Result({"x": 1}, ["fine"])
    monkeypatch.setattr(cli, "cmd_status", noisy)
    code, doc = sim_run(capsys, "status")
    assert code == 0 and doc["x"] == 1
    assert doc["log"] == ["warning: sent 'freq?', the chopper received 'fr': sending again",
                          "error: state failed"]
    code, out, err = run(capsys, "--com", "sim", "status")
    assert out == "fine\n" and "warning: sent 'freq?'" in err


def test_logging_is_left_as_found(capsys, sim):
    logger = logging.getLogger("mc2000b")
    handlers, propagate = list(logger.handlers), logger.propagate
    sim_run(capsys, "status")
    run(capsys, "bogus")
    assert logger.handlers == handlers and logger.propagate == propagate


def test_json_never_carries_nan():
    doc = cli._jsonable({"a": float("nan"), "b": [float("inf"), 1.5], "c": (1, "x", None)})
    assert json.dumps(doc, allow_nan=False) == '{"a": null, "b": [null, 1.5], "c": [1, "x", null]}'


# -- safety -----------------------------------------------------------------------------------
def test_only_safe_lines_ever_reach_the_chopper(capsys, sim, source):
    source.frequency = 300.0
    for argv in (["start", "--wait-lock", "10"], ["set", "--freq", "400", "--phase", "30"],
                 ["set", "--ref", "EXT-INNER", "--restart"], ["wait-lock"], ["stop"],
                 ["set", "--harmonic", "2", "--divider", "3", "--output", "TARGET"],
                 ["start"], ["stop"], ["blade", "6", "--yes"], ["commands"], ["id"]):
        code, doc = sim_run(capsys, *argv)
        assert code == 0, (argv, doc.get("error"))
    enables = {line for line in sim.lines if line.startswith("enable=")}
    assert enables == {"enable=0", "enable=1"}
    assert not [line for line in sim.lines if line.startswith(("restore", "text", "verbose"))
                and line != "verbose?"]
    assert not sim.forbidden and not sim.truncated and sim.input_faults == []


# -- selftest ---------------------------------------------------------------------------------
def test_selftest_passes_on_the_simulator_whatever_the_port(capsys, sim, usb):
    code, doc = jrun(capsys, "--com", "COM250", "selftest")
    assert code == 0, [s for s in doc["steps"] if not s["ok"]]
    assert doc["failed"] == 0 and doc["passed"] == len(doc["steps"]) >= 15
    assert doc["simulated"] is True and doc["sim_assumptions"]
    assert usb.opened == [] and usb.searches == 0 and list(sim.lines) == []
    code, out, _ = run(capsys, "selftest")
    assert code == 0 and "[FAIL]" not in out and "failed    0" in out


def test_selftest_reports_a_failing_step(capsys, monkeypatch):
    monkeypatch.setattr(cli, "RIG_SETTINGS", dict(RIG_SETTINGS, freq=259))
    code, doc = jrun(capsys, "selftest")
    assert code == cli.EXIT_FAIL and doc["failed"] == 1
    assert "restore the rig's settings" in doc["error"]


# -- the real entry point, simulator only -------------------------------------------------------
def _module(*argv):
    return subprocess.run([sys.executable, "-m", "mc2000b.cli", *argv], cwd=ROOT,
                          capture_output=True, text=True, timeout=120)


def test_module_sim_json_status():
    proc = _module("--com", "sim", "--json", "status")
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert len(lines) == 1
    doc = json.loads(lines[0])
    assert doc["ok"] and doc["simulated"] and doc["idn"].endswith("SIMULATED")
    assert proc.stderr == ""


def test_module_help_and_usage():
    proc = _module("--help")
    assert proc.returncode == 0 and "wait-lock" in proc.stdout
    proc = _module("--json", "set", "--freq", "258.5")
    assert proc.returncode == cli.EXIT_USAGE and "Traceback" not in proc.stderr
    assert json.loads(proc.stdout)["error_type"] == "usage"


# -- review fixes, 2026-11-02 ------------------------------------------------------
def test_the_same_condition_has_the_same_error_type_from_every_command(capsys, sim):
    sim_run(capsys, "start")
    code, by_blade = sim_run(capsys, "blade", "1", "--yes")
    code2, by_set = sim_run(capsys, "set", "--ref", "INT-OUTER")
    assert by_blade["error_type"] == by_set["error_type"] == "not_in_standby"
    assert "add --restart" in by_set["error"]
    sim_run(capsys, "stop")


def test_every_error_type_is_documented(capsys):
    from mc2000b.errors import (ChopperError, ChopperTimeout, CommandError, NotAllowed,
                                NotInStandby, ProtocolError, TransportError)
    for exc in (ChopperError("x"), ChopperTimeout("x"), TransportError("x"), NotAllowed("x"),
                NotInStandby("x"), ProtocolError("x"), CommandError("x", code="C", command="c")):
        assert cli.error_type(exc) in cli.ERROR_TYPES
    code, out, _ = run(capsys, "--help")
    for word in cli.ERROR_TYPES:
        assert word in out
    assert max(len(line) for line in out.splitlines()) <= 80


def test_a_reply_timeout_under_the_floor_is_a_usage_error(capsys, sim):
    code, doc = sim_run(capsys, "--timeout", "0.1", "status")
    assert code == cli.EXIT_USAGE and doc["error_type"] == "usage"
    assert sim.lines == type(sim.lines)()


def test_set_with_outer_ring_says_what_the_beam_gets(capsys, sim):
    code, doc = sim_run(capsys, "set", "--ref", "INT-OUTER", "--freq", "300")
    assert code == 0 and doc["chop_hz"]["inner"] == 30.0
    assert doc["summary"].startswith("MC1F10HP standby, set to chop at 30 Hz on the inner ring "
                                     "(INT-OUTER: 300 Hz on the outer ring)")
    assert any("the beam (inner ring) is chopped at 30 Hz" in n for n in doc["notes"])
