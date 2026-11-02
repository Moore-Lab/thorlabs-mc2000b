"""mc2000b: driver, command line and web page for the Thorlabs MC2000B optical chopper.

Written against firmware 4.16 as measured on the xsphere rig (COM9, blade
MC1F10HP); docs/transcripts/fw-4.16.md is the ground truth. Three ways in.

From Python::

    from mc2000b import Chopper

    chopper = Chopper("auto")             # "auto", "sim" or "COM9"; opens nothing yet
    chopper.connect()                     # False, with chopper.error saying why
    chopper.apply({"frequency": 300})
    chopper.start(wait_lock=10)
    print(chopper.describe())             # MC1F10HP running, chopping at 300 Hz ...
    chopper.close()

    from mc2000b import MC2000B           # the driver underneath, one exchange at a time
    with MC2000B.open("sim") as c:
        c.settings()

From the command line::

    python -m mc2000b.cli discover
    python -m mc2000b.cli --com sim status
    python -m mc2000b.cli set --freq 300
    python -m mc2000b.cli start --wait-lock 10

From a browser::

    python -m mc2000b.webapp --com auto --port 8040
    # then open http://127.0.0.1:8040/

Nothing here needs pyserial (it is used when installed) and nothing touches a
port until asked: importing the package, or building a Chopper, opens nothing.
"""

from .blades import BLADES, Blade, blade, by_model
from .controller import Chopper
from .driver import MC2000B
from .errors import (ChopperError, ChopperTimeout, CommandError, NotAllowed, NotInStandby,
                     ProtocolError, TransportError)
from .sim import SIM_PORT

__all__ = [
    "Chopper", "MC2000B", "BLADES", "Blade", "blade", "by_model", "SIM_PORT", "find_choppers",
    "ChopperError", "TransportError", "ChopperTimeout", "ProtocolError", "CommandError",
    "NotAllowed", "NotInStandby",
]


def __getattr__(name: str):
    # find_choppers lives with the transport code, which must not load (it may
    # reach for SetupAPI or pyserial) until something actually looks for a chopper.
    if name == "find_choppers":
        from .ports import find_choppers
        return find_choppers
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
