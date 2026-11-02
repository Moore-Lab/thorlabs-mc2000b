"""The MC2000B's blades: what each one chops at, and what its codes mean.

The firmware names blades, reference modes and REF OUT modes by small integers
whose meaning depends on the blade (``ref=1`` is EXTERNAL on a single-frequency
blade but INT-INNER on the MC1F10HP the rig uses). Everything here is
transcribed from the Thorlabs MC2000B user guide (TTN102010-D02 Rev B,
2023-03-20): blade indices §8.2, reference codes §8.3, REF OUT codes §8.4,
chopping ranges §12.1.

Every range in that table is the track's slot count times 2-100 revolutions
per second (MC1F10: 10 x [2, 100] = 20-1000 Hz), so the motor, not the blade,
sets the limits. tests/test_blades.py holds the transcription to that rule.

Three kinds of blade:

``single``
    One ring of slots. ``freq`` is its chopping frequency.
``precision`` (MC1F2, MC1F2P10, MC1F10HP)
    A coarse inner ring that does the chopping and a fine outer ring (100
    slots) that the PLL can lock to for less jitter (user guide §6.5). The
    reference mode picks the ring that ``freq`` is the frequency of: measured
    on firmware 4.16 with the MC1F10HP in INT-INNER, ``freq`` accepts the inner
    ring's 20-1000 Hz and refuses 5 and 1001.
``dual`` (MC2F...)
    Two rings for two beams. The PLL locks the OUTER ring to the reference; the
    inner chops at reference x inner/outer (user guide §6.4, eq. 2).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from .errors import NotAllowed

# The motor's speed range, in revolutions per second. Every chopping range in
# the user guide is slots x this.
REV_MIN = 2.0
REV_MAX = 100.0

# Reference-in and REF OUT names, by blade kind, in firmware code order.
_REFS_PLAIN = ("INTERNAL", "EXTERNAL")
_REFS_PRECISION = ("INT-OUTER", "INT-INNER", "EXT-OUTER", "EXT-INNER")
_OUTS_SINGLE = ("TARGET", "ACTUAL")
_OUTS_PRECISION = ("TARGET", "OUTER", "INNER")
_OUTS_DUAL = ("TARGET", "OUTER", "INNER", "SUM", "DIFF")


@dataclass(frozen=True)
class Track:
    """One ring of slots."""
    name: str                 # "single", "inner" or "outer"
    slots: int
    f_min: float              # chopping frequency range, Hz (user guide §12.1)
    f_max: float


@dataclass(frozen=True)
class Blade:
    index: int                # the firmware's blade=N code
    model: str                # Thorlabs part number
    kind: str                 # "single" | "precision" | "dual"
    tracks: Tuple[Track, ...] # single: (single,); precision and dual: (inner, outer)
    refs: Tuple[str, ...]     # ref=N names, in code order
    outputs: Tuple[str, ...]  # output=N names, in code order
    duty: str = ""            # "10%" for the P10 blades, "adjustable" for MC1F10A
    note: str = ""

    # -- tracks -------------------------------------------------------------
    def track(self, name: str) -> Track:
        for t in self.tracks:
            if t.name == name:
                return t
        raise NotAllowed(f"{self.model} has no {name} ring")

    @property
    def two_rings(self) -> bool:
        return self.kind in ("precision", "dual")

    @property
    def beam_ring(self) -> Optional[str]:
        """The ring that chops the beam: "single", "inner" on a precision blade
        (its outer ring is there for the PLL, §6.5), or None on a dual blade,
        where each ring chops a beam of its own.

        In INT-OUTER the frequency is the OUTER ring's, so the beam is chopped at
        a tenth of it on the MC1F10HP: what an operator reads as "the chopping
        frequency" has to come from here, not from the reference ring.
        """
        if self.kind == "dual":
            return None
        return "inner" if self.kind == "precision" else "single"

    @property
    def adjustable_duty(self) -> bool:
        """Only this blade uses ``oncycle`` (user guide §5.5)."""
        return self.duty == "adjustable"

    # -- reference codes ----------------------------------------------------
    def ref_name(self, code: int) -> str:
        try:
            # A negative code would index the names from the end and pass.
            return self.refs[_code(code)]
        except (IndexError, ValueError, TypeError):
            raise NotAllowed(f"reference code {code!r} does not exist for the {self.model} "
                             f"(it has {', '.join(f'{i}={n}' for i, n in enumerate(self.refs))})")

    def ref_code(self, name: str) -> int:
        key = str(name).strip().upper()
        if key in self.refs:
            return self.refs.index(key)
        raise NotAllowed(f"the {self.model} has no {name!r} reference "
                         f"(choose from {', '.join(self.refs)})")

    def is_external(self, ref_code: int) -> bool:
        return self.ref_name(ref_code).startswith("EXT")

    def ref_track(self, ref_code: int) -> Track:
        """The ring whose frequency ``freq`` (or f_ext x N/D) sets."""
        name = self.ref_name(ref_code)
        if self.kind == "single":
            return self.tracks[0]
        if self.kind == "dual":
            return self.track("outer")            # §6.4: the outer ring is locked
        return self.track("inner" if name.endswith("INNER") else "outer")

    # -- REF OUT codes ------------------------------------------------------
    def output_name(self, code: int) -> str:
        try:
            return self.outputs[_code(code)]
        except (IndexError, ValueError, TypeError):
            raise NotAllowed(f"REF OUT code {code!r} does not exist for the {self.model} "
                             f"(it has {', '.join(f'{i}={n}' for i, n in enumerate(self.outputs))})")

    def output_code(self, name: str) -> int:
        key = str(name).strip().upper()
        if key in self.outputs:
            return self.outputs.index(key)
        raise NotAllowed(f"the {self.model} has no {name!r} REF OUT "
                         f"(choose from {', '.join(self.outputs)})")

    # -- frequencies --------------------------------------------------------
    def freq_range(self, ref_code: int) -> Tuple[float, float]:
        """Allowed range of the reference ring's frequency in this mode, Hz."""
        t = self.ref_track(ref_code)
        return (t.f_min, t.f_max)

    def chop_frequencies(self, ref_code: int, f_ref: float) -> Dict[str, float]:
        """What each ring chops at when the reference ring runs at ``f_ref``.

        ``{"single": f}`` or ``{"inner": f_i, "outer": f_o}``. The rings turn
        together, so their frequencies are in the ratio of their slot counts.
        """
        ref = self.ref_track(ref_code)
        rev = float(f_ref) / ref.slots            # revolutions per second
        return {t.name: rev * t.slots for t in self.tracks}

    def external_range(self, ref_code: int, nharmonic: int = 1,
                       dharmonic: int = 1) -> Tuple[float, float]:
        """EXT REF IN frequencies that keep the blade in range, Hz.

        The chopper locks the reference ring to f_ext x N / D (user guide §6.3,
        eq. 1), so f_ext must lie in the ring's range scaled by D / N.
        """
        lo, hi = self.freq_range(ref_code)
        scale = float(dharmonic) / float(nharmonic)
        return (lo * scale, hi * scale)


def _code(code) -> int:
    n = int(code)
    if n < 0:
        raise IndexError(n)
    return n


def _ring(name: str, slots: int, f_min: float, f_max: float) -> Track:
    return Track(name, slots, float(f_min), float(f_max))


def _single(index: int, model: str, slots: int, f_min: float, f_max: float,
            duty: str = "", note: str = "") -> Blade:
    return Blade(index, model, "single", (_ring("single", slots, f_min, f_max),),
                 _REFS_PLAIN, _OUTS_SINGLE, duty, note)


def _precision(index: int, model: str, inner: int, f_min: float, f_max: float,
               duty: str = "", note: str = "") -> Blade:
    # The outer ring is always 100 slots (user guide §6.5 and §12.1).
    return Blade(index, model, "precision",
                 (_ring("inner", inner, f_min, f_max), _ring("outer", 100, 200, 10000)),
                 _REFS_PRECISION, _OUTS_PRECISION, duty, note)


def _dual(index: int, model: str, inner: int, inner_range, outer: int, outer_range) -> Blade:
    return Blade(index, model, "dual",
                 (_ring("inner", inner, *inner_range), _ring("outer", outer, *outer_range)),
                 _REFS_PLAIN, _OUTS_DUAL)


BLADES: Dict[int, Blade] = {b.index: b for b in (
    _precision(0, "MC1F2", 2, 4, 200),
    _single(1, "MC1F10", 10, 20, 1000),
    _single(2, "MC1F15", 15, 30, 1500),
    _single(3, "MC1F30", 30, 60, 3000),
    _single(4, "MC1F60", 60, 120, 6000),
    _single(5, "MC1F100", 100, 200, 10000),
    _precision(6, "MC1F10HP", 10, 20, 1000,
               note="the blade supplied with the MC2000B, and the one on this rig"),
    _precision(7, "MC1F2P10", 2, 4, 200, duty="10%"),
    _single(8, "MC1F6P10", 6, 12, 600, duty="10%"),
    _single(9, "MC1F10A", 10, 20, 1000, duty="adjustable",
            note="partnered with an MC1F10; set oncycle to the physical setting"),
    _dual(10, "MC2F330", 3, (6, 300), 30, (60, 3000)),
    _dual(11, "MC2F47", 4, (8, 400), 7, (14, 700)),
    _dual(12, "MC2F57B", 5, (10, 500), 7, (14, 700)),
    _dual(13, "MC2F860", 8, (16, 800), 60, (120, 6000)),
    _dual(14, "MC2F5360", 53, (106, 5300), 60, (120, 6000)),
)}


def blade(index) -> Blade:
    """The blade for a firmware index, or NotAllowed naming the valid ones."""
    try:
        return BLADES[int(index)]
    except (KeyError, ValueError, TypeError):
        raise NotAllowed(f"blade index {index!r} is not one the MC2000B knows (0-14)")


def by_model(model: str) -> Optional[Blade]:
    key = str(model).strip().upper()
    for b in BLADES.values():
        if b.model == key:
            return b
    return None
