"""Independent solid and machine-program replay for a stepped parallel finger."""
from hashlib import sha256
import json
import math

import pytest

pytest.importorskip("OCP")

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.ir.resolve import resolve_part
from cadmcp.jaw_finger import finger_spec
from cadmcp.learn.jaw_finger import export_finger, make_finger, replay_finger
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _common, _read, _volume


DIMS = dict(reach_mm=130, nose_mm=3, width_mm=8, tip_mm=3, root_mm=6.5,
            transition_mm=60, mount_mm=22, bore_mm=3.4, pitch_mm=12)


def _compile(dims):
    spec = finger_spec(**dims, part_no="TEST-FINGER-1", material="SUS304")
    return compile_part(spec, resolve_part(spec), holes_via="cut")


def test_readback_is_solid_with_full_contact_datum_and_two_registered_bores():
    raw, proof = export_finger(**DIMS)
    json.dumps(proof, allow_nan=False)
    assert proof["passed"] and proof["readback"] and proof["inverse_same_solid"]
    assert proof["sha256"] == sha256(raw).hexdigest()
    assert proof["solid_count"] == 1 and proof["difference"]["same_solid"]
    assert not proof["native_verified"] and not proof["production_release"]
    assert proof["bounds_mm"] == ((-3., -4., 0.), (152., 4., 6.5))
    assert [row["center_mm"] for row in proof["holes"]] == [(135., 0.), (147., 0.)]
    assert all(h["through"] and h["span_mm"] == (0, 6.5) and h["diameter_mm"] == 3.4 for h in proof["holes"])
    assert proof["volume_mm3"] == pytest.approx(8*(63*3+92*6.5)-13*math.pi*1.7**2)
    saved = _read(raw)
    assert _common(saved, _box(-3, 60, -5, 5, 3, 7)) == 0
    assert _common(saved, _box(-3, 60, -5, 5, 0, 3)) == pytest.approx(63*8*3)


@pytest.mark.parametrize("revision", [
    {}, dict(reach_mm=90, transition_mm=90, tip_mm=2.2, width_mm=10, pitch_mm=14),
    dict(nose_mm=140), dict(nose_mm=150), dict(root_mm=8.5, transition_mm=3.2),
])
def test_native_operations_and_independent_side_profile_match(revision):
    dims = DIMS | revision
    ops = _compile(dims)
    expected = make_finger(**dims)
    assert _difference(expected, replay_finger(ops))["same_solid"]
    records = json.loads(json.dumps([op.to_dict() for op in ops]))
    records[2:11] = reversed(records[2:11])
    assert _difference(expected, replay_finger(records))["same_solid"]


def test_same_volume_revision_has_a_nonempty_difference():
    revised = replay_finger(_compile(dict(DIMS, pitch_mm=9)))
    nominal = make_finger(**DIMS)
    assert _volume(nominal) == pytest.approx(_volume(revised))
    assert not _difference(nominal, revised)["same_solid"]


@pytest.mark.parametrize("change", [
    dict(transition_mm=131), dict(transition_mm=0), dict(nose_mm=-1),
    dict(tip_mm=6.5), dict(pitch_mm=3.4), dict(bore_mm=8),
    dict(mount_mm=15.3), dict(root_mm=True), dict(width_mm=float("nan")),
])
def test_invalid_dimensions(change):
    with pytest.raises(ValueError):
        make_finger(**(DIMS | change))


@pytest.mark.parametrize("code,field,value", [
    ("sketch_on_face", "ray_dir", [0, 0, 1]),
    ("sketch_on_face", "ray_from", [1000, 0, 7.]),
    ("sketch_center_rectangle", "center", [60., 0.]),
    ("extrude_boss", "depth_equation", '"Width"'),
    ("extrude_cut", "depth", 1.5),
    ("extrude_cut", "draft_deg", 1),
    ("sketch_circles", "points", [[135, 0, 6.5], [147, 0, 6.4]]),
    ("sketch_circles", "points", [[136, 0, 6.5], [148, 0, 6.5]]),
    ("hole_sketch_dimensions", "diameter", 2.5),
    ("coordinate_system", "origin", [-3, 0, 0]),
    ("ref_plane_coincident", "point", [0, 0, 2.5]),
])
def test_wrong_operation_or_datum_is_not_silently_reconstructed(code, field, value):
    ops = [op.to_dict() for op in _compile(DIMS)]
    next(op["args"] for op in ops if op["op"] == code)[field] = value
    with pytest.raises(ValueError):
        replay_finger(ops)


def test_missing_or_extra_steps_rejected():
    ops = _compile(DIMS)
    for bad in (ops[:-1], [*ops, ops[-1]], [op for op in ops if op.op != "dimension_profile"]):
        with pytest.raises(ValueError):
            replay_finger(bad)
