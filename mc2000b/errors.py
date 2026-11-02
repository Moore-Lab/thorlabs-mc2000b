"""Exceptions shared by every layer of the MC2000B driver.

Every message is written for the operator, not for a stack trace: the panel and
the CLI show ``str(exc)`` as it is, so it must say what went wrong and, where
there is one, what to do about it.
"""

from __future__ import annotations


class ChopperError(Exception):
    """Base class. Catch this to catch everything the driver raises on purpose."""


class TransportError(ChopperError):
    """The serial link itself failed: no such port, port in use, unplugged."""


class ChopperTimeout(TransportError):
    """No complete reply in time. ``partial`` holds whatever did arrive."""

    def __init__(self, message: str, partial: bytes = b"") -> None:
        super().__init__(message)
        self.partial = partial


class ProtocolError(ChopperError):
    """A reply that does not fit the protocol.

    The usual cause is the firmware's deaf window (docs/DESIGN.md): a command
    sent too soon after a stored setting arrives truncated, and the echo shows
    what the chopper actually received instead of what was sent.
    """

    def __init__(self, message: str, *, sent: str = "", echo: str = "") -> None:
        super().__init__(message)
        self.sent = sent
        self.echo = echo


class CommandError(ChopperError):
    """The chopper rejected a command with one of its error codes.

    Codes seen on firmware 4.16: CMD_NOT_DEFINED, CMD_ARG_INVALID,
    CMD_ARG_RANGE_ERR.
    """

    def __init__(self, message: str, *, code: str, command: str) -> None:
        super().__init__(message)
        self.code = code
        self.command = command


class NotAllowed(ChopperError):
    """Refused by the driver before anything was sent.

    For example, changing the reference while the blade spins (the MC2000B
    accepts only frequency and phase in run mode), or a value outside what the
    installed blade can do.
    """


class NotInStandby(NotAllowed):
    """Refused because the blade is running: the setting changes only in standby.

    A conflict with the chopper's state, not a bad value: stopping the blade (or
    asking for a restart around the change) makes the same request acceptable.
    The web API answers it with 409 and every other NotAllowed with 422.
    """
