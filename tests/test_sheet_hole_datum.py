"""The folded envelope and the sheet base have different drilling planes."""

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.errors import CadError
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.rules import check_part


UP = dict(edge="front", length=60)
DOWN = dict(edge="back", length=40, direction="down")


def _spec(*features, flanges=(UP, DOWN)):
    base = dict(profile=dict(shape="rect", width=60, height=120), thickness=3)
    if flanges is None:
        base.update(type="extrude")
    else:
        base.update(type="sheet_metal", flanges=list(flanges))
    return PartSpec.model_validate(dict(name="Bracket", part_no="T", title="Bracket", material="SPCC",
                                        category="machined" if flanges is None else "sheet_metal",
                                        surface_treatment="无", base=base, features=features))


def _sketches(spec, part, via="cut"):
    return {op.args["sketch"]: op.args for op in compile_part(spec, part, holes_via=via)
            if op.op == "sketch_on_face"}


@pytest.mark.parametrize("flanges,zmin,zmax", [
    ((UP,), 0, 60), ((DOWN,), -37, 3), ((UP, DOWN), -37, 60), ((), 0, 3), (None, 0, 3),
])
@pytest.mark.parametrize("face,z,sign", [("top", 3, 1), ("bottom", 0, -1)])
def test_base_slot_uses_sheet_faces_in_both_directions(flanges, zmin, zmax, face, z, sign):
    positions = [(-15.8, 36), (10.4, 36)]
    spec = _spec(dict(feature="hole", type="slot", face=face, size=3.5, name="Slots", positions=positions,
                      slot_length=16, slot_angle=90), flanges=flanges)
    part = resolve_part(spec)
    hole, = part.holes
    assert (part.bbox.zmin, part.bbox.zmax) == (zmin, zmax)
    assert hole.depth == 3 and hole.at is None
    assert [i.xyz for i in hole.instances] == [(*uv, z) for uv in positions]
    if flanges is not None:
        assert hole.flat_uv == positions
    entry = _sketches(spec, part)["SK_Slots"]
    assert entry["plane_coord"] == z
    assert entry["ray_from"] == (*positions[0], z + sign * .5)
    assert tuple(entry["ray_dir"]) == (0, 0, -sign)


@pytest.mark.parametrize("face,z", [("top", 3), ("bottom", 0)])
def test_round_holes_and_seats_use_local_stock(face, z):
    spec = _spec(dict(feature="hole", type="simple", name="Drill", face=face, size=4, positions=[[0, 10]]),
                 dict(feature="hole", type="counterbore", name="Seat", face=face, size="M3", positions=[[0, -10]],
                      counterbore=dict(diameter=6.5, depth=1.5)),
                 dict(feature="hole", type="simple", name="Fine", face=face, size=.25, positions=[[15, 0]]))
    part = resolve_part(spec)
    sketches = _sketches(spec, part)
    for name in ("SK_Drill", "SK_Seat", "SK_Seat_CB"):
        assert sketches[name]["plane_coord"] == z
    assert sketches["SK_Seat_CB"]["verify_entry"]
    assert _sketches(spec, part, "wizard")["SK_Drill"]["plane_coord"] == z
    assert [r["target"] for r in check_part(part) if r["rule"] == "R009"] == ["Fine"]


@pytest.mark.parametrize("face", ["top", "bottom"])
def test_blind_depth_and_drill_tip_stop_at_opposite_base_face(face):
    hole = dict(feature="hole", type="simple", name="Drill", face=face, size=2, depth=2.75, positions=[[0, 0]])
    part = resolve_part(_spec(hole))
    assert [r["target"] for r in check_part(part) if r["rule"] == "R004"] == ["Drill"]
    with pytest.raises(CadError, match="drill point must stay inside"):
        resolve_part(_spec(dict(hole, drill_point_angle=90)))


def test_explicit_and_flange_entries_keep_their_planes():
    spec = _spec(dict(feature="hole", type="simple", name="At", face="top", at=2, size=4, positions=[[0, 0]]),
                 dict(feature="hole", type="simple", name="Side", face="front", size=4, positions=[[0, 35]]))
    part = resolve_part(spec)
    assert [h.instances[0].xyz for h in part.holes] == [(0, 0, 2), (0, -60, 35)]
    sketches = _sketches(spec, part)
    assert sketches["SK_At"]["plane_coord"] == 2
    assert sketches["SK_Side"]["plane_coord"] == -60
