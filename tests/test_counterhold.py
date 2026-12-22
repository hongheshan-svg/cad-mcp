import math

import pytest

from cadmcp.counterhold import _grip_path, _pair_bounds, paired_trial, screen_pair
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.step_pair import _mounted
from cadmcp.locknut_access import _blank, screen_access

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.gp import gp_Pnt
from cadmcp.learn.step_access import _cylinder
from test_locknut_access import gauge, nut


def setup(**changes):
    rod = _cylinder((0., 0., 0.), (1., 0., 0.), 4., -40., 12.)
    for start in (-6, 3):
        box = BRepPrimAPI_MakeBox(gp_Pnt(-13, start, -6), 6.4, 3, 12).Shape()
        rod = BRepAlgoAPI_Cut(rod, box).Shape()
    plane = BRepPrimAPI_MakeBox(gp_Pnt(-25, -130, -25), 50, 260, 8).Shape()
    counter = dict(part_no="RodGauge", basis="planar mock", material="45#", thickness_mm=3.5,
                   width_mm=19, length_mm=102, opening_allowance_mm=.2, nose_mm=6., throat_mm=6.,
                   required_land_mm=3., clearance_mm=.3, withdrawal_mm=50., rod_grip_mm=72., nut_grip_mm=90.,
                   grip_radius_mm=16., currency="JPY",
                   candidates={k: dict(source="trial", size_mm=d, thickness_mm=t, width_mm=18, length_mm=101)
                               for k, d, t in [("nut", 12, 5.5), ("rod", 6, 3.5), ("wrong", 8, 3.5)]})
    q = gauge(counterhold=counter | changes)
    scene = {"Rod": rod, "Plate": plane}
    n = nut()
    a = screen_access(q, n, (0., 0.), scene)
    return q, n, scene, a


def test_rod_flats_pair_rejection_and_transfer():
    q, n, scene, a = setup()
    body = _blank(q.counterhold, 6.2)
    study = screen_pair(q, a, n, scene, 8., body)
    assert study["across_mm"] == 6. and study["height_mm"] == pytest.approx(6.4)
    assert study["land_areas_mm2"] == pytest.approx([10.5]*2)
    assert study["saved_verified"] and study["specs"]["part"]["name"] == "CounterGauge"
    assert not study["purchase_authorized"] and not study["human_access_verified"]
    rows = {r["code"]: r for r in study["catalog"]}
    assert not rows["rod"]["issues"] and "axial_room" in rows["nut"]["issues"]
    assert rows["wrong"]["issues"] == ["nominal_size"]
    pairs = {(r["rod_deg"], r["nut_deg"]): r for r in study["pairs"]}
    assert {k for k, p in pairs.items() if p["clearance_proven"]} == {(90, 30), (90, 150)}
    assert pairs[90, 90]["seated_grip_gap_mm"] < 0
    assert study["directions"][1]["obstructions"] == ["Plate"]
    with pytest.raises(ValueError, match="differs"):
        screen_pair(q, a, n, scene, 8., _mounted(body, translate(.1, 0., 0.)[:3]))


@pytest.mark.parametrize("changes,issue", [
    (dict(thickness_mm=6.), "rod_flat_axial_room"), (dict(required_land_mm=6.), "incomplete_rod_flats"),
    (dict(grip_radius_mm=32.), "no_proven_pair"), (dict(opening_allowance_mm=2.), "rod_opening_too_large"),
    (dict(rod_grip_mm=110.), "grip_outside_handle")])
def test_fail_closed(changes, issue):
    q, n, scene, a = setup(**changes)
    study = screen_pair(q, a, n, scene, 8.)
    assert issue in study["issues"] and not any(r["clearance_proven"] for r in study["pairs"])


def test_swing_all_angles_and_seated_grip_are_different_checks():
    q, n, scene, a = setup()
    bounds = _pair_bounds(q, q.counterhold, 9.7, 90, 60)
    assert bounds["grip_to_grip"] < 0
    assert math.hypot(9.7, 72-90*math.cos(math.pi/6), 90*.5) > 32
    boxes = {"baffle": ((-1., 85., -1.), (1., 95., 1.))}
    assert _grip_path([0.]*3, 0, 64, 4, q, 0, boxes)["status"] == "unresolved"


def test_trial_requires_matching_screened_pair():
    q, n, scene, a = setup(low=dict(rod_deg=90., nut_deg=90.))
    result = screen_pair(q, a, n, scene, 8.)
    with pytest.raises(ValueError, match="verify both"):
        paired_trial(q, "low", {}, a, result, {}, 0., False)
    with pytest.raises(ValueError, match="screened"):
        paired_trial(q, "low", {}, dict(a, saved_verified=True), dict(result, saved_verified=True), {}, 0., False)


def test_paired_trial_checks_both_placements_and_all_hits(tmp_path):
    from cadmcp.ir.assembly_resolve import rotate_xyz, matmul
    from cadmcp.locknut_access import PairedTrial
    from cadmcp.guide_screw_check import RouteExport

    def saved(label, digest):
        return RouteExport(native=label+".SLDPRT", native_sha256=digest*64, configuration="C",
                           step=label+".step", sha256=digest*64)
    q, n, scene, _ = setup(saved=saved("Counter", "a"), low=dict(rod_deg=90, nut_deg=30))
    q.saved = saved("Gauge", "b")
    access = screen_access(q, n, (0., 0.), scene, _blank(q, 12.3))
    study = screen_pair(q, access, n, scene, 8., _blank(q.counterhold, 6.2))
    members = ["Drive", "Rail", "Block", "Bridge", "Plate", "Seat"]
    components = [dict(id=k, source=f"file:{k}.SLDPRT", place=dict(mode="fixed", offset=[0., 0., 0.]))
                  for k in members]
    files = {k+".SLDPRT": dict(configuration="C", sha256=str(i)*64) for i, k in enumerate(members)}
    base = dict(assembly=dict(kind="assembly", name="Unit", components=components), files=files,
                guide_overlap_mm3=0., rod_intersection_box_mm=[0., 0., 0., 1., 1., 1.])

    def check(records):
        return paired_trial(q, "low", base, access, study, records, 2., False)
    trial = check({})
    assert len(trial["files"]) == 8 and len(files) == 6
    root = str(tmp_path / "paired.SLDASM")
    hashes = {root: "c"*64}
    native = [dict(path=[], definition=root+"|Root")]
    locations = []
    for member in trial["assembly"]["components"]:
        name = member["source"].removeprefix("file:")
        file = str(tmp_path / name)
        hashes[file] = trial["files"][name]["sha256"]
        child = dict(path=[member["id"]+"-1"], definition=file+"|C")
        native.append(child)
        place = member["place"]
        locations.append(dict(child, matrix_mm=matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))))
    pose = dict(ok=True, native=native, locations=locations, native_sha256=hashes, suppressed=[], configuration="Root")
    hit = dict(components=["Drive-1", "Bridge-1"], volume_mm3=2.,
               location=dict(body_box_mm=base["rod_intersection_box_mm"]))
    raw = dict(ok=True, file=root, references=list(hashes)[1:], native_sha256=hashes, method="exact", count=1,
               interferences=[hit], unconfirmed_interferences=[])
    records = dict(structure=pose, interference=raw)
    q.counterhold.low = PairedTrial(rod_deg=90, nut_deg=30, readback=dict(
        structure="pose", structure_sha256="d"*64, assembly_sha256=hashes[root], configuration="Root",
        interference="hits", interference_sha256="e"*64))
    assert check(records)["readback"]["drive_bridge_volume_consistent"]
    locations[-1]["matrix_mm"][0][3] += .1
    with pytest.raises(ValueError, match="placement"):
        check(records)
    locations[-1]["matrix_mm"][0][3] -= .1
    raw["count"] = 2
    raw["interferences"].append(dict(components=["Counter-1", "Gauge-1"], volume_mm3=.02))
    with pytest.raises(ValueError, match="unexpected interference"):
        check(records)
