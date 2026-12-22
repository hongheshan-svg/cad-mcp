"""A correct total does not identify which slot moved or account for other edits."""
import hashlib

import pytest

from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.slot_inset_change import verify_slot_shift

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def _plate(xs, *, bore=5, notch=0, blind=False, vertical=False):
    part = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 3), 65, 60, 12).Shape()

    def cut(tool):
        nonlocal part
        part = _solid(BRepAlgoAPI_Cut(part, tool.Shape()).Shape())

    def drill(x, y, z, radius):
        cut(BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1)), radius, 16))

    drill(bore, 7, 2, 1)
    if notch:
        cut(BRepPrimAPI_MakeBox(gp_Pnt(53, 6, 15-notch), notch, notch, 1))
    for i, x in enumerate(xs):
        y, z = 17+28*i, 4 if blind else 2
        u, v = (0, 7.5) if vertical else (7.5, 0)
        drill(x-u, y-v, z, 4.2)
        drill(x+u, y+v, z, 4.2)
        if vertical:
            cut(BRepPrimAPI_MakeBox(gp_Pnt(x-4.2, y-7.5, z), 8.4, 15, 16))
        else:
            cut(BRepPrimAPI_MakeBox(gp_Pnt(x-7.5, y-4.2, z), 15, 8.4, 16))
    return _roundtrip({"Trial": part})[1]


def _moves():
    return [dict(before_mm=[x, y], after_mm=[end, y], width_mm=8.4, center_distance_mm=15, span_mm=[3, 15])
            for x, y, end in [(24, 17, 26.3), (41, 45, 38.7)]]


@pytest.fixture(scope="module")
def original():
    return _plate([24, 41])


def test_both_directions_and_round_end_coverage(original):
    revised = _plate([26.3, 38.7])
    report = verify_slot_shift(original, revised, _moves())
    assert report["passed"] and not report["issues"]
    assert not report["production_release"] and not report["native_verified"]
    assert report["original_sha256"] == hashlib.sha256(original).hexdigest()
    assert report["revised_sha256"] == hashlib.sha256(revised).hexdigest()
    for row in report["moves"]:
        assert row["passed"] and not row["issues"]
        for key in ("expected_each_mm3", "added_mm3", "removed_mm3"):
            assert row[key] == pytest.approx(231.84)
    assert report["residual"]["same_solid"] and report["removed_mm3"] == pytest.approx(463.68)


@pytest.mark.parametrize("positions,wrong", [([26.3, 41], 1), ([21.7, 38.7], 0)])
def test_omitted_or_reversed_move_is_localized_even_at_equal_volume(original, positions, wrong):
    report = verify_slot_shift(original, _plate(positions), _moves())
    assert not report["passed"] and "slot_move_mismatch" in report["issues"]
    assert report["residual"] is None and report["moves"][1-wrong]["passed"]
    assert report["moves"][wrong]["issues"] == ["after_slot_missing_or_ambiguous"]
    if wrong == 0:
        assert report["added_mm3"] == pytest.approx(463.68)
        assert report["removed_mm3"] == pytest.approx(463.68)


@pytest.mark.parametrize("other", [dict(bore=5.05), dict(notch=.1), dict(notch=.01)])
def test_correct_moves_cannot_erase_an_unrelated_bore_or_tiny_cut(original, other):
    report = verify_slot_shift(original, _plate([26.3, 38.7], **other), _moves())
    assert not report["passed"] and "unexplained_geometry" in report["issues"]
    assert all(r["passed"] for r in report["moves"])
    residual = report["residual"]
    assert not residual["same_solid"] and residual["removed"]["count"] == 1
    if "notch" in other:
        assert residual["removed"]["volume_mm3"] == pytest.approx(other["notch"]**3)
        if other["notch"] == .01:
            assert report["issues"] == ["unexplained_geometry"]
    else:
        assert residual["added"]["volume_mm3"] == pytest.approx(residual["removed"]["volume_mm3"])


def test_round_bore_readback_catches_shift_that_boolean_can_merge(original):
    revised = _plate([26.3, 38.7], bore=5.0000002)
    report = verify_slot_shift(original, revised, _moves())
    assert not report["passed"] and "round_openings_changed" in report["issues"]
    assert len(report["round_openings"]["missing"]) == 2
    assert report["round_openings"]["unexpected"][0]["center_mm"][0] == pytest.approx(5.0000002, abs=1e-10)


@pytest.mark.parametrize("other", [dict(blind=True), dict(vertical=True)])
def test_wrong_opening_type_or_axis_is_a_hold(original, other):
    report = verify_slot_shift(original, _plate([26.3, 38.7], **other), _moves())
    assert not report["passed"] and all(not r["passed"] for r in report["moves"])


def test_declared_masks_bind_old_and_new_span_and_pitch(original):
    moves = _moves()
    moves[0]["span_mm"] = [2, 14]
    moves[1]["center_distance_mm"] = 14.9
    report = verify_slot_shift(original, _plate([26.3, 38.7]), moves)
    assert not report["passed"]
    assert all(r["issues"] == ["before_slot_missing_or_ambiguous", "after_slot_missing_or_ambiguous"]
               for r in report["moves"])


@pytest.mark.parametrize("distance", [17, 25])
def test_translation_beyond_the_straight_run_includes_the_lens_or_full_capsule(original, distance):
    moves = _moves()[:1]
    moves[0]["after_mm"][0] = 24+distance
    report = verify_slot_shift(original, _plate([24+distance, 41]), moves)
    assert report["passed"] and report["residual"]["same_solid"]
    assert report["added_mm3"] == pytest.approx(report["expected_each_mm3"])


@pytest.mark.parametrize("change", [dict(before_mm=[24, 18]), dict(after_mm=[24, 17]), dict(span_mm=[15, 3]),
                                    dict(width_mm=True), dict(center_distance_mm=float("nan"))])
def test_malformed_moves_raise_before_loading_any_step(change):
    with pytest.raises(ValueError):
        verify_slot_shift(b"", b"", [_moves()[0] | change])


def test_reused_openings_cannot_be_double_counted():
    one = _moves()[0]
    with pytest.raises(ValueError, match="overlapping"):
        verify_slot_shift(b"", b"", [one, one])
