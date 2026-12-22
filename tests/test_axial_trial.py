"""Check complete obstacle coverage, body identity, angular phase and review-only rings."""
import copy
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.station_input import trial_axial_adjustment
from cadmcp.ir.assembly_resolve import apply, identity, translate
from cadmcp.learn.axial_trial import AxialTrial, _frame, _lower_bound, axial_trial


def sample():
    return dict(structure="file.json", structure_sha256="a"*64, configuration="run",
                assembly_sha256="b"*64, instance="nut", body_bounds_mm=[-2, -1, 0, 2, 1, 4],
                axis=[0, 0, 1], origin_mm=[0, 0, 0], offsets_mm=[1], screen_distance_mm=8,
                exports=[dict(native="nut.sldprt", native_sha256="c"*64, step="nut.step",
                              configuration="run", sha256="d"*64)])


@pytest.mark.parametrize("change", [
    dict(axis=[1, 1, 0]), dict(offsets_mm=[0]), dict(offsets_mm=[3, 3]), dict(signed_lead_mm=0),
    dict(screen_distance_mm=-1), dict(body_bounds_mm=[0]*6), dict(offsets_mm=[math.inf]),
    dict(origin_mm=[0, True, 0]),
])
def test_reject_bad_axis_and_offsets(change):
    with pytest.raises(ValueError):
        AxialTrial(**(sample() | change))


def test_off_center_oblique_frame_and_conservative_bounds():
    q = AxialTrial(**(sample() | dict(axis=[.6, .8, 0], origin_mm=[7, 1, 2])))
    f = _frame(q)
    assert apply(f, (7, 1, 2)) == pytest.approx([0]*3)
    assert apply(f, (10, 5, 2)) == pytest.approx([0, 0, 5])
    assert _lower_bound([10, 5, 2, 11, 6, 3], f, (3, 0, 4)) == pytest.approx(.999)


def write_step(path, solids):
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Builder
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopoDS import TopoDS_Compound
    builder = BRep_Builder()
    shape = TopoDS_Compound()
    builder.MakeCompound(shape)
    for solid in solids:
        builder.Add(shape, solid)
    writer = STEPControl_Writer()
    writer.Transfer(shape if len(solids) != 1 else solids[0], STEPControl_AsIs)
    writer.Write(str(path))
    return _sha256(path)


@pytest.fixture
def scene(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    def native(name):
        part = tmp_path/name
        part.write_bytes(name.encode())
        return str(part)

    root = native("root.sldasm")
    moving, fixed = native("nut.sldprt"), native("plate.sldprt")
    files = {f: _sha256(Path(f)) for f in [root, moving, fixed]}
    nodes = [dict(path=[], definition=root+"|run")]
    locations, bounds, refs = [], {}, []
    for file, solids in [(moving, [[-2, -1, 0, 2, 1, 4], [-2, -1, -9, 2, 1, -5]]),
                         (fixed, [[-9, 7.5, -5, 9, 9, 6]])]:
        step = Path(file).with_suffix(".step")
        digest = write_step(step, [BRepPrimAPI_MakeBox(gp_Pnt(*b[:3]), gp_Pnt(*b[3:])).Solid() for b in solids])
        refs.append(dict(native=file, native_sha256=files[file], step=str(step), configuration="run", sha256=digest))
        for name, dz in ([("nut", 0)] if file == moving else [("plate", 0), ("copy", 1), ("far", 70)]):
            nodes.append(dict(path=[name], definition=file+"|run"))
            locations.append(dict(nodes[-1], matrix_mm=translate(0, 0, dz)))
            bounds[name] = [[x+(dz if i%3 == 2 else 0) for i, x in enumerate(box)] for box in reversed(solids)]
    snap = dict(ok=True, file=root, configuration="run", native_sha256=files, suppressed=[],
                native=nodes, locations=locations, part_bounds_mm=bounds)
    source = tmp_path/"snapshot.json"
    source.write_text(json.dumps(snap), encoding="utf-8")
    return AxialTrial(**(sample() | dict(structure=str(source), structure_sha256=_sha256(source), exports=refs,
                                         assembly_sha256=files[root], signed_lead_mm=4))), snap


def load(ref):
    return Path(ref.step).read_bytes()


def test_one_import_per_definition_and_sibling_preserved(scene):
    q, snap = scene
    calls = []
    r = axial_trial(q, snap, lambda ref: calls.append(ref.sha256) or load(ref))
    assert len(calls) == r["exports_loaded"] == 2
    assert r["bodies"] == 5 and r["outside_bodies"] == 1 and not r["missing_exports"]
    assert r["outside_lower_bound_mm"] > 8 and not r["incomplete"]
    assert not r["motion_authorized"] and not r["production_release"] and not r["clearance_verified"]
    fixed = {s["instance"]: s for s in r["neighbors"]}
    assert set(fixed) == {"nut", "copy", "plate"}
    assert fixed["nut"]["step_index"] != r["step_index"]
    assert [s["distance_mm"] for s in fixed["nut"]["samples"]] == pytest.approx([5, 6])
    assert [s["distance_mm"] for s in fixed["plate"]["samples"]] == pytest.approx([6.5, 5.5])
    assert math.sqrt(5) <= r["swept_radius_upper_mm"] < 2.3
    assert apply(r["poses"][1]["transform_mm"], (2, 0, 0)) == pytest.approx([0, 2, 1])
    q.signed_lead_mm = -4.
    rev = axial_trial(q, snap, load)
    assert apply(rev["poses"][1]["transform_mm"], (2, 0, 0)) == pytest.approx([0, -2, 1])


def ring(q):
    return AxialTrial(**(q.model_dump() | dict(
        ring=dict(offset_mm=1, length_mm=3, bore_mm=12.6, outside_mm=[16, 15, 14, 14.7],
                  reserve_mm=.05, part_no="T-1", material="AL6061"))))


def test_selection_excludes_contact_and_thin_wall_and_checks_actual_step(scene, tmp_path):
    from cadmcp.learn.space_ring import _solid
    q, snap = scene
    q = ring(q)
    result = axial_trial(q, snap, load)["ring"]
    a, b, c, d = result["alternatives"]
    assert a["neighbors"][0]["status"] == "overlap"
    assert b["neighbors"][0]["status"] == "near_zero"
    assert c["meets_static_reserve"] and "plan_error" in c
    assert d["neighbors"][0]["distance_mm"] == pytest.approx(.15)
    assert result["selected_outer_mm"] == 14.7 and not result["issues"]
    assert result["trial"]["drawing"]["title_block"]["designer"] == "AI"
    assert not result["access_verified"] and not result["production_release"]
    q.ring.readback = copy.deepcopy(q.exports[0])
    path = tmp_path/"ring.step"
    q.ring.readback.step = str(path)
    for dia in [14.7, 14.8]:
        q.ring.readback.sha256 = write_step(path, [_solid(q.ring, dia)])
        checked = axial_trial(q, snap, load)["ring"]
        assert checked["readback"]["matched"] == (dia == 14.7)
        assert bool(checked["trial"]) == (dia == 14.7)


def test_missing_export_does_not_drop_occurrences_or_plan_ring(scene):
    q, snap = scene
    q = ring(q)
    q.exports.pop()
    r = axial_trial(q, snap, load)
    assert r["incomplete"] and r["ring"]["issues"] == ["missing_exports"]
    assert [v["instance"] for v in r["missing_exports"]] == ["copy", "plate"]
    q.screen_distance_mm = 0
    with pytest.raises(ValueError, match="increase screen"):
        axial_trial(q, snap, load)


def test_correspondence_failures(scene):
    q, snap = scene
    original = copy.deepcopy(snap)
    snap["part_bounds_mm"].pop("far")
    with pytest.raises(ValueError, match="every active"):
        axial_trial(q, snap, load)
    q.body_bounds_mm = (-2, -1, 0, 2, 1, 3)
    with pytest.raises(ValueError, match="ambiguous"):
        axial_trial(q, original, load)
    q.exports[0].configuration = "other"
    with pytest.raises(ValueError, match="matching export"):
        axial_trial(q, original, load)


def test_gateway_rechecks_native_files_including_far_occurrence(scene):
    q, _ = scene
    policy = SimpleNamespace(check_read=lambda path: None)
    assert trial_axial_adjustment(policy, q)["native_files_checked"] == 3
    Path(q.exports[1].native).write_bytes(b"changed")
    with pytest.raises(CadError, match="installed component changed"):
        trial_axial_adjustment(policy, q)


def test_short_sleeve_printed_spacing_and_centering():
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.learn.space_ring import _plan

    t = ring(AxialTrial(**sample())).ring
    trial, _ = _plan(t, 14.7)
    part = resolve_part(PartSpec(**trial["part"]))
    sheet = DrawingSpec(**trial["drawing"])
    plan = plan_part_drawing(sheet, part, frame_left_mm=25)
    front, = plan.views
    assert front.scale == 10 and front.full_section
    assert front.origin_on_sheet[0] == pytest.approx((25+420-185)/2)
    xs = sorted(d.extra["sheet_pos"][0] for d in plan.dims if d.kind == "diameter")
    assert len(xs) == 2 and xs[1]-xs[0] >= 5
    assert xs[0]-(front.origin_on_sheet[0]-front.size_mm[0]/2) >= 5
    t.length_mm = 1.5
    with pytest.raises(ValueError, match="printed ring diameters"):
        _plan(t, 14.7)


def test_zero_conflict_remains_unresolved(scene, monkeypatch):
    from cadmcp.learn import axial_trial as review

    def bad(a, b):
        raise review.ConflictingZero({"point_mm": [1., 2., 3.]})

    monkeypatch.setattr(review, "_common", bad)
    result = axial_trial(scene[0], scene[1], load)
    assert result["incomplete"] and result["neighbors"][0]["samples"][0]["status"] == "conflicting_zero"


def test_body_binding_must_be_unique():
    from cadmcp.learn.axial_trial import _unique
    box = sample()["body_bounds_mm"]
    with pytest.raises(ValueError, match="ambiguous"):
        _unique([box, box], box)


def test_ring_sweep_rechecks_far_component_outside_static_screen(scene):
    q, snap = scene
    q = ring(q)
    q.ring.withdrawals_mm = [90, -90]
    # An off-axis obstruction is met only in transit on one side.
    far = next(v for v in snap["locations"] if v["path"] == ["far"])
    far["matrix_mm"][1][3] -= 1.
    box, = snap["part_bounds_mm"]["far"]
    box[1] -= 1.
    box[4] -= 1.
    loaded = []
    r = axial_trial(q, snap, lambda ref: loaded.append(ref.sha256) or load(ref))
    assert len(loaded) == 2
    assert all(x["instance"] != "far" for x in r["neighbors"])
    a, b = r["ring"]["paths"]
    assert a["status"] == "blocked" and not a["incomplete"]
    name, = a["blockers"]
    assert a["inventory"][name]["instance"] == "far"
    assert a["evidence"][name]["endpoint"]["distance_mm"] > 10
    assert a["evidence"][name]["sweep"]["overlap_mm3"] > 0
    assert b["status"] == "clear_segment" and not b["motion_authorized"]
    assert b["end_transform_mm"][2][3] == pytest.approx(1.5-90)
    assert not r["ring"]["access_verified"]


def test_path_proxy_cannot_certify_an_obstruction(scene):
    q, snap = scene
    q = ring(q)
    q.ring.withdrawals_mm = [90]
    # Add an unknown part at a new axial station, inside the annulus.
    snap["native_sha256"]["new.sldprt"] = "1"*64
    row = dict(path=["barrier"], definition="new.sldprt|std")
    snap["native"].append(row)
    snap["locations"].append(dict(row, matrix_mm=translate(0, 0, 40)))
    snap["part_bounds_mm"]["barrier"] = [[-1, 7, 40, 1, 10, 41]]
    r = axial_trial(q, snap, load)
    a, = r["ring"]["paths"]
    assert r["incomplete"] and a["status"] == "unresolved" and not a["blockers"]
    key, = a["unresolved"]
    assert a["inventory"][key]["proxy"] and a["inventory"][key]["instance"] == "barrier"


@pytest.mark.parametrize("bad", [[0], [1, 3], [-1, -2], [1, -1, 2]])
def test_reject_ambiguous_strokes(bad):
    t = ring(AxialTrial(**sample())).ring
    with pytest.raises(ValueError):
        type(t)(**(t.model_dump() | dict(withdrawals_mm=bad)))


def fork_options(**changes):
    return dict(basis="test", part_no="T-2", material="AL6061", offset_mm=1.,
                thickness_mm=3., width_mm=18., length_mm=55., opening_allowance_mm=.4, nose_mm=8.,
                throat_mm=8., required_land_mm=3., withdrawal_mm=30., clearance_mm=.1, swing_deg=10.) | changes


def test_reject_unmeasured_pose_or_reused_part_number():
    q = ring(AxialTrial(**sample()))
    for kwargs in (dict(offset_mm=2.), dict(part_no=q.ring.part_no), dict(outside_margin_mm=0.),
                   dict(alternate_leads_mm=[None]), dict(alternate_leads_mm=[0]),
                   dict(alternate_leads_mm=[1., 1.]), dict(alternate_leads_mm=[1.], offset_mm=0.)):
        with pytest.raises(ValueError):
            AxialTrial(**(q.model_dump() | dict(fork=fork_options(**kwargs))))


def test_fork_rechecks_whole_path_and_expresses_pose_in_assembly(scene):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec

    from cadmcp.learn.axial_trial import _box
    from cadmcp.locknut_access import _blank

    q, snap = scene
    poly = BRepBuilderAPI_MakePolygon()
    for k in range(6):
        a = math.radians(60*k)
        poly.Add(gp_Pnt(6*math.cos(a), 6*math.sin(a), 0))
    poly.Close()
    nut = BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(poly.Wire()).Face(), gp_Vec(0, 0, 4)).Shape()
    box = _box(nut)
    q.exports[0].sha256 = write_step(Path(q.exports[0].step), [nut])
    q.body_bounds_mm = tuple(box)
    snap["part_bounds_mm"]["nut"] = [box]
    # Leave enough room for the nose to engage the flats.
    for name in ("plate", "copy"):
        next(v for v in snap["locations"] if v["path"] == [name])["matrix_mm"][1][3] += 8
        near, = snap["part_bounds_mm"][name]
        near[1] += 8
        near[4] += 8
    # Projection beyond an obstacle that is far from the operating plane.
    far = next(v for v in snap["locations"] if v["path"] == ["far"])
    far["matrix_mm"][1][3] -= 70.
    outer, = snap["part_bounds_mm"]["far"]
    outer[1] -= 70.
    outer[4] -= 70.
    q = AxialTrial(**(q.model_dump() | dict(fork=fork_options(outside_margin_mm=3.))))
    r = axial_trial(q, snap, load)["fork"]
    assert r["candidate_angles_deg"] and r["outside_candidate_angles_deg"] == r["candidate_angles_deg"]
    assert r["trial"]["drawing"]["title_block"]["designer"] == "AI"
    assert not r["motion_authorized"] and not r["torque_verified"] and not r["thread_advance_verified"]
    assert len(r["directions"]) == 6 and any(s["withdrawal_mm"] > 30 for s in r["directions"])
    for d in r["directions"]:
        pose, end = d["assembly_pose_mm"], d["withdrawn_pose_mm"]
        assert apply(pose, (8., 0., 1.5)) == pytest.approx((0., 0., 3.))
        assert math.dist(apply(pose, (0.,)*3), apply(end, (0.,)*3)) == pytest.approx(d["withdrawal_mm"])
        assert d["outside_gap_mm"] >= 3
    q.fork.saved = copy.deepcopy(q.exports[0])
    current = Path(q.exports[0].step).with_name("trial.step")
    q.fork.saved.step = str(current)
    q.fork.saved.sha256 = write_step(current, [_blank(q.fork, r["opening_mm"])])
    assert axial_trial(q, snap, load)["fork"]["saved_verified"]
    q.fork.saved.sha256 = write_step(current, [_blank(q.fork, r["opening_mm"]+.25)])
    with pytest.raises(ValueError, match="differs"):
        axial_trial(q, snap, load)
    q.fork.saved = None
    q.fork.nose_mm = 4.
    assert "invalid_jaw_reach" in axial_trial(q, snap, load)["fork"]["issues"]
    q.fork.cover_flats_only = True
    q.fork.alternate_leads_mm = [-4., None]
    calls = []
    result = axial_trial(q, snap, lambda e: calls.append(e.sha256) or load(e))["fork"]
    assert result["common_trial"] and result["outside_in_all_cases"]
    assert len(calls) == 2
    assert [item["rotation_deg"] for item in [result, *result["alternatives"]]] == [90, -90, 0]
    for case in [result, *result["alternatives"]]:
        assert all(d["flat_end_reserve_mm"] == pytest.approx(1.) for d in case["directions"])
    q.fork.nose_mm = 2.5
    short = axial_trial(q, snap, load)["fork"]
    assert not short["common_trial"] and "trial" not in short
    assert all("incomplete_flat_span" in d["issues"] for d in short["directions"])


def test_single_failed_lead_holds_the_common_drawing(monkeypatch):
    from cadmcp.learn import installed_access

    def check(scene, q, nut, saved):
        result = dict(issues=[], incomplete=False, outside_candidate_angles_deg=[])
        if nut:
            result.update(trial={"part": "fork"}, outside_candidate_angles_deg=[15])
        return result

    monkeypatch.setattr(installed_access, "fork_access", check)
    report = installed_access.compare_forks(None, SimpleNamespace(saved=None),
                                            [(1, 20, True), (-1, -20, False)], None)
    assert not report["common_trial"] and not report["outside_in_all_cases"]
    assert report["status"] == "hold" and "trial" not in report
    assert report["outside_candidate_angles_deg"] == [15]
    assert report["alternatives"][0]["outside_candidate_angles_deg"] == []
