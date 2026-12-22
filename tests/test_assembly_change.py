import asyncio
import hashlib

import pytest
from pydantic import ValidationError

from cadmcp.assembly_change import AssemblyChange
from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import identity, rotate_xyz, translate
from cadmcp.learn.assembly_change import compare
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_pair import _bounds, _mounted
from test_guide_travel import box


def test_route():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    route = plan_workflow([], Library.default(), activities=["assembly-change"])
    assert "part-comparison#装配变更逐体核对" in route["topics"]
    assert route["activities"]["suggested_tools"] == ["cad_compare_assembly_change"]
    route = plan_workflow([], Library.default(), activities=["axial-restraint"])
    assert "motion#轴向保持与接触变化" in route["topics"]
    assert route["activities"]["suggested_tools"] == ["cad_check_axial_restraint"]


@pytest.fixture
def scene(svc, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Revision")
    files = []

    def make(*rows):
        bodies, members = {}, {}
        for key, shape, path, body, pose in rows:
            bodies[key] = _mounted(shape, pose[:3])
            members[key] = dict(path=path, body=body, configuration="A", source="dir/Plate",
                                pose=pose[:3], bounds_mm=_bounds(bodies[key]))
        _, data = _roundtrip(bodies)
        path = svc._session().work/f"scene{len(files)}.step"
        files.append(path)
        path.write_bytes(data)
        return dict(scene=dict(file=str(path), sha256=hashlib.sha256(data).hexdigest()), members=members), data

    return make


def _request(before, after, **kw):
    return AssemblyChange(basis="test", before=before, after=after, **kw)


@pytest.mark.parametrize(("offset", "status"), [(0., "separated"), (.5, "contact"), (.6, "interference")])
def test_infer_translated_bore_and_compare_installed_shank(scene, offset, status):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.step_access import _cylinder

    pose = rotate_xyz(0, 90, 0)
    pose[0][3] = 20.
    base = box(0, 0, 0, 10, 8, 2)
    cutter = _cylinder((4, 4, 0), (0, 0, 1), 2., -1, 5)
    cut = _solid(BRepAlgoAPI_Cut(box(0, 0, 1, 10, 8, 2), cutter).Shape())
    rod = _cylinder((4+offset, 4, 0), (0, 0, 1), 1.5, -2, 5)
    before, raw = scene(("plate", base, "Top/B", "base", pose), ("rod", rod, "Top/A", "stem", pose))
    after, out = scene(("pin", rod, "Top/A", "stem", pose), ("mount", cut, "Top/B", "base", pose))
    req = _request(before, after, diagnose_bores=True)
    result = compare(req, raw, out)
    assert result["issues"] == {"unexpected_geometry": 1} and not result["matched"]
    row, = result["members"]
    diag = row["bore_diagnosis"]
    assert diag["status"] == "replayed" and not diag["fit_verified"] and not diag["thread_verified"]
    assert diag["local_shift_mm"] == pytest.approx([0., 0., 1.])
    hole, = diag["holes"]
    assert hole["installed_ends_mm"][0] == pytest.approx([21., 4., -4.])
    assert hole["installed_ends_mm"][1] == pytest.approx([23., 4., -4.])
    candidate, = hole["candidates"]
    assert candidate["member"] == "pin" and candidate["status"] == status and candidate["full_span"]
    assert candidate["nominal_radial_mm"] == pytest.approx(.5-offset)
    assert "bore_diagnosis" not in compare(_request(before, after), raw, out)["members"][0]


def test_diagnosis_never_explains_partial_evidence(scene):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.step_access import _cylinder

    base = box(0, 0, 0, 10, 8, 2)
    cylinder = _cylinder((3, 3, 0), (0, 0, 1), 1., -1, 4)
    changed = _solid(BRepAlgoAPI_Cut(base, cylinder).Shape())
    mixed = _solid(BRepAlgoAPI_Cut(changed, box(7, 3, -1, 1, 1, 4)).Shape())
    before, raw = scene(("a", base, "part", "solid", identity()))
    for body, source in ((mixed, "dir/Plate"), (changed, "unrelated/Plate")):
        after, out = scene(("b", body, "part", "solid", identity()))
        after["members"]["b"]["source"] = source
        result = compare(_request(before, after, diagnose_bores=True), raw, out)
        diag = result["members"][0]["bore_diagnosis"]
        assert not result["matched"] and diag["status"] == "unresolved" and "holes" not in diag


def test_axial_endpoints_and_crossing_midway(scene):
    from cadmcp.axial_restraint import AxialRestraint
    from cadmcp.learn.axial_restraint import inspect

    block = box(0, 0, 0, 1, 1, 1)
    assembly, raw = scene(("pin", block, "A", "pin", identity()),
                          ("left", block, "B", "base", translate(-1, 0, 0)),
                          ("right", block, "C", "base", translate(2, 0, 0)),
                          ("far", block, "D", "base", translate(0, 10, 0)))
    probe = dict(moving="pin", axis="X", offsets_mm=[-.1, .1, 1, 4])
    req = AxialRestraint(basis="fixture", assembly=assembly, probes=[probe])
    result = asyncio.run(server.mcp.call_tool("cad_check_axial_restraint", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert result["ok"] and not result["restraint_verified"] and not result["production_release"]
    row, = result["probes"]
    assert row["nominal_offsets_mm"] == [.1, 1.]
    blocked, free, seated, cross = row["trials"]
    assert blocked["blocked_by"] == ["left"] and free["lost_contact"] == ["left"]
    assert seated["gained_contact"] == ["right"] and seated["separated_by_bounds"] == 1
    assert cross["neighbors"]["right"]["end"]["state"] == "separated"
    assert cross["neighbors"]["right"]["path"]["at"] == "sweep" and cross["blocked_by"] == ["right"]
    with pytest.raises(ValueError, match="digest"):
        inspect(req, raw+b" ")
    for invalid in (dict(probe, moving="absent"), dict(probe, offsets_mm=[0.]),
                    dict(probe, offsets_mm=[1., 1.])):
        with pytest.raises(ValidationError):
            AxialRestraint(basis="fixture", assembly=assembly, probes=[invalid])


def test_reordered_and_relabelled_members_with_internal_translation(scene):
    a, b, pose = box(0, 0, 0, 2, 3, 4), box(5, 0, 0, 1, 2, 3), identity()
    before, raw = scene(("a", a, "Top/Latch", "stem", pose), ("b", b, "Top/Latch", "cap", pose))
    after, out = scene(("u", b, "Top/Latch", "cap", pose), ("v", a, "Top/Latch", "stem", pose))
    result = compare(_request(before, after), raw, out)
    assert result["matched"] and result["unchanged"] == 2 and not result["members"]
    shifted = box(5.02, 0, 0, 1, 2, 3)
    after, out = scene(("u", shifted, "Top/Latch", "cap", pose), ("v", a, "Top/Latch", "stem", pose))
    result = compare(_request(before, after), raw, out)
    row, = result["members"]
    assert not result["matched"] and row["local_shift_mm"] == pytest.approx([.02, 0., 0.])
    assert row["body"] == "cap" and row["before"] == "b" and row["after"] == "u"
    assert "local_body_translation" in row["issues"] and "translated" not in row["changes"]
    after["members"]["u"]["pose"] = translate(.02, 0, 0)[:3]
    with pytest.raises(ValidationError, match="share"):
        _request(before, after)


@pytest.mark.parametrize("mirrored", [False, True])
def test_pose_independent_of_shape(scene, mirrored):
    a = box(2, 1, 0, 3, 4, 5)
    pose = rotate_xyz(0, 0, 90)
    if mirrored:
        pose[0][1] = 1
    pose[0][3] = 12.
    before, raw = scene(("a", a, "Root/a", "plate", identity()))
    after, out = scene(("b", a, "Root/a", "plate", pose))
    result = compare(_request(before, after), raw, out)
    assert result["issues"] == {"unexpected_pose": 1}
    assert result["changes"] == {"translated": 1, ("mirrored" if mirrored else "rotated"): 1}
    assert result["members"][0]["geometry"] is None
    req = _request(before, after, targets={"a": dict(pose=pose[:3])})
    result = asyncio.run(server.mcp.call_tool("cad_compare_assembly_change", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert result["ok"] and result["matched"] and not result["production_release"]
    assert not result["native_verified"] and not result["mates_verified"]


def test_registration_and_configuration(scene):
    a = box(0, 0, 0, 3, 2, 1)
    before, raw = scene(("A", a, "top/A", "plate", identity()), ("B", a, "top/B", "plate", translate(8, 0, 0)))
    after, out = scene(("A", a, "top/A", "plate", identity()), ("B", a, "spare/B", "plate", translate(8, 0, 0)))
    after["members"]["A"].update(configuration="B", source="other/Plate")
    req = _request(before, after)
    result = compare(req, raw, out)
    assert result["issues"] == {"source_changed": 1, "configuration_changed": 1, "added": 1, "missing": 1}
    assert not result["matched"] and result["compared"] == 1
    with pytest.raises(ValueError, match="digest"):
        compare(req, raw, out+b" ")
    with pytest.raises(ValidationError, match="original"):
        _request(before, after, targets={"gone": {}})
    after["members"]["B"]["bounds_mm"] = after["members"]["A"]["bounds_mm"]
    with pytest.raises(ValueError, match="uniquely"):
        compare(_request(before, after), raw, out)
    after["members"]["B"]["path"] = "TOP/a"
    with pytest.raises(ValidationError, match="duplicate"):
        _request(before, after)
    after["members"]["B"]["path"] = "other"
    after["members"]["B"]["pose"][0][0] = 1.01
    with pytest.raises(ValidationError, match="orthogonal"):
        _request(before, after)


def test_failed_measurement_preserves_other_evidence_and_blocks_match(scene, monkeypatch):
    from cadmcp.learn import assembly_change

    a = box(0, 0, 0, 3, 2, 1)
    before, raw = scene(("A", a, "top/A", "plate", identity()), ("B", a, "top/B", "plate", translate(8, 0, 0)))
    after, out = scene(("B", a, "top/B", "plate", translate(10, 0, 0)), ("A", a, "top/A", "plate", identity()))
    original = assembly_change._geometry

    def fail_one(old, *args):
        if old["before"] == "A":
            raise ValueError("inconsistent STEP intersection and differences")
        return original(old, *args)

    monkeypatch.setattr(assembly_change, "_geometry", fail_one)
    result = compare(_request(before, after), raw, out)
    assert not result["matched"] and result["compared"] == 1 and result["unchanged"] == 0
    assert result["issues"] == {"comparison_failed": 1, "unexpected_pose": 1}
    failed, moved = result["members"]
    assert failed["before"] == "A" and "inconsistent" in failed["reason"]
    assert moved["origin_delta_mm"] == [2., 0., 0.]


def test_assembly_resize_separates_the_blank_and_local_cut(scene):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.channel_export import _solid
    from test_span_resize import span

    before, raw = scene(("a", box(0, 0, 0, 10, 4, 2), "plate", "main", identity()))
    wider = _solid(BRepAlgoAPI_Cut(box(0, 0, 0, 12, 4, 2), box(9, 1, -1, 1, 2, 4)).Shape())
    after, out = scene(("b", wider, "plate", "main", translate(3, 0, 0)))
    target = dict(pose=translate(3, 0, 0)[:3], resizes=[span()],
                  edits=[dict(name="slot", operation="remove",
                              tool=dict(shape="box", lower_mm=[9, 1, -1], upper_mm=[10, 3, 3]))])
    result = compare(_request(before, after, targets={"a": target}), raw, out)
    row, = result["members"]
    assert result["matched"] and row["change_reference"] == "resized_blank"
    assert row["resize_delta_mm3"] == pytest.approx(16.)
    assert row["geometry"]["removed"]["volume_mm3"] == pytest.approx(4.)
    assert row["total_volume_delta_mm3"] == pytest.approx(12.)
    assert [op["name"] for op in row["replay"]] == ["Width", "slot"]


def test_member_edits_are_local_and_wrong_hole_is_detected(scene):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.channel_export import _solid

    a = box(0, 0, 0, 10, 4, 2)
    pose = rotate_xyz(0, 0, 90)
    pose[1][3] = 20.
    before, raw = scene(("a", a, "root/plate", "main", pose))
    target = dict(edits=[dict(name="slot", operation="remove",
                              tool=dict(shape="box", lower_mm=[2, 1, -1], upper_mm=[3, 3, 3]))])
    for x in (2, 7):
        revised = _solid(BRepAlgoAPI_Cut(a, box(x, 1, -1, 1, 2, 4)).Shape())
        after, out = scene(("b", revised, "root/plate", "main", pose))
        result = compare(_request(before, after, targets={"a": target}), raw, out)
        row, = result["members"]
        assert result["matched"] == (x == 2)
        assert row["geometry"]["removed"]["volume_mm3"] == pytest.approx(4.)
        if x == 7:
            assert row["residual"]["volume_delta_mm3"] == pytest.approx(0.)
            assert row["residual"]["added"]["volume_mm3"] == pytest.approx(4.)
            assert row["residual"]["removed"]["volume_mm3"] == pytest.approx(4.)
            assert row["issues"] == ["unexpected_geometry"]
