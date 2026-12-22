"""Complete static pair measurements including repeated models, tangencies and containment."""
import hashlib
import json
import math

import pytest

from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, translate
from cadmcp.learn import configuration_pairs as cp
from cadmcp.learn.bench_export import _roundtrip

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Pnt


@pytest.fixture(scope="module")
def block():
    return _roundtrip({"Body": BRepPrimAPI_MakeBox(4., 2., 1.).Shape()})[1]


def _site(name, x=0., model="block"):
    return dict(instance=name, model=model, pose=translate(x, 0, 0))


def test_complete_pair_set_and_same_model_loaded_once(monkeypatch, block):
    read = cp._measure
    calls = []

    def measure(*args, **kwargs):
        calls.append(1)
        return read(*args, **kwargs)

    monkeypatch.setattr(cp, "_measure", measure)
    members = [_site("first"), _site("touch", 4), _site("cross", 3.), _site("far", 14.)]
    result = cp.inspect_pairs(members, {"block": block})
    json.dumps(result, allow_nan=False)
    assert len(calls) == 1 and result["complete"] and result["total_pairs"] == 6
    assert result["counts"] == dict(overlap=2, separated=3, contact_review=1)
    assert not result["no_overlap_detected"] and not result["clearance_verified"] and not result["production_release"]
    pairs = {(p["a"], p["b"]): p for p in result["pairs"]}
    assert pairs["first", "touch"]["gap_mm"] == 0.
    assert pairs["first", "touch"]["overlap_mm3"] == 0.
    assert pairs["first", "far"]["gap_mm"] == pytest.approx(10.)
    assert pairs["first", "cross"]["overlap_mm3"] == pytest.approx(2.)
    assert pairs["first", "cross"]["overlap_bounds_mm"] == ((3., 0., 0.), (4., 2., 1.))
    assert all(p["overlap_mm3"] == pytest.approx(p["reverse_overlap_mm3"]) for p in pairs.values())
    assert all(row["sha256"] == hashlib.sha256(block).hexdigest() and row["volume_mm3"] == pytest.approx(8.)
               for row in result["members"])


def test_minimum_distance_uses_cylinder_surfaces_even_where_boxes_overlap():
    raw = _roundtrip({"Cylinder": BRepPrimAPI_MakeCylinder(1., 2.).Shape()})[1]
    second = _site("b")
    second["pose"] = matmul(translate(1.5, 1.5, 0), rotate_xyz(0, 0, 43))
    result = cp.inspect_pairs([_site("a"), second], {"block": raw})
    pair, = result["pairs"]
    assert pair["status"] == "separated" and result["no_overlap_detected"]
    assert pair["gap_mm"] == pytest.approx(math.hypot(1.5, 1.5)-2.)


def test_identical_placements_and_thin_penetration_remain_overlaps(block):
    members = [_site("base"), _site("copy"), _site("thin", 3.99999)]
    result = cp.inspect_pairs(members, {"block": block})
    assert result["counts"] == dict(overlap=3)
    assert result["pairs"][0]["overlap_mm3"] == pytest.approx(8.)
    assert result["pairs"][1]["overlap_mm3"] == pytest.approx(2e-5)


def test_rotation_and_nested_solids_have_zero_body_gap(block):
    raw = _roundtrip({"Small": BRepPrimAPI_MakeBox(.5, .5, .5).Shape()})[1]
    obj = _site("inner", model="smaller")
    obj["pose"] = matmul(translate(2., .5, .25), rotate_xyz(0., 0., 90.))
    report = cp.inspect_pairs([_site("outer"), obj], {"block": block, "smaller": raw})
    pair, = report["pairs"]
    assert pair["status"] == "overlap" and pair["gap_mm"] == 0.
    assert pair["overlap_mm3"] == pytest.approx(.125)


def test_empty_or_one_active_instance_does_not_claim_separation(block):
    for group, shapes in [([], {}), ([_site("one")], {"block": block})]:
        report = cp.inspect_pairs(group, shapes)
        assert report["complete"] and report["total_pairs"] == 0 and not report["pairs"]
        assert report["no_overlap_detected"] is None and len(report["members"]) == len(group)


@pytest.mark.parametrize("axis,column,value", [(0, 0, -1), (1, 1, 2), (0, 1, .01), (0, 3, float("nan")),
                                                (2, 3, float("inf")), (3, 0, .1), (0, 0, True), (1, 3, 1e30)])
def test_nonrigid_and_nonfinite_transforms_fail_even_for_single_body(block, axis, column, value):
    obj = _site("bad")
    obj["pose"] = identity()
    obj["pose"][axis][column] = value
    with pytest.raises(ValueError, match="bad"):
        cp.inspect_pairs([obj], {"block": block})


def test_reject_wrong_membership_and_invalid_step_body(block):
    other = BRepPrimAPI_MakeBox(gp_Pnt(4., 0., 0.), 2., 1., 1.).Shape()
    two = _roundtrip(dict(a=other, b=BRepPrimAPI_MakeBox(1., 1., 1.).Shape()))[1]
    for group, shapes in [
        ([_site("a"), _site("A")], {"block": block}),
        ([_site("a")], {"block": two}), ([_site("a")], {"block": b"bad"}),
        ([_site("a")], {}), ([], {"unused": block}), ([_site(" ")], {"block": block}),
        ([_site(str(i)) for i in range(33)], {"block": block}),
    ]:
        with pytest.raises(ValueError):
            cp.inspect_pairs(group, shapes)


@pytest.mark.parametrize("result", [(0., 1e-9), (1., 1.001), (20., 20.), (float("nan"), 1.)])
def test_unreliable_intersection_never_yields_a_complete_configuration(block, monkeypatch, result):
    answers = iter(result)
    monkeypatch.setattr(cp, "_overlap", lambda a, b: (next(answers), a))
    with pytest.raises(ValueError, match="forward and reverse"):
        cp.inspect_pairs([_site("a"), _site("b")], {"block": block})


def test_distance_must_agree_with_shared_material(monkeypatch, block):
    monkeypatch.setattr(cp, "_gap", lambda a, b: 1.)
    with pytest.raises(ValueError, match="minimum distance"):
        cp.inspect_pairs([_site("a"), _site("b")], {"block": block})
