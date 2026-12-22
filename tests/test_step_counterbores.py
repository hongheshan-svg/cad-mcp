import asyncio
import hashlib
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.gateway.server import init
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.step_counterbores import extract_counterbores, _separation
from cadmcp.learn.step_plate import draft_plate
from test_step_shoulders import sample


def cross(path, x=15):
    path.write_bytes(sample(plate=True, side=True, cross=True, offset_x=x))
    return path


def test_cross_drilled_plate(tmp_path):
    path = cross(tmp_path/"cross.step")
    report = extract_counterbores(path)
    assert report["status"] == "hold" and not report["production_release"]
    assert report["nearest_lower_bound"]["lower_bound_mm"] == pytest.approx(8.4)
    draft = draft_plate(path, name="Cross", material="Q235")
    assert draft["registration"]["status"] == "unique"
    expected = 55*34*10-math.pi*(25*5.7+2.75**2*4.3+9*4+1.6**2*30)
    for features in (draft["part"]["features"], report["features"]):
        spec = PartSpec.model_validate(draft["part"] | {"features": features})
        part = resolve_part(spec)
        assert part.volume_mm3 == pytest.approx(expected)
        assert [h.face for h in part.holes] == ["bottom", "front"]
        assert part.holes[1].instances[0].xyz == (15, -13, 5.7)
        cuts = [op.args for op in compile_part(spec, part) if op.op == "extrude_cut"]
        assert sorted(c["depth"] for c in cuts if c["end"] == "blind") == [4, 5.7]


def test_conflicting_cutters_and_incomplete_holes(tmp_path):
    path = cross(tmp_path/"cross.step", 4)
    report = extract_counterbores(path)
    assert not report["features"] and len(report["conflicts"]) == 1
    with pytest.raises(ValueError, match="overlapping"):
        draft_plate(path, name="Cross", material="Q235")
    path.write_bytes(sample(split=True))
    report = extract_counterbores(path)
    assert not report["features"] and report["unresolved"][0]["issue"] == "interrupted_wall"
    path.write_bytes(sample(plate=True, opposed=True))
    report = extract_counterbores(path)
    assert not report["features"] and all("local_exit" in s["issues"] for s in report["sites"])


def test_parallel_and_perpendicular_finite_spans():
    a = ("seat", (0, 0, 0), 0, (0, 10), 3)
    assert _separation(a, ("pilot", (0, 0, 8), 0, (13, 20), 1)) == 5
    assert _separation(a, ("pilot", (4, 0, 8), 1, (-1, 1), 1)) == 4
    assert _separation(a, ("pilot", (15, 0, 0), 1, (-1, 1), 1)) == 4


def test_mcp_scope_and_hash(svc, tmp_path):
    source = tmp_path/"source"
    source.mkdir()
    path = cross(source/"plate.step")
    api = init(svc)

    async def call(digest):
        result = await api.call_tool("cad_extract_step_counterbores",
                                     dict(file=str(path), expected_sha256=digest))
        return result.structured_content

    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert asyncio.run(call(digest))["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(source)
    assert asyncio.run(call("0"*64))["error"]["code"] == "CHECKS_NOT_PASSED"
    r = asyncio.run(call(digest))
    assert r["ok"] and len(r["features"]) == 2 and not svc.sessions


def test_verified_pointed_recess_depth_volume_and_operations(tmp_path):
    from cadmcp.adapters.creo.compile import compile_part as creo
    from cadmcp.adapters.freecad.compile import compile_part as freecad
    from cadmcp.errors import CadError

    path = tmp_path/"pointed.step"
    path.write_bytes(sample(plate=True, tip=True))
    report = extract_counterbores(path)
    site, = report["sites"]
    assert site["termination"] == "drill_point" and site["issues"] == []
    assert site["drill_point"]["apex_mm"] == (0., 0., 7.05)
    assert site["straight_depth_mm"] == 10 and site["drill_point"]["length_mm"] == 2.75
    feature, = report["features"]
    assert feature["depth"] == 10 and feature["drill_point_angle"] == 90
    spec = PartSpec(name="Probe", part_no="Probe", title="Probe", material="Q235",
                    base=dict(type="extrude", thickness=15, profile=dict(shape="rect", width=55, height=34)),
                    features=[feature])
    part = resolve_part(spec)
    assert part.volume_mm3 == pytest.approx(55*34*15-math.pi*(25*5.7+2.75**2*(4.3+2.75/3)))
    assert "钻尖90°" in part.holes[0].callout
    ops = [op for op in compile_part(spec, part) if op.op in ("extrude_cut", "drill_points")]
    assert [op.op for op in ops] == ["extrude_cut", "drill_points", "extrude_cut"]
    pilot, tip, seat = [op.args for op in ops]
    assert pilot["depth"] == 10 and seat["depth"] == 5.7
    assert pilot["end"] == seat["end"] == "blind"
    assert tuple(tip["bottoms"][0]) == (0, 0, 10)
    assert tip["length"] == pytest.approx(2.75)
    for compile_model, args in ((creo, (spec, part)), (freecad, (part,))):
        with pytest.raises(CadError, match="counterbore drill point"):
            compile_model(*args)
    spec.base.thickness = 12
    with pytest.raises(CadError, match="drill point must stay inside"):
        resolve_part(spec)


@pytest.mark.parametrize("old,new", [
    (b"0.7853981633974483", b"1.0"),
    (b"7.05", b"7.5"),
    (b"(0.,0.,-1.)", b"(0.,0.,1.)"),
    (b",2.75,0.785", b",2.65,0.785"),
])
def test_unverified_tip_never_defaults_to_through(tmp_path, old, new):
    path = tmp_path/"altered.step"
    raw = sample(plate=True, tip=True)
    assert old in raw
    path.write_bytes(raw.replace(old, new))
    report = extract_counterbores(path)
    assert not report["features"]
    assert report["sites"][0]["termination"] == "unverified"


def test_opposed_shared_pilot_is_not_a_local_exit_for_machining(tmp_path):
    path = tmp_path/"paired.step"
    path.write_bytes(sample(plate=True, opposed=True))
    a, b = extract_counterbores(path)["sites"]
    assert a["termination"] == b["termination"] == "shared_pilot"
    assert a["peer_shoulder"] == b["shoulder_face"] and b["peer_shoulder"] == a["shoulder_face"]


def test_tip_envelope_participates_in_side_drill_clearance():
    from cadmcp.learn.step_counterbores import _spans

    site = dict(entry_mm=(0, 0, 0), shoulder_mm=(0, 0, 3), exit_mm=(0, 0, 10), axis=2,
                seat_diameter_mm=8, bore_diameter_mm=4, drill_point=dict(apex_mm=(0, 0, 14)))
    crossing = ("pilot", (-5, 0, 13), 0, (-5, 5), .5)
    seat, pilot, tip = _spans(site)
    assert min(_separation(span, crossing) for span in (seat, pilot)) > 0
    assert _separation(tip, crossing) == 0
