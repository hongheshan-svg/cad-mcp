"""Changes to a local module must not be hidden by project or occurrence reuse."""
import copy
import hashlib
import json

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import station_input
from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, translate
from cadmcp.learn.assembly_learning import AssemblyLearning, LayoutCapture, plan_assembly_learning


def capture(source, **kwargs):
    return LayoutCapture(source=source, structure="tree.json", structure_sha256="0"*64,
                         assembly_sha256="a"*64, configuration="run", datum="base", **kwargs)


def tree(**members):
    native = [dict(path=[], definition="root.SLDASM|run")]
    locations = []
    for name, matrix in {"base": identity(), **members}.items():
        row = dict(path=name.split("/"), definition="part.SLDPRT|std")
        native.append(row)
        locations.append(dict(row, matrix_mm=matrix))
    return dict(ok=True, file="root.SLDASM", configuration="run", suppressed=[], native=native,
                locations=locations, native_sha256={"root.SLDASM": "a"*64, "part.SLDPRT": "b"*64})


def compare(before, after, previous=None, current=None):
    q = AssemblyLearning(completed=[previous or capture("a")], candidates=[current or capture("b")])
    return plan_assembly_learning(q, lambda c: before if c.source == "a" else after)


def screened(before, after, distance=1, **options):
    q = AssemblyLearning(completed=[capture("a", **options)], candidates=[capture("b", **options)],
                         screen_distance_mm=distance)
    report = plan_assembly_learning(q, lambda c: before if c.source == "a" else after)
    return report, report["captures"][0]["changes"]["neighbors"]


def module(x):
    snapshot = tree(arm=translate(x, 0, 0), tip=translate(x+2, 0, 0), wall=translate(10, 0, 0))
    snapshot["part_bounds_mm"] = {}
    for r in snapshot["locations"]:
        t = r["matrix_mm"][0][3]
        snapshot["part_bounds_mm"][r["path"][0]] = [[t, 0, 0, t+1, 1, 1]]
    return snapshot


def test_local_pose_reuse_does_not_hide_external_neighbor_changes():
    before, after = module(2), module(6)
    report, n = screened(before, after, relative_to={"tip": "arm"})
    assert "pose/tip" not in study(report)
    assert n["unchanged_pairs"] == 1 and n["current_pairs"] == n["previous_pairs"] == 2
    assert n["review_pairs"] == [
        dict(roles=["arm", "base"], reasons=["only_previous_screen", "relative_pose"],
             before_box_gap_mm=1, after_box_gap_mm=None),
        dict(roles=["tip", "wall"], reasons=["only_current_screen", "relative_pose"],
             before_box_gap_mm=None, after_box_gap_mm=1)]
    assert not n["clearance_verified"] and not n["motion_verified"]
    assert screened(before, after, 0)[1]["review_pairs"] == []


def test_screen_tracks_multibody_gaps_and_relative_rotation():
    a = module(6)
    a["part_bounds_mm"]["tip"].append([9, 0, 0, 10, 1, 1])
    b = copy.deepcopy(a)
    b["locations"][-1]["matrix_mm"] = matmul(translate(10, 0, 0), rotate_xyz(0, 0, 90))
    pair, = screened(a, b, 0)[1]["review_pairs"]
    assert pair["roles"] == ["tip", "wall"] and pair["reasons"] == ["relative_pose"]
    assert pair["before_box_gap_mm"] == pair["after_box_gap_mm"] == 0
    b["part_bounds_mm"]["tip"].pop()
    assert "member_definition" in screened(a, b, 0)[1]["review_pairs"][0]["reasons"]


@pytest.mark.parametrize("invalid", [[], [[0, 0, 0, 0, 1, 1]], [[0, 0, 0, 1, True, 1]],
                                     [[0, 0, 0, 1, float("inf"), 1]], None])
def test_neighbor_screen_requires_valid_complete_bounds(invalid):
    b = module(2)
    if invalid is None:
        b["part_bounds_mm"].pop("tip")
    else:
        b["part_bounds_mm"]["tip"] = invalid
    with pytest.raises(ValueError, match="bounds"):
        screened(module(2), b)
    assert not study(compare(module(2), b))


def test_neighbor_exports_recheck_both_poses_load_once_and_refuse_wrong_binding(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    path = tmp_path / "cube.step"
    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(1., 1., 1.).Solid(), STEPControl_AsIs)
    writer.Write(str(path))
    ref = dict(native="part.SLDPRT", native_sha256="b"*64, configuration="std",
               step=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    q = AssemblyLearning(completed=[capture("a")], candidates=[capture("b")],
                         screen_distance_mm=0, neighbor_exports=[ref])
    loads = []

    def load(source):
        loads.append(source.sha256)
        return path.read_bytes()

    def run(b):
        result = plan_assembly_learning(q, lambda c: module(5) if c.source == "a" else b, load_part=load)
        n = changes(result)["neighbors"]
        assert not n["clearance_verified"] and not n["motion_verified"]
        row, = n["review_pairs"]
        assert row["before_box_gap_mm"] is None and row["roles"] == ["tip", "wall"]
        return row["static_solids"]

    pair = run(module(7))
    assert loads == [ref["sha256"]]
    assert pair["before"]["distance_mm"] == pytest.approx(2)
    assert pair["after"]["status"] == "near_zero"
    overlap = run(module(7.25))["after"]
    assert overlap["status"] == "overlap" and overlap["largest_body_overlap_mm3"] == pytest.approx(.25)
    from cadmcp.learn import step_pair

    def conflicting(a, b):
        raise step_pair.ConflictingZero({"point_mm": [10.1, .5, .5]})

    with monkeypatch.context() as patch:
        patch.setattr(step_pair, "_common", conflicting)
        conflict = run(module(7.25))["after"]
        assert conflict["status"] == "conflicting_zero" and conflict["largest_body_overlap_mm3"] is None
        assert conflict["conflicts"][0]["body_indices"] == [1, 1]
    bad = module(7)
    bad["part_bounds_mm"]["tip"][0][0] += .1
    with pytest.raises(ValueError, match="bounds"):
        run(bad)
    q.neighbor_exports[0].configuration = "another"
    with pytest.raises(ValueError, match="unmatched export"):
        run(module(7))


def test_neighbor_export_requires_baseline_and_distance():
    q = AssemblyLearning(candidates=[capture("b")], screen_distance_mm=1)
    with pytest.raises(ValueError, match="one completed"):
        plan_assembly_learning(q, lambda c: module(7))


def changes(result):
    return result["captures"][0]["changes"]


def study(result):
    return {item["item"] for item in result["items"] if item["action"] == "study"}


def test_rigid_module_changed_world_frame_and_renamed_member():
    first, last = translate(1, 0, 0), translate(4, 0, 0)
    shift = matmul(translate(10, 10, 0), rotate_xyz(0, 0, 90))
    world = matmul(translate(1, 0, 2), rotate_xyz(0, 70, 0))
    before = tree(arm=first, tip=last)
    after = tree(base=world, arm=matmul(world, matmul(shift, first)),
                 head=matmul(world, matmul(shift, last)))
    roles = {"head": "tip"}
    report = compare(before, after, current=capture("b", roles=roles))
    group, = changes(report)["grouping_proposals"]
    assert group["members"] == ["arm", "tip"] and not group["mechanical_link_verified"]
    assert group["max_origin_residual_mm"] < 1e-8 and group["max_rotation_residual_deg"] < 1e-8
    assert group["previous_relative_to"] == {"tip": "arm"}
    assert group["current_relative_to"] == {"head": "arm"}
    local = compare(before, after, capture("a", relative_to={"tip": "arm"}),
                    capture("b", roles=roles, relative_to={"head": "arm"}))
    assert study(local) == {"pose/arm", "layout"}
    assert not local["motion_authorized"] and not local["geometry_verified"]
    assert local["design_checks_required"] and not local["production_release"]


def test_translation_does_not_hide_rotation():
    before = tree(a=identity(), b=translate(2, 0, 0), joint=translate(4, 0, 0))
    after = tree(a=translate(1, 0, 0), b=translate(3, 0, 0),
                 joint=matmul(translate(5, 0, 0), rotate_xyz(0, 0, 89)))
    report = compare(before, after)
    group, = changes(report)["grouping_proposals"]
    assert group["members"] == ["a", "b"]
    assert group["same_translation_different_rotation"] == ["joint"]
    assert changes(report)["changed"][-1]["rotation_deg"] == pytest.approx(89)
    assert "pose/joint" in study(report)


def test_count_and_topology_survive_identical_observations():
    before = tree(x=identity())
    after = tree(x=identity(), y=identity())
    assert study(compare(before, after)) == {"layout"}
    assert changes(compare(after, before))["removed"] == ["y"]
    nested = tree(x=identity(), **{"x/y": identity()})
    for snap in (after, nested):
        snap["native"][2]["definition"] = snap["locations"][1]["definition"] = "module.SLDASM|std"
        snap["native_sha256"]["module.SLDASM"] = "c"*64
    with pytest.raises(ValueError, match="unresolved"):
        compare(after, nested)
    after["native"].append(dict(path=["x", "z"], definition="part.SLDPRT|std"))
    after["locations"].append(dict(after["native"][-1], matrix_mm=identity()))
    nested["native"].append(after["native"][-1])
    nested["locations"].append(after["locations"][-1])
    diff = compare(after, nested, current=capture("b", roles={"x/y": "y"}))
    assert study(diff) == {"layout"}
    assert changes(diff)["changed"] == [dict(role="y", fields=["assembly_parent"])]


def test_configuration_and_reference_changes():
    before = tree(arm=identity(), tip=translate(4, 0, 0))
    after = copy.deepcopy(before)
    after["native"][2]["definition"] = after["locations"][1]["definition"] = "part.SLDPRT|other"
    report = compare(before, after, *(capture(k, relative_to={"tip": "arm"}) for k in ("a", "b")))
    assert study(report) == {"file/arm", "pose/arm", "pose/tip", "layout"}
    assert changes(report)["changed"][-1]["fields"] == ["datum_definition"]
    after = copy.deepcopy(before)
    after["configuration"] = "other"
    after["native"][0]["definition"] = "root.SLDASM|other"
    current = capture("b").model_copy(update={"configuration": "other"})
    report = compare(before, after, current=current)
    assert study(report) == {"layout"} and changes(report)["configuration_changed"]


@pytest.mark.parametrize("kwargs", [
    dict(relative_to={"x": "y", "y": "x"}), dict(relative_to={"base": "y"}),
    dict(relative_to={"x": "absent"}), dict(roles={"x": "y"}), dict(roles={"fake": "x"}),
])
def test_invalid_registration(kwargs):
    a = tree(x=identity(), y=identity())
    with pytest.raises(ValueError):
        compare(a, a, current=capture("b", **kwargs))


@pytest.mark.parametrize("error", ["reflection", "missing", "suppressed", "mismatch", "extra"])
def test_no_reuse_on_uncertain_evidence(error):
    snap = tree(x=identity())
    if error == "reflection":
        snap["locations"][1]["matrix_mm"][0][0] = -1
    elif error == "missing":
        snap["locations"].pop()
    elif error == "suppressed":
        snap["suppressed"].append("x")
    elif error == "mismatch":
        snap["locations"][1]["definition"] = "part.SLDPRT|other"
    else:
        snap["native_sha256"]["absent.SLDPRT"] = "d"*64
    with pytest.raises(ValueError):
        compare(snap, snap)


def test_2000_occurrences_one_change_and_same_batch_reuse():
    parts = {str(i): translate(i, 0, 0) for i in range(1, 2000)}
    before = tree(**parts)
    parts["19"] = translate(19, 0, 0.00002)
    after = tree(**parts)
    request = AssemblyLearning(completed=[capture("a")], candidates=[capture("b"), capture("copy")])
    report = plan_assembly_learning(request, lambda q: before if q.source == "a" else after)
    assert study(report) == {"pose/19", "layout"}
    assert report["counts"] == dict(study=2, reuse=7996, await_result=2, verify_input=0)
    assert len(report["study_batches"]) == 2


def test_digest_cache_is_checked_and_scoped_to_request(tmp_path, monkeypatch):
    snap = tree(x=identity())
    for name in snap["native_sha256"]:
        data = name.encode()
        (tmp_path/name).write_bytes(data)
        snap["native_sha256"][name] = hashlib.sha256(data).hexdigest()
    record = tmp_path/"tree.json"
    record.write_text(json.dumps(snap), encoding="utf8")
    a = capture("a").model_copy(update=dict(structure_sha256=station_input._sha256(record),
                                           assembly_sha256=snap["native_sha256"]["root.SLDASM"]))
    request = AssemblyLearning(completed=[a], candidates=[a])
    monkeypatch.setattr(station_input, "_source_path", lambda policy, path, ext: tmp_path/path)
    digest = station_input._sha256
    calls = []

    def check(path):
        calls.append(path)
        return digest(path)

    monkeypatch.setattr(station_input, "_sha256", check)
    result = station_input.assembly_learning(None, request)
    assert result["native_files_checked"] == len(calls) == 2 and result["counts"]["study"] == 0

    def mutate(path):
        value = digest(path)
        if path.suffix == ".SLDPRT":
            path.write_bytes(b"changed")
        return value

    monkeypatch.setattr(station_input, "_sha256", mutate)
    with pytest.raises(CadError, match="during layout comparison"):
        station_input.assembly_learning(None, request)
    with pytest.raises(CadError, match="installed component changed"):
        station_input.assembly_learning(None, request)
