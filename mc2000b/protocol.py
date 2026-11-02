"""The MC2000B wire protocol (firmware 4.16): framing and parsing, no I/O.

Measured on the rig, byte for byte (docs/transcripts/fw-4.16.md). A command is
a lower-case keyword, then ``?`` (a query) or ``=N`` (a set), then CR. The
chopper echoes the line it received and a CR; a query then gets its value and a
CR; every reply ends with the prompt ``"> "``::

    freq?<CR>258<CR>>                                   query
    freq=258<CR>>                                       set
    freq=5<CR>Command error> CMD_ARG_RANGE_ERR<CR>>     refused

So ``b"\\r> "`` ends every reply, and it is the only terminator that can be
trusted: an error reply carries a ``>`` of its own, and a reader that stops at
the first ``"> "`` stops inside it and reads the rest as the next reply.

The echo is what makes the link checkable. It is what the chopper RECEIVED, not
what was sent, so a command that arrived damaged (the deaf window, driver.py)
shows up as an echo that differs from it.

frame() is also the last guard on what can reach the wire. Whatever the layers
above get wrong, it never lets through ``restore`` (a factory reset), ``text``
(the menu language), ``verbose=1`` (unsolicited messages that would corrupt the
reply stream) or any ``enable=`` but 0 and 1 (the firmware starts the motor on
ANY nonzero value: ``enable=2`` spins the blade).

    >>> frame("freq=258")
    b'freq=258\\r'
    >>> parse("freq?", b"freq?\\r258\\r> ")
    '258'
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .errors import CommandError, NotAllowed, ProtocolError

PROMPT = b"\r> "

# What the driver sends to learn when the chopper is reading again: "#" and CR.
# Two bytes, so it survives the deaf window whole (the window keeps a line's
# first two). Not a bare CR, because a CR also COMPLETES whatever partial line
# sits in the chopper's input: a write cut short, or a line typed in a terminal
# and never sent with Enter. A leftover "enable=1" would then run and start the
# motor. No command holds a "#", so the line the probe ends can never be one:
# "enable=1#" is refused the way "freq=258.5" is (CMD_ARG_INVALID).
PROBE = "#"
PROBE_REPLY = b"#\rCommand error> CMD_NOT_DEFINED\r> "

ERROR_PREFIX = "Command error> "

# The codes firmware 4.16 was seen to send, and what each one means for the
# operator reading the message.
ERRORS = {
    "CMD_NOT_DEFINED": "the chopper has no such command (it is case-sensitive and "
                       "allows no whitespace)",
    "CMD_ARG_INVALID": "the value is not a whole number (firmware 4.16 takes integers only)",
    "CMD_ARG_RANGE_ERR": "the value is out of range",
}

# Keyword, then "?" or "=" and digits; or "?" alone (the command list); or the
# probe. No sign: every MC2000B value is a non-negative integer, so a "-" can
# only come from a bug upstream. No empty line: a bare CR would run a partial
# line left in the chopper's input (see PROBE).
_GRAMMAR = re.compile(r"[a-z]+(?:\?|=[0-9]+)|\?|#")
_ERROR = re.compile(r"Command error> ([A-Z0-9_]+)")


@dataclass(frozen=True)
class Reply:
    """One reply, split but not judged: see parse() for the judging."""
    echo: str       # the line the chopper says it received
    body: str       # between the echo and the prompt: a value, an error line, or ""
    error: str      # the error code, or "" when the reply is not an error


def keyword(command: str) -> str:
    """``"freq=258"`` -> ``"freq"``; ``"?"`` -> ``""``."""
    return re.split(r"[=?]", command, maxsplit=1)[0]


def is_query(command: str) -> bool:
    return command.endswith("?")


def frame(command: str) -> bytes:
    """The bytes for one command line, or NotAllowed saying why it must not be sent.

    ``frame(PROBE)`` is the probe, ``b"#\\r"``.
    """
    if not isinstance(command, str):
        raise NotAllowed(f"a command is text, not {type(command).__name__}")
    word = keyword(command)
    # Checked before the grammar so the refusal names the real danger, and by
    # substring: no command the driver needs contains either word.
    if "restore" in command:
        raise NotAllowed("'restore' is the MC2000B's factory reset: nothing here ever sends it")
    if "text" in command:
        raise NotAllowed("'text' changes the MC2000B's menu language: nothing here ever sends it")
    if word == "enable" and "=" in command and command not in ("enable=0", "enable=1"):
        raise NotAllowed(f"{command!r} refused: the MC2000B starts its motor on ANY nonzero "
                         f"enable value, so only enable=0 and enable=1 are ever sent")
    if word == "verbose" and "=" in command and command != "verbose=0":
        raise NotAllowed(f"{command!r} refused: in verbose mode the chopper sends unsolicited "
                         f"status messages that would corrupt every reply, so only verbose=0 "
                         f"is ever sent")
    if not command.isascii():
        raise NotAllowed(f"{command!r} is not plain ASCII")
    if any(ch.isspace() for ch in command):
        # A CR or LF inside would also smuggle a second command onto the line.
        raise NotAllowed(f"{command!r} contains whitespace or a line end: the MC2000B "
                         f"rejects any whitespace")
    if command != command.lower():
        raise NotAllowed(f"{command!r} is not lower case: the MC2000B is case-sensitive "
                         f"('Freq?' is CMD_NOT_DEFINED)")
    if not _GRAMMAR.fullmatch(command):
        raise NotAllowed(f"{command!r} is not an MC2000B command: a lower-case keyword, then "
                         f"'?' or '=' and a whole number (firmware 4.16 refuses 258.5)")
    return command.encode("ascii") + b"\r"


def unpack(raw: bytes) -> Reply:
    """Split one prompt-terminated reply into echo, body and error code."""
    if not raw.endswith(PROMPT):
        raise ProtocolError(f"incomplete reply {raw!r}: it does not end with the chopper's "
                            f"prompt")
    text = raw[:-len(PROMPT)].decode("latin-1")
    echo, _, body = text.partition("\r")
    match = _ERROR.fullmatch(body)
    return Reply(echo, body, match.group(1) if match else "")


def own_reply(sent: str, raw: bytes) -> Tuple[bytes, bytes]:
    """``(unsolicited, reply)``: lines in front of the reply to ``sent``, split off.

    Verbose mode sends status lines of its own, with no prompt, and they land in
    front of whatever reply comes next. Only the reply to ``sent`` holds ``sent``
    as a whole line (no value or listing line equals a command), so lines before
    that one are not part of it. When ``sent`` is not there, nothing is split.
    """
    want = sent.encode("latin-1")
    lines = raw.split(b"\r")
    if want:
        for i in range(1, len(lines) - 1):
            if lines[i] == want:
                head = b"\r".join(lines[:i]) + b"\r"
                return head, raw[len(head):]
    return b"", raw


def probe_reply(raw: bytes) -> Optional[Tuple[str, str]]:
    """``(fragment, code)`` when ``raw`` is the reply to the probe, else None.

    ``fragment`` is what stood in front of the probe's "#" on its line: "" when
    the chopper's input was empty, otherwise a partial line the probe ended.
    ``code`` is the error code that line got, "" if the chopper accepted it.
    Lines in front of the reply (verbose mode's own) are passed over.
    """
    if not raw.endswith(PROMPT) or PROMPT in raw[:-len(PROMPT)]:
        return None
    lines = raw[:-len(PROMPT)].decode("latin-1").split("\r")
    # Only the probe's echo ends in "#": no other line the driver sends holds
    # one, and no value or listing line does.
    if len(lines) >= 2:
        match = _ERROR.fullmatch(lines[-1])
        if match and lines[-2].endswith(PROBE):
            return lines[-2][:-len(PROBE)], match.group(1)
    if lines[-1].endswith(PROBE):
        return lines[-1][:-len(PROBE)], ""
    return None


def rejection(command: str, code: str) -> str:
    """The operator's message for an error reply to ``command``."""
    meaning = ERRORS.get(code, "an error code this driver does not know")
    return f"the chopper rejected {command!r}: {code} ({meaning})"


def parse(sent: str, raw: bytes) -> Optional[str]:
    """The value of a query, None for a set; raises on anything else.

    ProtocolError when the reply is not the reply to ``sent`` (another echo, more
    than one reply, a set that answered with a value); CommandError when the
    chopper refused ``sent``.
    """
    reply = unpack(raw)
    if PROMPT in raw[:-len(PROMPT)]:
        raise ProtocolError(f"more than one reply in {raw!r}", sent=sent, echo=reply.echo)
    if reply.echo != sent:
        raise ProtocolError(f"sent {sent!r} but the chopper echoed {reply.echo!r}: it "
                            f"received something else", sent=sent, echo=reply.echo)
    if reply.error:
        raise CommandError(rejection(sent, reply.error), code=reply.error, command=sent)
    if reply.body.startswith(ERROR_PREFIX.rstrip()):
        raise ProtocolError(f"malformed error reply to {sent!r}: {reply.body!r}",
                            sent=sent, echo=reply.echo)
    if is_query(sent):
        if b"\r" not in raw[:-len(PROMPT)]:
            raise ProtocolError(f"the chopper answered {sent!r} with no value", sent=sent,
                                echo=reply.echo)
        return reply.body
    if reply.body:
        raise ProtocolError(f"{sent!r} is a set, but the chopper answered {reply.body!r}",
                            sent=sent, echo=reply.echo)
    return None
