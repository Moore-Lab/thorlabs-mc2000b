"""protocol.py: framing that cannot emit a dangerous line, parsing that trusts nothing."""

import random
import re

import pytest

from mc2000b import protocol
from mc2000b.errors import CommandError, NotAllowed, ProtocolError
from mc2000b.protocol import PROMPT, frame, parse, unpack


@pytest.mark.parametrize("command, wire", [
    ("freq?", b"freq?\r"), ("freq=258", b"freq=258\r"), ("?", b"?\r"), ("#", b"#\r"),
    ("enable=0", b"enable=0\r"), ("enable=1", b"enable=1\r"), ("enable?", b"enable?\r"),
    ("verbose=0", b"verbose=0\r"), ("verbose?", b"verbose?\r"), ("id?", b"id?\r"),
])
def test_frame(command, wire):
    assert frame(command) == wire


@pytest.mark.parametrize("command", [
    "restore", "restore?", "restore=1", "restorex", "text", "text=1", "text?",
    "verbose=1", "verbose=2", "verbose=01", "verbose=", "verbose=-1",
    "enable=2", "enable=-1", "enable=01", "enable=00", "enable=", "enable=1.0", "enable=True",
    "enable=1?", "Freq?", "FREQ=258", " freq?", "freq? ", "freq?\r", "freq?\n", "freq\t?",
    "freq=258\renable=2", "freq=258\nenable=2", "freq=258.5", "freq=-5", "freq=+5",
    "freq=abc", "freq=", "fréq?", "freq==1", "=5", "??", "freq?x", "", "##", "freq=1#",
])
def test_frame_refuses(command):
    with pytest.raises(NotAllowed):
        frame(command)


def test_frame_refuses_non_text():
    for value in (None, b"freq?", 5):
        with pytest.raises(NotAllowed):
            frame(value)


def test_refusals_name_the_danger():
    with pytest.raises(NotAllowed, match="factory reset"):
        frame("restore")
    with pytest.raises(NotAllowed, match="starts its motor"):
        frame("enable=2")
    with pytest.raises(NotAllowed, match="unsolicited"):
        frame("verbose=1")
    with pytest.raises(NotAllowed, match="language"):
        frame("text=1")
    with pytest.raises(NotAllowed, match="case-sensitive"):
        frame("Freq?")


def test_frame_never_emits_a_forbidden_line():
    # Whatever string reaches frame(), what comes out is one line, and never a
    # restore, a text, a verbose other than 0 or an enable other than 0 and 1.
    rng = random.Random(4160)
    pieces = ["enable", "verbose", "restore", "text", "freq", "ref", "=", "?", "0", "1", "2",
              "-", "01", " ", "\r", "\n", "E", ".", "9", "#"]
    emitted = 0
    for _ in range(60000):
        command = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 5)))
        try:
            wire = frame(command)
        except NotAllowed:
            continue
        emitted += 1
        assert wire.endswith(b"\r") and wire.count(b"\r") == 1 and b"\n" not in wire
        assert b"restore" not in wire and b"text" not in wire
        if wire.startswith(b"enable="):
            assert wire in (b"enable=0\r", b"enable=1\r")
        if wire.startswith(b"verbose="):
            assert wire == b"verbose=0\r"
        # Never an empty line: a bare CR would run a partial line left in the
        # chopper's input.
        assert re.fullmatch(rb"(?:[a-z]+(?:\?|=[0-9]+)|\?|#)\r", wire)
    assert emitted > 1000


def test_parse_query_set_and_listing():
    assert parse("freq?", b"freq?\r258\r> ") == "258"
    assert parse("freq=258", b"freq=258\r> ") is None
    assert parse("id?", b"id?\rTHORLABS MC2000B Optical Chopper vers 4.16\r> ") == \
        "THORLABS MC2000B Optical Chopper vers 4.16"
    listing = parse("?", b"?\rCommands:\r\r?\t- Get Commands Query\r> ")
    assert listing == "Commands:\r\r?\t- Get Commands Query"


@pytest.mark.parametrize("raw, code", [
    (b"freq=5\rCommand error> CMD_ARG_RANGE_ERR\r> ", "CMD_ARG_RANGE_ERR"),
    (b"freq=258.5\rCommand error> CMD_ARG_INVALID\r> ", "CMD_ARG_INVALID"),
])
def test_parse_errors_become_command_errors(raw, code):
    sent = raw.split(b"\r")[0].decode()
    with pytest.raises(CommandError) as err:
        parse(sent, raw)
    assert err.value.code == code and err.value.command == sent
    assert code in str(err.value) and sent in str(err.value)


def test_the_error_replys_own_prompt_does_not_end_it():
    # "Command error> CODE" carries a ">" of its own; only "\r> " ends a reply.
    raw = b"bogus?\rCommand error> CMD_NOT_DEFINED\r> "
    assert raw.find(PROMPT) == len(raw) - len(PROMPT)
    assert unpack(raw) == protocol.Reply("bogus?", "Command error> CMD_NOT_DEFINED",
                                         "CMD_NOT_DEFINED")


def test_parse_checks_the_echo():
    # The deaf window: "freq?" arrives as "fr".
    with pytest.raises(ProtocolError) as err:
        parse("freq?", b"fr\rCommand error> CMD_NOT_DEFINED\r> ")
    assert (err.value.sent, err.value.echo) == ("freq?", "fr")
    with pytest.raises(ProtocolError):
        parse("phase?", b"freq?\r258\r> ")


def test_parse_refuses_malformed_replies():
    for sent, raw in [
        ("freq?", b"freq?\r258\r"),                    # no prompt
        ("freq?", b"freq?\r> "),                       # a query with no value
        ("freq=258", b"freq=258\r258\r> "),            # a set with a value
        ("freq?", b"freq?\r258\r> freq?\r258\r> "),    # two replies
        ("freq?", b"freq?\rCommand error> \r> "),      # an error with no code
    ]:
        with pytest.raises(ProtocolError):
            parse(sent, raw)


def test_the_probe():
    assert frame(protocol.PROBE) == b"#\r"
    reply = unpack(protocol.PROBE_REPLY)
    assert (reply.echo, reply.error) == ("#", "CMD_NOT_DEFINED")
    with pytest.raises(CommandError):
        parse(protocol.PROBE, protocol.PROBE_REPLY)


@pytest.mark.parametrize("raw, found", [
    (protocol.PROBE_REPLY, ("", "CMD_NOT_DEFINED")),
    (b"STATUS RUN\r" + protocol.PROBE_REPLY, ("", "CMD_NOT_DEFINED")),
    # A partial line the probe ended: refused, so it did not run.
    (b"enable=1#\rCommand error> CMD_ARG_INVALID\r> ", ("enable=1", "CMD_ARG_INVALID")),
    (b"res#\rCommand error> CMD_NOT_DEFINED\r> ", ("res", "CMD_NOT_DEFINED")),
    # Accepted: the driver has to say so loudly.
    (b"enable=1#\r> ", ("enable=1", "")),
    # Not the probe's reply.
    (b"\rCommand error> CMD_NOT_DEFINED\r> ", None),
    (b"freq?\r258\r> ", None),
    (b"fr\rCommand error> CMD_NOT_DEFINED\r> ", None),
    (b"#\rCommand error> CMD_NOT_DEFINED\r> " + protocol.PROBE_REPLY, None),
    (b"#\rCommand error> CMD_NOT_DEFINED\r", None),
])
def test_probe_reply(raw, found):
    assert protocol.probe_reply(raw) == found


def test_keyword_and_is_query():
    assert protocol.keyword("freq=258") == "freq" and protocol.keyword("id?") == "id"
    assert protocol.keyword("?") == "" and protocol.keyword("") == ""
    assert protocol.is_query("?") and protocol.is_query("freq?")
    assert not protocol.is_query("freq=1") and not protocol.is_query("")
