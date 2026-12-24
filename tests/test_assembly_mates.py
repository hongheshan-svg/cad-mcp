"""装配里只固定一个基准件，其余件用可编辑的基准面配合。"""
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.compile import compile_assembly
from cadmcp.adapters.solidworks.executor import SwExecutor, _assembly_transform_data
from cadmcp.ir import AssemblySpec
from cadmcp.ir.assembly_resolve import (SourceInfo, matmul, plane_mate_rows, resolve_assembly, rotate_xyz,
                                        translate)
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
        if distance and flip is not self.wrong_flip:
            own.Transform2 = SimpleNamespace(ArrayData=[*own.Transform2.ArrayData[:9], 9., 9., 9., 1.])
        return mate


@pytest.fixture
def rig(monkeypatch):
    ex = SwExecutor.__new__(SwExecutor)
    ex.model, ex.readback, ex.features = _Assembly(), {}, {}
    ex.math = SimpleNamespace(CreateTransform=lambda values: SimpleNamespace(ArrayData=values))
    ex.c = SimpleNamespace(swMateCOINCIDENT=0, swMateDISTANCE=5, swMateCOORDINATE=20, swMateAlignALIGNED=0,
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
