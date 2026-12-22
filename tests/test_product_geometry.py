"""产品 STEP 的面、孔识别、编号、查询，以及布置里基准和目标的引用核对。零件都是当场生成的虚构件。"""
import math
import sys

import pytest

from cadmcp.design import inputs, surfaces
from cadmcp.design.check import Findings
from cadmcp.design.layout import Layout
from cadmcp.errors import CadError

Z = (0, 0, 1)


def box(x, y, z, at=(0, 0, 0)):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(*map(float, at)), float(x), float(y), float(z)).Shape()


def rod(d, length, at, axis=Z):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*map(float, at)), gp_Dir(*map(float, axis))), d / 2, float(length)).Shape()


def tip(d, length, at, axis):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    return BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(*map(float, at)), gp_Dir(*map(float, axis))), d / 2, 0.0, length).Shape()


def cut(shape, *tools):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    for tool in tools:
        shape = BRepAlgoAPI_Cut(shape, tool).Shape()
    return shape


def moved(shape, axis=Z, deg=0.0, by=(0, 0, 0)):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec

    turn, shift = gp_Trsf(), gp_Trsf()
    turn.SetRotation(gp_Ax1(gp_Pnt(0, 0, 0), gp_Dir(*map(float, axis))), math.radians(deg))
    shift.SetTranslation(gp_Vec(*map(float, by)))
    return BRepBuilderAPI_Transform(shape, shift.Multiplied(turn), True).Shape()


def compound(*shapes):
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound

    out, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(out)
    for shape in shapes:
        builder.Add(out, shape)
    return out


def write(path, shape, unit="MM"):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Interface import Interface_Static
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    from cadmcp.geom import require

    require()  # 顺带关掉内核往 stdout 的打印
    writer = STEPControl_Writer()
    Interface_Static.SetCVal_s("write.step.unit", unit)
    try:
        writer.Transfer(shape, STEPControl_AsIs)
        assert writer.Write(str(path)) == IFSelect_RetDone
    finally:
        Interface_Static.SetCVal_s("write.step.unit", "MM")
    return path


def read(path):
    return inputs.read_file(str(path.resolve()), "product", "F1", lambda _: None)


def geometry(path):
    row = read(path)
    assert row["read_status"] == "read", row["reason"]
    return row["facts"]["geometry"]


def bracket():
    """100×60×20 板：D10 通孔、D8 深 10 盲孔（118° 钻尖）、D6.6/D11 沉孔、侧面 D4 平底盲孔。"""
    depth = 4 / math.tan(math.radians(59))
    return cut(box(100, 60, 20), rod(10, 30, (20, 30, -5)), rod(8, 20, (80, 30, 10)), tip(8, depth, (80, 30, 10), (0, 0, -1)),
               rod(6.6, 30, (50, 30, -5)), rod(11, 10, (50, 30, 13)), rod(4, 20, (65, -1, 10), (0, 1, 0)))


@pytest.fixture(scope="module")
def plate(tmp_path_factory):
    pytest.importorskip("OCP")
    return geometry(write(tmp_path_factory.mktemp("plate") / "bracket.step", bracket()))


def only(rows, **want):
    found = [r for r in rows if all(r[k] == v for k, v in want.items())]
    assert len(found) == 1, found
    return found[0]


# ---------------- 识别 ----------------
def test_holes_through_blind_and_counterbore(plate):
    assert len(plate["holes"]) == 4 and not plate["bosses"] and not plate["arcs"]
    through = only(plate["holes"], d_mm=10)
    assert through["through"] is True and through["depth_mm"] == 20 and through["ends_mm"] == [[20, 30, 0], [20, 30, 20]]
    blind = only(plate["holes"], d_mm=8)
    assert blind["through"] is False and blind["axis"] == [0, 0, 1] and blind["open_ends"] == [False, True]
    assert blind["segments"][0] == dict(from_mm=0, to_mm=10, d_mm=8) and blind["segments"][1]["shape"] == "cone"
    seat = only(plate["holes"], d_mm=6.6)
    assert seat["form"] == "counterbore" and seat["through"] is True
    assert seat["segments"] == [dict(from_mm=0, to_mm=7, d_mm=11), dict(from_mm=7, to_mm=20, d_mm=6.6)]
    side = only(plate["holes"], d_mm=4)
    assert side["through"] is False and side["axis"] == [0, -1, 0] and side["depth_mm"] == 19


def test_planes_have_outward_normals_and_extents(plate):
    top = only(plate["planes"], normal=[0, 0, 1], area_mm2=max(p["area_mm2"] for p in plate["planes"] if p["normal"] == [0, 0, 1]))
    assert top["area_mm2"] == pytest.approx(6000 - math.pi * (25 + 16 + 5.5**2), abs=.01) and len(top["loops"]) == 4
    assert top["at_mm"][2] == 20 and top["range_mm"][1] - top["range_mm"][0] == pytest.approx(100)
    assert surfaces.margin(top, (5, 5, 20)) == pytest.approx(5)
    assert surfaces.margin(top, (20, 30, 20)) == pytest.approx(-5)  # 在通孔里
    assert surfaces.margin(top, (-3, 5, 20)) == pytest.approx(-3)  # 在轮廓外


def test_shaft_steps_bore_groove_and_partial_cylinder(tmp_path):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    shaft = BRepAlgoAPI_Fuse(rod(30, 40, (0, 0, 0)), rod(20, 25, (0, 0, 40))).Shape()
    ring = cut(rod(26, 3, (0, 0, 0)), rod(18, 3, (0, 0, 0)))
    found = geometry(write(tmp_path / "shaft.step", cut(shaft, rod(8, 70, (0, 0, -1)), ring)))
    outer = max(found["bosses"], key=lambda r: r["d_mm"])
    assert [s["d_mm"] for s in outer["segments"]] == [20, 30] and outer["depth_mm"] == 65
    assert {(h["d_mm"], h["form"], h["through"]) for h in found["holes"]} == {(8, "plain", True), (26, "annular_groove", False)}
    notch = geometry(write(tmp_path / "notch.step", cut(box(40, 40, 10), rod(10, 20, (0, 20, -5)))))
    assert not notch["holes"]  # 半个孔不算孔
    assert only(notch["arcs"], concave=True)["angle_deg"] == pytest.approx(180, abs=.1)


def test_coaxial_holes_in_two_lugs_are_two_holes(tmp_path):
    lugs = cut(box(60, 20, 30), box(40, 20, 25, (10, 0, 5)), rod(6, 80, (-10, 10, 20), (1, 0, 0)))
    found = geometry(write(tmp_path / "lugs.step", lugs))
    assert [(h["d_mm"], h["depth_mm"], h["through"]) for h in found["holes"]] == [(6, 10, True)] * 2


def test_inclined_face_and_hole(tmp_path):
    wedge = cut(box(100, 40, 60), moved(box(300, 80, 100), (0, 1, 0), 30, (-50, -20, 60)))
    normal = (.5, 0, math.sqrt(3) / 2)
    face = max((p for p in geometry(write(tmp_path / "w.step", wedge))["planes"]
                if surfaces._angle(p["normal"], normal) < .01), key=lambda p: p["area_mm2"])
    at = face["at_mm"]
    deep = [a - 12 * n for a, n in zip(at, normal)]
    found = geometry(write(tmp_path / "hole.step", cut(wedge, rod(6, 40, deep, normal))))
    hole = only(found["holes"], d_mm=6)
    assert hole["through"] is False and hole["depth_mm"] == pytest.approx(12, abs=.001)
    assert hole["axis"] == pytest.approx(normal, abs=1e-5) and hole["ends_mm"][1] == pytest.approx(at, abs=.001)
    # 竖直钻进斜面：孔口不垂直于轴线，仍能判断开口
    drilled = geometry(write(tmp_path / "v.step", cut(wedge, rod(6, 200, (at[0], at[1], 10)))))
    hole = only(drilled["holes"], d_mm=6)
    assert hole["through"] is False and hole["open_ends"] == [False, True] and hole["axis"] == [0, 0, 1]


def test_rotation_and_translation_carry_through(tmp_path, plate):
    axis, by = (1, 2, 3), (500, -300, 120)
    found = geometry(write(tmp_path / "moved.step", moved(bracket(), axis, 40, by)))
    pick = lambda g: sorted((h["d_mm"], h["depth_mm"], h["form"], h["through"]) for h in g["holes"])  # noqa: E731
    assert pick(found) == pick(plate)
    n = [v / math.hypot(*axis) for v in axis]
    c, s = math.cos(math.radians(40)), math.sin(math.radians(40))
    for p in ((80, 30, 20), (65, 0, 10)):
        want = [p[i] * c + (n[(i + 1) % 3] * p[(i + 2) % 3] - n[(i + 2) % 3] * p[(i + 1) % 3]) * s
                + n[i] * sum(a * b for a, b in zip(n, p)) * (1 - c) + by[i] for i in range(3)]
        assert min(math.dist(want, h["ends_mm"][1]) for h in found["holes"]) < .001


def test_inch_step_reads_in_mm(tmp_path, plate):
    path = write(tmp_path / "inch.step", bracket(), "INCH")
    assert "INCH" in path.read_text()
    found = geometry(path)
    assert sorted(h["d_mm"] for h in found["holes"]) == [4, 6.6, 8, 10]
    assert only(found["holes"], d_mm=10)["ends_mm"] == [[20, 30, 0], [20, 30, 20]]


def assembly(path):
    """同一零件装两次（第二次绕 Z 转 90°）。"""
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec
    from OCP.STEPCAFControl import STEPCAFControl_Writer
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TopLoc import TopLoc_Location
    from OCP.XCAFDoc import XCAFDoc_DocumentTool

    from cadmcp.geom import require, step_io

    require()
    doc = step_io._new_doc()
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    part = tool.AddShape(cut(box(40, 20, 10), rod(5, 20, (10, 10, -5))), False)
    top = tool.AddShape(compound(), True)
    turn, shift = gp_Trsf(), gp_Trsf()
    turn.SetRotation(gp_Ax1(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), math.pi / 2)
    shift.SetTranslation(gp_Vec(100, 0, 0))
    for name, pose in (("A", gp_Trsf()), ("B", shift.Multiplied(turn))):
        TDataStd_Name.Set_s(tool.AddComponent(top, part, TopLoc_Location(pose)), TCollection_ExtendedString(name))
    tool.UpdateAssemblies()
    writer = STEPCAFControl_Writer()
    assert writer.Transfer(doc)
    writer.Write(str(path))
    return path


def test_assembly_solids_and_poses(tmp_path):
    found = geometry(assembly(tmp_path / "asm.step"))
    assert [s["path"].rpartition("/")[2] for s in sorted(found["solids"], key=lambda s: s["path"])] == ["A", "B"]
    b = next(s for s in found["solids"] if s["path"].endswith("B"))
    assert b["matrix"] == pytest.approx([0, -1, 0, 100, 1, 0, 0, 0, 0, 0, 1, 0], abs=1e-6)
    assert sorted(h["ends_mm"][1] for h in found["holes"]) == [[10, 10, 10], [90, 10, 10]]
    assert {h["solid"] for h in found["holes"]} == {s["id"] for s in found["solids"]}


# ---------------- 编号 ----------------
def test_ids_repeat_and_do_not_depend_on_face_order(tmp_path):
    path = write(tmp_path / "a.step", bracket())
    assert read(path) == read(path)
    blocks = [cut(box(20, 20, 10, (30 * i, 0, 0)), rod(5, 20, (30 * i + 10, 10, -5))) for i in range(3)]
    first = geometry(write(tmp_path / "b.step", compound(*blocks)))
    second = geometry(write(tmp_path / "c.step", compound(*blocks[::-1])))
    ids = lambda g: [r["id"].partition("@")[0] for k in surfaces.KINDS for r in g[k]]  # noqa: E731
    assert ids(first) == ids(second) and first["tag"] != second["tag"]


def test_old_reference_dies_with_the_file(tmp_path, plate):
    other = geometry(write(tmp_path / "new.step", cut(bracket(), rod(3, 30, (90, 50, -5)))))
    same = only(plate["holes"], d_mm=10)["id"]
    assert only(other["holes"], d_mm=10)["id"].partition("@")[0] == same.partition("@")[0]
    with pytest.raises(CadError, match="已失效"):
        surfaces._find(other, same)
    with pytest.raises(CadError, match="没有"):
        surfaces._find(plate, "HO-0000000000@" + plate["tag"])


def test_coincident_duplicates_are_ambiguous(tmp_path):
    part = cut(box(40, 20, 10), rod(5, 20, (10, 10, -5)))
    found = geometry(write(tmp_path / "dup.step", compound(part, moved(part))))
    assert [h["ambiguous"] for h in found["holes"]] == [2, 2] and found["holes"][0]["id"] == found["holes"][1]["id"]
    with pytest.raises(CadError, match="无法区分"):
        surfaces._find(found, found["holes"][0]["id"])


def test_symmetric_holes_are_named(tmp_path):
    corners = [rod(6, 20, (x, y, -5)) for x in (10, 90) for y in (10, 50)]
    found = geometry(write(tmp_path / "sym.step", cut(box(100, 60, 10), *corners, rod(8, 20, (50, 30, -5)))))
    hole = next(h for h in found["holes"] if h["d_mm"] == 6)
    assert len(surfaces.symmetric_with(found, hole)) == 3
    assert surfaces.symmetric_with(found, only(found["holes"], d_mm=8)) == []
    found = geometry(write(tmp_path / "odd.step", cut(box(100, 60, 10), *corners, rod(8, 20, (40, 25, -5)))))
    assert surfaces.symmetric_with(found, next(h for h in found["holes"] if h["d_mm"] == 6)) == []


# ---------------- 读不了 ----------------
def test_bad_files_are_not_reported_as_hole_free(tmp_path):
    path = write(tmp_path / "a.step", bracket())
    text = path.read_text()
    cases = {"junk": "not a step file", "cut": text[:len(text) // 3], "empty": text[:text.index("DATA;")] + "DATA;\nENDSEC;\nEND-ISO-10303-21;\n"}
    for name, content in cases.items():
        (bad := tmp_path / f"{name}.step").write_text(content)
        row = read(bad)
        assert row["read_status"] != "read" and row["reason"], name
        if "geometry" not in row["facts"]:
            with pytest.raises(CadError, match="没有读出产品几何"):
                surfaces.query(row, "holes")


def test_surface_only_model_is_partial(tmp_path):
    from OCP.TopAbs import TopAbs_FACE

    from cadmcp.geom.features import _explore

    row = read(write(tmp_path / "faces.step", compound(*_explore(bracket(), TopAbs_FACE)[:4])))
    assert row["read_status"] == "partial" and "没有实体" in row["reason"] and "不属于任何实体" in row["reason"]


def test_open_solid_is_partial(tmp_path):
    from OCP.BRep import BRep_Builder
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopoDS import TopoDS_Shell, TopoDS_Solid

    from cadmcp.geom.features import _explore

    shell, solid, builder = TopoDS_Shell(), TopoDS_Solid(), BRep_Builder()
    builder.MakeShell(shell)
    builder.MakeSolid(solid)
    for face in _explore(bracket(), TopAbs_FACE)[1:]:
        builder.Add(shell, face)
    builder.Add(solid, shell)
    row = read(write(tmp_path / "open.step", solid))
    assert row["read_status"] == "partial" and row["reason"], row


def test_without_kernel_geometry_is_unavailable(tmp_path, monkeypatch):
    path = write(tmp_path / "a.step", bracket())
    monkeypatch.setitem(sys.modules, "OCP", None)
    row = read(path)
    assert row["read_status"] == "partial" and "缺少 OCP" in row["reason"] and "geometry" not in row["facts"]
    with pytest.raises(CadError, match="没有读出产品几何"):
        surfaces.query(row, "holes")


# ---------------- 查询 ----------------
def test_query_filters_and_pages(tmp_path):
    tools = [rod(5 if (i + j) % 5 else 6, 30, (20 * i + 10, 20 * j + 10, -5)) for i in range(10) for j in range(10)]
    row = read(write(tmp_path / "grid.step", cut(box(200, 200, 10), compound(*tools))))
    page = surfaces.query(row, "holes")
    assert (page["total"], page["pages"], len(page["rows"])) == (100, 3, surfaces.PAGE)
    assert len(surfaces.query(row, "holes?page=3")["rows"]) == 20
    assert surfaces.query(row, "holes?d=6")["total"] == 20 and surfaces.query(row, "holes?d=5.5~7&through=yes")["total"] == 20
    assert surfaces.query(row, "holes?through=no")["total"] == 0
    near = surfaces.query(row, "holes?near=190,190,0")["rows"][0]
    assert near["ends_mm"][0][:2] == [190, 190]
    assert surfaces.query(row, "planes?dir=0,0,1")["total"] == 1 == surfaces.query(row, "planes?dir=0,0,-1&min_area=100")["total"]
    summary = surfaces.query(row, "")
    assert summary["counts"]["holes"] == 100 and [s["count"] for s in summary["hole_sizes"]] == [80, 20]
    assert surfaces.query(row, near["id"])["value"]["segments"]
    for bad in ("holes?d=x", "holes?color=1", "holes?dir=0,0,0", "holes?page=0"):
        with pytest.raises(CadError):
            surfaces.query(row, bad)


# ---------------- 布置引用 ----------------
SAID = dict(origin="assumed", basis="测试")


def layout(datum, targets=(), offset=(0.0, 0.0)):
    return Layout.model_validate(dict(
        assembly=dict(name="A", part_no="A-1", title="A"),
        ground=dict(port="S.base", origin_mm=[0.0] * 3, rotate_deg=[0.0] * 3, **SAID),
        products=[dict(id="P", file="F1", datums=[dict(id="D", **datum, **SAID)], **SAID)],
        placements=[dict(station="ST1", product="P", datum="D", on="S.top", offset_mm=list(offset), clock_deg=0.0, **SAID)],
        targets=[dict(id=f"T{i}", action="S.push", product="P", station="ST1", tolerance_mm=.1, state="home", **t, **SAID)
                 for i, t in enumerate(targets)]))


def resolve(found, *args, **kw):
    out = Findings()
    row = dict(id="F1", format="step", reason="", facts={} if found is None else {"geometry": found})
    solved, datums = surfaces.resolve(out, layout(*args, **kw), {"files": [row]})
    return solved, datums, out


def codes(out, level=None):
    return [f["code"] for f in out if level in (None, f["level"])]


@pytest.fixture
def refs(plate):
    bottom = only(plate["planes"], normal=[0, 0, -1])
    return dict(face=bottom["id"], hole=only(plate["holes"], d_mm=10)["id"], x_to=only(plate["holes"], d_mm=6.6)["id"])


def test_datum_is_computed_from_references(plate, refs):
    solved, rows, out = resolve(plate, refs)
    d = solved.products[0].datums[0]
    assert (d.origin_mm, d.normal, d.x_dir) == ([20, 30, 0], [0, 0, -1], [1, 0, 0]) and rows[0]["x_from"] == refs["x_to"]
    assert "product_geometry_unverified" not in codes(out) and not codes(out, "error")
    solved, _, out = resolve(plate, refs | dict(origin_mm=[20.0, 30.0, 0.0], normal=[0.0, 0.0, -1.0], x_dir=[1.0, 0.0, 0.0]))
    assert solved and not codes(out, "error")


@pytest.mark.parametrize("given", [dict(origin_mm=[20.5, 30.0, 0.0]), dict(normal=[0.0, 0.0, 1.0]), dict(x_dir=[0.0, 1.0, 0.0])])
def test_values_that_disagree_with_geometry_are_errors(plate, refs, given):
    solved, _, out = resolve(plate, refs | given)
    assert solved is None and codes(out, "error") == ["product_geometry_ref"]
    assert "按产品几何应为" in next(f["message"] for f in out if f["level"] == "error")


def test_face_only_hole_only_and_defaults(plate, refs):
    solved, _, out = resolve(plate, dict(face=refs["face"], origin_mm=[5.0, 5.0, 0.0]))
    assert solved.products[0].datums[0].origin_mm == [5, 5, 0] and "datum_x_default" in codes(out, "warning")
    assert resolve(plate, dict(face=refs["face"], origin_mm=[5.0, 5.0, 1.0]))[0] is None
    assert resolve(plate, dict(hole=refs["hole"]))[0] is None  # 通孔分不出哪一端
    solved, _, _ = resolve(plate, dict(hole=refs["hole"], normal=[0.0, 0.0, -1.0]))
    assert solved.products[0].datums[0].origin_mm == [20, 30, 0]
    blind = only(plate["holes"], d_mm=8)["id"]
    assert resolve(plate, dict(hole=blind))[0].products[0].datums[0].origin_mm == [80, 30, 20]
    assert resolve(plate, dict(hole=blind, normal=[0.0, 0.0, -1.0]))[0] is None  # 孔底一侧
    side = only(plate["holes"], d_mm=4)["id"]
    assert resolve(plate, dict(face=refs["face"], hole=side))[0] is None  # 孔不垂直于面


def test_unreferenced_values_still_work_but_are_flagged(plate):
    numbers = dict(origin_mm=[1.0, 2.0, 3.0], normal=[0.0, 0.0, -1.0], x_dir=[1.0, 0.0, 0.0])
    solved, rows, out = resolve(plate, numbers, [dict(point_mm=[1.0, 1.0, 20.0], direction=[0.0, 0.0, 1.0])])
    assert solved.products[0].datums[0].origin_mm == [1, 2, 3] and rows[0]["x_from"] == "unverified"
    flagged = next(f for f in out if f["code"] == "product_geometry_unverified")
    assert flagged["level"] == "pending" and "基准 D、目标 T0未与产品几何核对" in flagged["message"]
    from cadmcp.design import confirm

    assert [r["code"] for r in confirm.required(out) if r["kind"] == "confirm"] == ["product_geometry_unverified"]


def test_missing_and_stale_geometry_block_references(plate, refs):
    solved, _, out = resolve(None, refs)
    assert solved is None and "没有读出面和孔" in out[0]["message"]
    solved, _, out = resolve(plate, {k: v.partition("@")[0] + "@00000000" for k, v in refs.items()})
    assert solved is None and "已失效" in out[0]["message"]


def test_layout_rejects_incomplete_values(refs):
    for datum in (dict(origin_mm=[0.0] * 3), dict(x_to=refs["x_to"]), dict(face=refs["hole"])):
        with pytest.raises(ValueError):
            layout(datum)
    for target in (dict(), dict(feature=refs["face"], pin_d_mm=5.0)):
        with pytest.raises(ValueError):
            layout(refs, [target])


def test_support_point_over_a_hole_is_unresolved(plate, refs):
    face = dict(face=refs["face"], origin_mm=[5.0, 5.0, 0.0], x_dir=[1.0, 0.0, 0.0])
    assert "support_off_face" not in codes(resolve(plate, face)[2])
    # 底面朝下贴在接口上：接口系 Y 与产品 Y 反向，偏移 (-15, 25) 使接口原点正对 D10 孔
    hits = [o for o in ((-15.0, 25.0), (-15.0, -25.0)) if "support_off_face" in codes(resolve(plate, face, offset=o)[2], "pending")]
    assert hits


def test_targets_on_face_and_pin_in_hole(plate, refs):
    top = max((p for p in plate["planes"] if p["normal"] == [0, 0, 1]), key=lambda p: p["area_mm2"])["id"]
    solved, _, out = resolve(plate, refs, [dict(feature=top, point_mm=[5.0, 5.0, 20.0])])
    assert solved.targets[0].direction == [0, 0, 1] and not codes(out, "error")
    for bad in ([20.0, 30.0, 20.0], [200.0, 5.0, 20.0], [5.0, 5.0, 19.0]):  # 孔里、轮廓外、不在面上
        assert resolve(plate, refs, [dict(feature=top, point_mm=bad)])[0] is None
    pin = dict(feature=refs["hole"], direction=[0.0, 0.0, -1.0])
    solved, _, out = resolve(plate, refs, [pin | dict(pin_d_mm=9.98)])
    assert solved.targets[0].point_mm == [20, 30, 0]
    assert "名义间隙 0.02 mm" in next(f["message"] for f in out if f["code"] == "locator_fit_unresolved")
    assert resolve(plate, refs, [pin | dict(pin_d_mm=10.0)])[0] is None
    assert resolve(plate, refs, [pin | dict(point_mm=[20.1, 30.0, 5.0])])[0] is None  # 偏离轴线
    assert resolve(plate, refs, [pin | dict(direction=[0.0, 1.0, 0.0])])[0] is None


# ---------------- 主流程 ----------------
def test_project_tools_query_and_verify(svc, tmp_path):
    from cadmcp.gateway import design, server

    server.init(svc)
    folder = svc.policy.workspace_root
    folder.mkdir(parents=True, exist_ok=True)
    path = write(folder / "p.step", bracket())
    begun = design.cad_project_begin("Geo", [design.InputRef(path=str(path))])
    facts = begun["files"][0]["facts"]["geometry"]
    assert facts["counts"]["holes"] == 4 and "loops" not in str(facts)
    whole = design.cad_project_get("Geo", "inputs")["value"]["files"][0]
    assert "holes" not in whole["facts"]["geometry"] and not any(k.startswith("HO-") for k in whole["anchors"])
    rows = design.cad_project_get("Geo", "inputs/F1/holes?d=10")["value"]["rows"]
    assert design.cad_project_get("Geo", f"inputs/F1/{rows[0]['id']}")["value"]["value"]["d_mm"] == 10
    assert design.cad_project_get("Geo", "inputs/F1")["value"]["counts"] == facts["counts"]
    with pytest.raises(CadError):
        design.cad_project_get("Geo", "inputs/F1/2")


def submit(design, project, datum, **target):
    """最小项目：一个四柱支架托着产品。返回 cad_project_check 的结果。"""
    said = dict(origin="calculated", anchor="F1#solids", basis="虚构算例 1+1")
    value = lambda v: dict(value=v, **said)  # noqa: E731
    support = dict(passage_width_mm=60.0, passage_height_mm=50.0, plate_length_mm=120.0, plate_width_mm=80.0, load_N=50.0,
                   safety_factor=2.0, max_deflection_mm=.1, screw="M6", load_is_static=True, lateral_load_N=0.0)
    objects = dict(
        requirements=dict(processes=[dict(id="op1", action="放产品", input_state="散件", output_state="放好",
                                          functions=["support"], anchors=["F1#solids"])]),
        stations=dict(stations=[dict(id="ST1", processes=[dict(id="op1", time=dict(value=5.0, unit="s", **said))])]),
        concept=dict(instances=[dict(id="S", template="module/four-post-support", reason="托住产品",
                                     serves=[dict(process="op1", function="support")],
                                     inputs={k: value(v) for k, v in support.items()})]),
        layout=dict(assembly=dict(name="Geo_Asm", part_no="GEO-1", title="总装"),
                    ground=dict(port="S.base_face", origin_mm=[0.0] * 3, rotate_deg=[0.0] * 3, **said),
                    products=[dict(id="P", file="F1", datums=[dict(id="D", **(said | datum))], **said)],
                    placements=[dict(station="ST1", product="P", datum="D", on="S.top_face", offset_mm=[0.0, 0.0],
                                     clock_deg=0.0, **said)],
                    targets=[dict(id="T", action="S.support", product="P", station="ST1", tolerance_mm=.01, state="home",
                                  **target, **said)]))
    for kind, item in objects.items():
        old = design.cad_project_get(project)["objects"].get(kind)
        design.cad_project_put(project, kind, item, old and old["digest"])
    return design.cad_project_check(project)


def test_project_check_uses_verified_datum(svc, tmp_path):
    from cadmcp.gateway import design, server

    server.init(svc)
    folder = svc.policy.workspace_root
    folder.mkdir(parents=True, exist_ok=True)
    path = write(folder / "p.step", bracket())
    design.cad_project_begin("Geo", [design.InputRef(path=str(path))])
    found = read(path)["facts"]["geometry"]
    bottom = only(found["planes"], normal=[0, 0, -1])["id"]
    x_to = only(found["holes"], d_mm=6.6)["id"]
    spot = [35.0, 10.0, 0.0]
    face = dict(face=bottom, origin_mm=spot, x_to=x_to)
    target = dict(feature=bottom, point_mm=spot)
    good = submit(design, "Geo", face, **target)
    assert "product_geometry_unverified" not in codes(good["findings"]) and "target_offset" not in codes(good["findings"])
    assert good["machine"]["assembly_ready"], good["machine"]
    assert good["machine"]["datums"][0]["face"] == bottom and good["machine"]["datums"][0]["normal"] == [0, 0, -1]
    wrong = submit(design, "Geo", face | dict(normal=[0.0, 0.0, 1.0]), **target)
    assert "product_geometry_ref" in codes(wrong["findings"], "error") and not wrong["machine"]["assembly_ready"]
    plain = submit(design, "Geo", dict(origin_mm=spot, normal=[0.0, 0.0, -1.0], x_dir=[1.0, 0.0, 0.0]),
                   point_mm=spot, direction=[0.0, 0.0, -1.0])
    assert plain["machine"]["assembly_ready"] and "product_geometry_unverified" in codes(plain["findings"], "pending")
    asked = design.cad_project_get("Geo")["to_confirm"]["items"]
    assert any(r["code"] == "product_geometry_unverified" for r in asked)
    # 产品文件换了：重新读取后旧编号失效
    write(path, cut(bracket(), rod(3, 30, (90, 50, -5))))
    assert "stale" in codes(design.cad_project_check("Geo")["findings"], "error")
    design.cad_project_begin("Geo", [design.InputRef(path=str(path))])
    again = submit(design, "Geo", face, **target)
    assert any("已失效" in f["message"] for f in again["findings"])


def test_kernel_failure_is_partial_not_hole_free(tmp_path, monkeypatch):
    from OCP.Standard import Standard_Failure

    from cadmcp.geom import features

    def fail(_):
        raise Standard_Failure("boom")

    monkeypatch.setattr(features, "_solid", fail)
    row = read(write(tmp_path / "a.step", bracket()))
    assert row["read_status"] == "partial" and "识别" in row["reason"] and "geometry" not in row["facts"]
    assert row["facts"]["solids"] == 1  # 包络等照常给出


@pytest.mark.parametrize("module, solids", [("Bnd", False), ("STEPCAFControl", False), ("BRepClass3d", True), ("Standard", True)])
def test_missing_kernel_submodule_is_partial(tmp_path, monkeypatch, module, solids):
    path = write(tmp_path / "a.step", bracket())
    monkeypatch.setitem(sys.modules, f"OCP.{module}", None)
    row = read(path)
    assert row["read_status"] == "partial" and f"缺少 OCP（OCP.{module}）" in row["reason"]
    assert "geometry" not in row["facts"] and row["facts"]["products"] and ("solids" in row["facts"]) is solids


def test_missing_messenger_module_is_partial(tmp_path, monkeypatch):
    from cadmcp import geom

    path = write(tmp_path / "a.step", bracket())
    monkeypatch.setattr(geom, "_silenced", False)  # 首次使用内核时才导入 OCP.Message
    monkeypatch.setitem(sys.modules, "OCP.Message", None)
    assert read(path)["read_status"] == "partial"
