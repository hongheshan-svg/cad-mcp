"""装配里只固定一个基准件，其余件用可编辑的基准面配合。"""
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.compile import compile_assembly
from cadmcp.adapters.solidworks.executor import SwExecutor, _assembly_transform_data
from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.ir import AssemblySpec
from cadmcp.ir.assembly_resolve import (SourceInfo, matmul, plane_mate_rows, resolve_assembly, rotate_xyz,
                                        translate)
from cadmcp.ir.contact_mates import contact_mates
from cadmcp.ir.resolve import Box, ResolvedRef


def _source(name):
    size = {"part:Base": (100, 80, 10), "part:Post": (10, 10, 50), "part:Top": (100, 80, 8)}[name]
    box = Box(-size[0] / 2, size[0] / 2, -size[1] / 2, size[1] / 2, 0, size[2])
    return SourceInfo(name, "part", name[5:], name[5:], "45#", 1., box,
                      {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0., 0., 0.))})


def _ops(*components):
    spec = AssemblySpec.model_validate(dict(name="A", part_no="A", title="A", components=list(components)))
    files = {c.id: f"/{c.source[5:]}.SLDPRT" for c in spec.components}
    return compile_assembly(spec, resolve_assembly(spec, _source), files)


def test_every_part_but_the_base_gets_editable_mates_even_when_the_spec_says_fixed():
    ops = _ops(dict(id="base", source="part:Base"),
               dict(id="p1", source="part:Post", place=dict(offset=[-40, 0, 10], mode="fixed")),
               dict(id="p2", source="part:Post", place=dict(offset=[40, 0, 10], rotate=[0, 0, 90])),
               dict(id="top", source="part:Top", place=dict(offset=[0, 0, 60], mode="fixed")))
    assert [op.args["instance"] for op in ops if op.op == "fix_component"] == ["base"]
    mates = {op.args["instance"]: op.args for op in ops if op.op == "mate_planes"}
    assert {k: v["target"] for k, v in mates.items()} == {"p1": "base", "p2": "base", "top": "p1"}
    assert [o["target"] for o in mates["top"]["others"]] == ["p2", "base"]
    assert [r["distance_mm"] for r in mates["p1"]["rows"]] == [-40, 0, 10]
    assert [r["own"] for r in mates["p2"]["rows"]] == [1, 0, 2]
    assert mates["top"]["rows"][2]["distance_mm"] == 50
    assert next(op for op in ops if op.op == "verify_plane_mates").args["transforms"].keys() == mates.keys()


def test_tilted_part_uses_a_coordinate_mate_instead_of_being_fixed():
    ops = _ops(dict(id="base", source="part:Base"),
               dict(id="p1", source="part:Post", place=dict(offset=[0, 0, 10], rotate=[0, 30, 0], mode="fixed")))
    assert [op.op for op in ops if op.op in ("mate_planes", "mate_coordinate", "fix_component")] == [
        "fix_component", "mate_coordinate"]


def test_plane_rows_follow_right_angle_turns():
    assert plane_mate_rows(translate(5, 0, 0), matmul(translate(5, 7, 0), rotate_xyz(180, 0, 0))) == [
        dict(axis=0, own=0, aligned=True, distance_mm=0.), dict(axis=1, own=1, aligned=False, distance_mm=7.),
        dict(axis=2, own=2, aligned=False, distance_mm=0.)]
    assert plane_mate_rows(translate(0, 0, 0), rotate_xyz(0, 30, 0)) is None


class _Assembly:
    """只模拟配合需要的部分：距离方向给反时，组件会被挪到另一侧。"""

    def __init__(self):
        self.components, self.mates, self.selected, self.wrong_flip = [], [], [], True
        self.Extension = SimpleNamespace(DeleteSelection2=self._delete)
        self.SelectionManager = SimpleNamespace(CreateSelectData=SimpleNamespace)
        self.refuse = set()  # 这些类型的配合一加就把件带偏

    def add(self, native_id, name, transform, fixed=False):
        comp = SimpleNamespace(Name2=name, fixed=fixed, GetID=lambda: native_id)
        comp.IsFixed = lambda: comp.fixed
        comp.Transform2 = SimpleNamespace(ArrayData=_assembly_transform_data(transform))
        comp.GetMates = lambda: [m for m in self.mates if comp in m.parts]
        comp.Select4 = lambda *_: self.selected.append(comp) or True
        planes = [SimpleNamespace(GetTypeName2=lambda: "RefPlane", owner=comp) for _ in range(3)]
        for plane, following in zip(planes, [*planes[1:], None]):
            plane.GetNextFeature = lambda following=following: following
            plane.Select2 = lambda *_, plane=plane: self.selected.append(plane) or True
        comp.FirstFeature = lambda: planes[0]
        comp.GetPathName, comp.ReferencedConfiguration = lambda: name + ".SLDPRT", "默认"
        comp.GetBodies3 = lambda *_: ()
        self.components.append(comp)
        return comp

    def GetComponents(self, _top):
        return self.components

    def ClearSelection2(self, _all):
        self.selected.clear()

    def FixComponent(self):
        self.selected[-1].fixed = True

    def UnfixComponent(self):
        self.selected[-1].fixed = False

    def ForceRebuild3(self, _top):
        return True

    def _delete(self, _options):
        self.mates.remove(self.selected[-1])
        return True

    def AddMate5(self, kind, align, flip, distance, *_):
        target, own = (plane.owner for plane in self.selected)
        mate = SimpleNamespace(Name="", kind=kind, distance=distance, parts=(target, own), GetMateEntityCount=lambda: 2,
                               Type=kind, MateEntity=lambda i: SimpleNamespace(ReferenceComponent=(target, own)[i]))
        mate.Select2 = lambda *_: self.selected.append(mate) or True
        self.mates.append(mate)
        if distance and flip is not self.wrong_flip or kind in self.refuse:
            own.Transform2 = SimpleNamespace(ArrayData=[*own.Transform2.ArrayData[:9], 9., 9., 9., 1.])
        return mate


@pytest.fixture
def rig(monkeypatch):
    ex = SwExecutor.__new__(SwExecutor)
    ex.model, ex.readback, ex.features = _Assembly(), {}, {}
    ex.pythoncom = SimpleNamespace(com_error=OSError)
    ex.math = SimpleNamespace(CreateTransform=lambda values: SimpleNamespace(ArrayData=values))
    ex.c = SimpleNamespace(swMateCOINCIDENT=0, swMateDISTANCE=5, swMateCOORDINATE=20, swMateCONCENTRIC=1,
                           swMatePARALLEL=3, swMateAlignALIGNED=0,
                           swMateAlignANTI_ALIGNED=1)
    monkeypatch.setattr(ex, "_qi", lambda obj, _interface: obj)
    poses = {"base": translate(0, 0, 0), "p1": translate(-40, 0, 10)}
    ex.features["base"] = ex.model.add(1, "Base-1", poses["base"], fixed=True)
    ex.features["p1"] = ex.model.add(2, "Post-1", poses["p1"])
    return ex, poses


def _mate(ex, poses):
    return ex.op_mate_planes("p1", "base", plane_mate_rows(poses["base"], poses["p1"]), poses["p1"], {})


def test_wrong_distance_side_is_flipped_and_mates_get_readable_names(rig):
    ex, poses = rig
    assert _mate(ex, poses)["mate"] == "planes"
    assert [(m.Name, m.kind, round(m.distance * 1000, 6)) for m in ex.model.mates] == [
        ("Post-1_定位X", 5, 40), ("Post-1_定位Y", 0, 0), ("Post-1_定位Z", 5, 10)]
    assert not ex.features["p1"].fixed
    assert ex.op_verify_plane_mates({"p1": poses["p1"]}) == {"mated": 1, "fixed": []}


def test_part_displaced_by_the_full_rebuild_is_restored_fixed_and_reported(rig):
    ex, poses = rig
    _mate(ex, poses)
    ex.features["p1"].Transform2 = SimpleNamespace(ArrayData=_assembly_transform_data(translate(1, 2, 3)))
    assert ex.op_verify_plane_mates({"p1": poses["p1"]}) == {"mated": 0, "fixed": ["p1"]}
    assert ex.features["p1"].fixed and not ex.model.mates
    assert ex.features["p1"].Transform2.ArrayData == _assembly_transform_data(poses["p1"])
    assert ex.readback["unmated_components"][0]["instance"] == "p1"


def test_ai_revision_moves_a_mated_part_and_rewrites_its_distances(rig):
    ex, poses = rig
    _mate(ex, poses)
    target = translate(-30, 0, 10)
    assert ex.op_move_fixed_occurrences({2: target}, followers={2: 1}, check_only=True) == {}
    assert len(ex.model.mates) == 3
    ex.op_move_fixed_occurrences({2: target})
    assert [round(m.distance * 1000, 6) for m in ex.model.mates] == [30, 0, 10]
    assert not ex.features["p1"].fixed
    ex.op_move_fixed_occurrences({2: target}, verify_only=True)


def test_moving_only_the_base_keeps_the_mated_part_in_place(rig):
    ex, poses = rig
    _mate(ex, poses)
    ex.op_move_fixed_occurrences({1: translate(5, 0, 0)})
    assert ex.features["base"].fixed
    assert [round(m.distance * 1000, 6) for m in ex.model.mates] == [45, 0, 10]
    assert ex.features["p1"].Transform2.ArrayData == pytest.approx(_assembly_transform_data(poses["p1"]))


# ---- 面贴面、孔对孔 ----

def _block(x0, y0, z0, x1, y1, z1, *holes):
    """长方体的六个面，加上沿 Z 通孔 (x, y, 直径)。"""
    lo, hi, out = (x0, y0, z0), (x1, y1, z1), []
    for axis in range(3):
        for sign, at in ((-1, lo), (1, hi)):
            box = [*lo, *hi]
            box[axis] = box[axis + 3] = at[axis]
            out.append(dict(kind="plane", normal=[sign * (k == axis) for k in range(3)], box=box))
    return out + [_cylinder(x, y, d, z0, z1) for x, y, d in holes]


def _cylinder(x, y, d, z0, z1, inner=True):
    r = d / 2
    return dict(kind="cylinder", axis=[0, 0, 1], point=[x, y, 0], radius=r, inner=inner,
                box=[x - r, y - r, z0, x + r, y + r, z1])


def _plan(target, own, pose):
    return contact_mates(target, own, plane_mate_rows(translate(0, 0, 0), pose))


BASE = _block(-50, -40, 0, 50, 40, 10, (-40, 0, 6.8), (40, 0, 8))


def test_seated_part_without_holes_uses_the_touching_face_and_keeps_distances_sideways():
    plan = _plan(BASE, _block(-5, -5, 0, 5, 5, 50), translate(-20, 0, 10))
    assert [(m["type"], m["axis"]) for m in plan] == [("plane", 0), ("plane", 1), ("face", 2)]
    assert BASE[plan[2]["target_face"]]["normal"] == [0, 0, 1]
    assert plan[0]["distance_mm"] == -20


def test_matching_pin_hole_is_preferred_and_rotation_is_locked():
    own = _block(-50, -40, 0, 50, 40, 8, (-40, 0, 9), (40, 0, 8))
    plan = _plan(BASE, own, translate(0, 0, 10))
    assert [m["type"] for m in plan] == ["concentric", "face", "parallel"]
    assert (plan[0]["target_face"], plan[0]["own_face"]) == (7, 7)
    assert plan[2]["axis"] != 2


def test_upside_down_part_and_pin_in_hole_are_recognized():
    own = [*_block(-5, -5, 0, 5, 5, 20), _cylinder(0, 0, 8, -10, 0, inner=False)]
    pose = matmul(translate(40, 0, 0), rotate_xyz(180, 0, 0))
    plan = _plan(BASE, own, pose)
    assert [m["type"] for m in plan] == ["concentric", "face", "parallel"]
    assert plan[0]["aligned"] is False


@pytest.mark.parametrize("pose", [translate(0, 0, 10.1), translate(100.4, 0, 10), translate(300, 0, 0)])
def test_gap_or_sliver_is_not_a_contact(pose):
    assert _plan(BASE, _block(-50, -40, 0, 50, 40, 8), pose) is None


def test_two_shafts_side_by_side_on_one_axis_are_not_a_hole_fit():
    pin = [_cylinder(0, 0, 8, 0, 20, inner=False)]
    assert _plan(pin, pin, translate(0, 0, 10)) is None


def _give_faces(ex, instance, faces):
    comp, model = ex.features[instance], ex.model
    native = []
    for face in faces:
        cyl = face["kind"] == "cylinder"
        surface = SimpleNamespace(IsPlane=lambda cyl=cyl: not cyl, IsCylinder=lambda cyl=cyl: cyl)
        item = SimpleNamespace(owner=comp, GetSurface=lambda surface=surface: surface, GetBox=lambda face=face: [
            v / 1000 for v in face["box"]], GetEdges=lambda: [SimpleNamespace(
                GetStartVertex=lambda: None, GetCurve=lambda: SimpleNamespace(IsCircle=lambda: True))])
        if cyl:
            surface.CylinderParams = [*(v / 1000 for v in face["point"]), *face["axis"], face["radius"] / 1000]
            item.FaceInSurfaceSense = lambda face=face: face["inner"]
        else:
            item.Normal = face["normal"]
        item.Select4 = lambda _append, data, item=item: data.Mark == 1 and (model.selected.append(item) or True)
        native.append(item)
    comp.GetBodies3 = lambda *_: (SimpleNamespace(GetFaceCount=lambda: len(native), GetFaces=lambda: native),)


@pytest.fixture
def seated(rig):
    ex, poses = rig
    _give_faces(ex, "base", BASE)
    _give_faces(ex, "p1", _block(-5, -5, 0, 5, 5, 50, (0, 0, 6.8)))
    return ex, poses


def _names(ex):
    return [(m.Name, m.kind) for m in ex.model.mates]


def test_executor_builds_hole_and_face_mates(seated):
    ex, poses = seated
    assert _mate(ex, poses)["mate"] == "contact"
    assert _names(ex) == [("Post-1_同轴Z", 1), ("Post-1_贴合Z", 0), ("Post-1_平行X", 3)]
    assert ex.op_verify_plane_mates({"p1": poses["p1"]}) == {"mated": 1, "fixed": []}
    assert ex.readback["component_mates"]["p1"]["to"] == "base"


def test_failed_contact_mates_are_removed_and_replaced_by_distances(seated):
    ex, poses = seated
    ex.model.refuse = {1}
    result = _mate(ex, poses)
    assert result["mate"] == "planes" and result["contact_mate_errors"]
    assert [n for n, _ in _names(ex)] == ["Post-1_定位X", "Post-1_定位Y", "Post-1_定位Z"]
    assert ex.features["p1"].Transform2.ArrayData == _assembly_transform_data(poses["p1"])


def test_touching_neighbour_is_used_when_the_named_target_is_not_in_contact(rig):
    ex, poses = rig
    top = translate(-40, 0, 60)
    ex.features["top"] = ex.model.add(3, "Top-1", top)
    _give_faces(ex, "base", BASE)
    _give_faces(ex, "p1", _block(-5, -5, 0, 5, 5, 50))
    _give_faces(ex, "top", _block(-50, -40, 0, 50, 40, 8))
    result = ex.op_mate_planes("top", "base", plane_mate_rows(poses["base"], top), top, {},
                               others=[dict(target="p1", rows=plane_mate_rows(poses["p1"], top))])
    assert (result["mate"], result["target"]) == ("contact", "p1")


def test_ai_move_rebuilds_contacts_and_the_constraint_check_accepts_only_that(seated):
    ex, poses = seated
    _mate(ex, poses)

    def state():
        return [(id(m), m.Name, m.kind, False) for m in ex.model.mates]

    before = state()
    target = translate(-30, 0, 10)  # 离开孔位，底面仍贴着
    ex.op_move_fixed_occurrences({2: target})
    assert _names(ex) == [("Post-1_定位X", 5), ("Post-1_定位Y", 0), ("Post-1_贴合Z", 0)]
    ex.op_move_fixed_occurrences({2: target}, verify_only=True)
    same = SolidWorksAdapter.same_assembly_constraints
    user = (9, "重合1", "MateCoincident", False)
    assert same(None, [*before, user], [*state(), user], moved=True)
    assert not same(None, [*before, user], state(), moved=True)
    assert not same(None, before, state()[:2], moved=True)
    assert not same(None, before, state(), moved=False)
