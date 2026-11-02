"""blades.py against the user guide (TTN102010-D02 Rev B) and the rig's measurements.

The chopping ranges of §12.1 are all slots x 2-100 revolutions per second (the
motor sets the limits), so the table is checked against that rule rather than
transcribed twice. Codes are checked against §8.2-8.4.
"""

import pytest

from mc2000b.blades import BLADES, REV_MAX, REV_MIN, blade, by_model
from mc2000b.errors import NotAllowed

# §8.2: blade index -> model.
MANUAL_INDICES = {
    0: "MC1F2", 1: "MC1F10", 2: "MC1F15", 3: "MC1F30", 4: "MC1F60", 5: "MC1F100",
    6: "MC1F10HP", 7: "MC1F2P10", 8: "MC1F6P10", 9: "MC1F10A", 10: "MC2F330", 11: "MC2F47",
    12: "MC2F57B", 13: "MC2F860", 14: "MC2F5360",
}

# §12.1: slots per ring.
MANUAL_SLOTS = {
    "MC1F2": {"inner": 2, "outer": 100}, "MC1F10": {"single": 10}, "MC1F15": {"single": 15},
    "MC1F30": {"single": 30}, "MC1F60": {"single": 60}, "MC1F100": {"single": 100},
    "MC1F10HP": {"inner": 10, "outer": 100}, "MC1F2P10": {"inner": 2, "outer": 100},
    "MC1F6P10": {"single": 6}, "MC1F10A": {"single": 10},
    "MC2F330": {"inner": 3, "outer": 30}, "MC2F47": {"inner": 4, "outer": 7},
    "MC2F57B": {"inner": 5, "outer": 7}, "MC2F860": {"inner": 8, "outer": 60},
    "MC2F5360": {"inner": 53, "outer": 60},
}

PRECISION = {"MC1F2", "MC1F10HP", "MC1F2P10"}
DUAL = {"MC2F330", "MC2F47", "MC2F57B", "MC2F860", "MC2F5360"}


def test_indices_match_the_manual():
    assert {i: b.model for i, b in BLADES.items()} == MANUAL_INDICES
    assert all(b.index == i for i, b in BLADES.items())


@pytest.mark.parametrize("b", BLADES.values(), ids=lambda b: b.model)
def test_slots_and_kinds_match_the_manual(b):
    assert {t.name: t.slots for t in b.tracks} == MANUAL_SLOTS[b.model]
    expected = "precision" if b.model in PRECISION else "dual" if b.model in DUAL else "single"
    assert b.kind == expected
    assert b.two_rings == (expected != "single")


@pytest.mark.parametrize("b", BLADES.values(), ids=lambda b: b.model)
def test_every_range_is_slots_times_the_motor_range(b):
    for t in b.tracks:
        assert (t.f_min, t.f_max) == (t.slots * REV_MIN, t.slots * REV_MAX), (b.model, t.name)


@pytest.mark.parametrize("b", BLADES.values(), ids=lambda b: b.model)
def test_reference_and_output_codes_match_the_manual(b):
    # §8.3 and §8.4, in code order.
    if b.kind == "precision":
        assert b.refs == ("INT-OUTER", "INT-INNER", "EXT-OUTER", "EXT-INNER")
        assert b.outputs == ("TARGET", "OUTER", "INNER")
    else:
        assert b.refs == ("INTERNAL", "EXTERNAL")
        assert b.outputs == (("TARGET", "OUTER", "INNER", "SUM", "DIFF") if b.kind == "dual"
                             else ("TARGET", "ACTUAL"))


def test_the_rigs_blade_as_measured():
    # Measured on fw 4.16: blade? 6, ref? 1 = INT-INNER, output? 2 = INNER, and
    # freq refuses 5 and 1001 in INT-INNER.
    b = blade(6)
    assert b.model == "MC1F10HP"
    assert b.ref_name(1) == "INT-INNER" and b.output_name(2) == "INNER"
    assert b.freq_range(1) == (20.0, 1000.0)
    assert b.ref_track(1).name == "inner"
    assert b.ref_track(0).name == "outer" and b.freq_range(0) == (200.0, 10000.0)
    assert not b.is_external(1) and b.is_external(3)
    assert b.chop_frequencies(1, 258) == {"inner": 258.0, "outer": 2580.0}


def test_dual_blades_lock_the_outer_ring():
    # §6.4: a 5/7 blade with the outer ring at 70 Hz chops the inner at 50 Hz,
    # and at 100 Hz outer the inner is 71.43 Hz (eq. 2).
    b = by_model("MC2F57B")
    assert b.ref_track(0).name == "outer"
    assert b.chop_frequencies(0, 70) == pytest.approx({"inner": 50.0, "outer": 70.0})
    assert b.chop_frequencies(0, 100)["inner"] == pytest.approx(71.43, abs=0.01)


def test_external_range_scales_by_d_over_n():
    b = blade(6)
    assert b.external_range(3, 1, 1) == (20.0, 1000.0)
    assert b.external_range(3, 3, 2) == pytest.approx((20 * 2 / 3, 1000 * 2 / 3))
    assert b.external_range(3, 1, 15) == (300.0, 15000.0)


def test_only_the_mc1f10a_has_adjustable_duty():
    assert [b.model for b in BLADES.values() if b.adjustable_duty] == ["MC1F10A"]


def test_names_are_case_insensitive_and_bad_ones_are_refused():
    b = blade(6)
    assert b.ref_code("ext-inner") == 3 and b.output_code(" inner ") == 2
    assert by_model("mc1f10hp") is b and by_model("MC9X") is None
    for bad in (lambda: b.ref_code("EXTERNAL"), lambda: b.output_code("SUM"),
                lambda: b.ref_name(4), lambda: b.output_name(3), lambda: b.track("single"),
                lambda: blade(15), lambda: blade("six")):
        with pytest.raises(NotAllowed):
            bad()


@pytest.mark.parametrize("code", [-1, -2, 99])
def test_codes_outside_the_list_are_refused_not_wrapped(code):
    b = blade(6)
    with pytest.raises(NotAllowed):
        b.ref_name(code)
    with pytest.raises(NotAllowed):
        b.output_name(code)
