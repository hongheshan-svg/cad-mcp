import json
from copy import deepcopy
from math import hypot
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.learn.guide_travel import GuideTravel, check_guide_travel, diagnostic_trial
from cadmcp.radial_guide import contact_trials, trial_travel
from test_rest_slide import solids, source


def test_readback_checks_current_native_files(tmp_path):
    from cadmcp.changeset import _sha256
    from cadmcp.errors import CadError
    from cadmcp.gateway.station_input import _guide_records
    from cadmcp.policy import Policy

    policy = Policy(tmp_path/"work", tmp_path/"out", read_allow=[tmp_path])
    hashes = {}
    for name in ("Guide.SLDASM", "Block.SLDPRT", "Rail.SLDPRT"):
        part = tmp_path/name
        part.write_text(name, encoding="utf-8")
        hashes[str(part)] = _sha256(part)
    pose, check = tmp_path/"pose.json", tmp_path/"check.json"
    pose.write_text(json.dumps(dict(native_sha256=hashes)), encoding="utf-8")
    check.write_text("{}", encoding="utf-8")
    capture = SimpleNamespace(structure=str(pose), structure_sha256=_sha256(pose),
                              interference=str(check), interference_sha256=_sha256(check))
    assert _guide_records(policy, capture)["structure"]["native_sha256"] == hashes
    (tmp_path/"Guide.SLDASM").write_text("changed", encoding="utf-8")
    with pytest.raises(CadError, match="guide assembly file changed"):
        _guide_records(policy, capture)


def box(x, y, z, a, b, c):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), a, b, c).Shape()


def test_registered_axis_and_reverse_travel(solids):
    req = dict(basis="test", rail=source("Rail", "a"), block=source("Block", "b"),
               start_mm=-15, stop_mm=5, end_reserve_mm=3)
    GuideTravel(**req)
    for bad in (dict(stop_mm=-15), dict(end_reserve_mm=0), dict(block=req["rail"])):
        with pytest.raises(ValidationError):
            GuideTravel(**(req | bad))
    for a, b in ((-15, 5), (5, -15)):
        result = check_guide_travel(*solids, a, b, 3)
        assert result["continuous_nonpenetration"] and result["envelope_overlap_mm3"] == 0
        assert result["end_gaps_mm"] == pytest.approx([39.65, 23.65])
        assert not any(result[k] for k in ("motion_authorized", "contact_verified", "production_release"))
    assert check_guide_travel(*solids, -15, 5, 24.5)["status"] == "end_reserve"


def test_between_samples_obstruction_cannot_pass():
    rail = box(-2, 0, -12, 4, 3, 24)
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    from cadmcp.learn.step_pair import _common

    rail = BRepAlgoAPI_Fuse(rail, box(-1, 2, 1.15, 2, 2, .2)).Shape()
    assert _common(rail, box(-1, 3, 1, 2, 2, .5)) > .3
    r = check_guide_travel(box(-1, 3, -.25, 2, 2, .5), rail, -5, 5, 1)
    assert all(s["overlap_mm3"] == s["gap_mm"] == 0 for s in r["samples"])
    assert not r["continuous_nonpenetration"] and r["status"] == "unbounded_profile"


def test_gap_and_intersection_are_separate_outcomes():
    rail = box(-2, 0, -12, 4, 3, 24)
    for y, reason in ((2.8, "sample_overlap"), (3.2, "sample_gap")):
        r = check_guide_travel(box(-1, y, -.25, 2, 2, .5), rail, -5, 5, 1)
        assert not r["continuous_nonpenetration"] and r["status"] == reason


def test_drilled_rail_needs_an_intact_covering_section():
    rail = box(-2, 0, -12, 4, 3, 24)
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    rail = BRepAlgoAPI_Cut(rail, box(-1, -1, -1, 2, 5, 2)).Shape()
    r = check_guide_travel(box(-2, 3, -.25, 4, 2, .5), rail, -5, 5, 1)
    assert r["continuous_nonpenetration"] and abs(r["section_z_mm"]) > 1


def test_diagnostic_readback_compares_the_same_position_and_pair():
    from cadmcp.ir.assembly_resolve import translate

    request = GuideTravel(basis="test", rail=source("Rail", "a"), block=source("Block", "b"),
                          start_mm=-2, stop_mm=2, end_reserve_mm=1, trial_no="TR001",
                          readback=dict(structure="pose.json", structure_sha256="d"*64, interference="check.json",
                                        interference_sha256="e"*64, configuration="Default", assembly_sha256="c"*64))
    root = "GuideProbe.SLDASM"
    files = {root: "c"*64, "Rail.SLDPRT": "a"*64, "Block.SLDPRT": "b"*64}
    parts = [dict(path=[k], definition=k+".SLDPRT|Default") for k in ("Rail", "Block")]
    pose = dict(ok=True, native_sha256=files, configuration="Default", suppressed=[],
                native=[dict(path=[], definition=root+"|Default"), *parts],
                locations=[dict(p, matrix_mm=translate(0, 0, -i)) for i, p in enumerate(parts)])
    check = dict(ok=True, method="exact", file=root, native_sha256=files, references=list(files)[1:],
                 count=1, interferences=[dict(components=["Rail", "Block"], volume_mm3=1.0000001)],
                 unconfirmed_interferences=[])
    records = dict(structure=pose, interference=check)
    result = dict(status="sample_overlap", continuous_nonpenetration=False, samples=[
        dict(relative_z_mm=-2, overlap_mm3=0), dict(relative_z_mm=-1, overlap_mm3=1.)])
    diagnostic_trial(request, result, records)
    assert result["trial"]["comparison"]["consistent"] and result["trial"]["comparison"]["interference_detected"]
    assert result["status"] == "sample_overlap"
    check["interferences"][0]["volume_mm3"] = 2
    diagnostic_trial(request, result, records)
    assert result["status"] == "native_disagreement"
    for field in ("components", "volume_mm3"):
        bad = deepcopy(records)
        bad["interference"]["interferences"][0][field] = ["Block", "Block"] if field == "components" else float("nan")
        with pytest.raises(ValueError):
            diagnostic_trial(request, result, bad)
    pose["locations"][1]["matrix_mm"] = translate(0, 0, -2)
    with pytest.raises(ValueError, match="placement"):
        diagnostic_trial(request, result, records)


def test_cup_approach_is_not_a_full_stroke():
    shapes = dict(Cup=box(-30, -30, 0, 60, 60, 10), Pad=box(-2, -1, 0, 4, 2, 5),
                  Bridge=box(-1, -9, 0, 2, 18, 2), Block=box(-1, 0, -2, 2, 2, 4),
                  Rail=box(-1, -2, -10, 2, 2, 20))
    items = []

    def add(key, xyz, rot):
        items.append(dict(id=key, place=dict(offset=xyz, rotate=rot)))

    add("Cup1", [0]*3, [0]*3)
    for i, (x, y, a) in enumerate([(0, 1, 0), (-1, 0, 90), (0, -1, 180), (1, 0, -90)], 1):
        add(f"Pad{i}", [x*31, y*31, 7], [0, 0, a])
        add(f"Bridge{i}", [x*22, y*22, 12], [0, 0, a])
        for name in ("Block", "Rail"):
            add(name+str(i), [x*15, y*15, 16], [-90, 0, a])
    plan = dict(assembly=dict(components=items), centered_travel_mm=2)
    back = dict(matched=True, assembly_sha256="c"*64, occurrences={v["id"]: v["id"] for v in items})
    travel = check_guide_travel(shapes["Block"], shapes["Rail"], 2, -2, 1)
    r = trial_travel(plan, back, travel, shapes)
    for key, n in [("centered_cup", 136), ("no_cup", 120)]:
        assert r[key]["nominal_nonpenetration"] and r[key]["pairs"] == n
        assert len(r[key]["guide"]) == 4
    assert len(r["centered_cup"]["pad_contact"]) == 4 and r["beyond_center_mm"] == 2
    assert all(x > 0 for x in r["full_stop_cup_overlap_mm3"].values()) and not r["motion_authorized"]
    source = deepcopy(plan)
    for item in source["assembly"]["components"]:
        item["source"] = "file:"+item["id"][:-1]+".SLDPRT"
        item["place"]["mode"] = "fixed"
    source["assembly"].update(name="Trial", part_no="J01", title="trial")
    source.update(files={}, drawing=dict(model="Trial", sections="none"))
    guide = dict(trial=source, readback=back, sweep=r)
    poses = contact_trials(guide, dict(contact_mm=[1.5, 2.5]), "J02", 4)
    assert poses["early"]["drawing"]["title_block"]["designer"] == "AI"
    assert "drawing" not in poses["late"]
    for label, shift in [("early", .5), ("late", -.5)]:
        moved = poses[label]["assembly"]["components"]
        for old, new in zip(items, moved, strict=True):
            if old["id"].startswith(("Rail", "Cup")):
                assert old["place"]["offset"] == new["place"]["offset"]
            else:
                assert hypot(*new["place"]["offset"][:2]) == hypot(*old["place"]["offset"][:2])+shift
    with pytest.raises(ValueError, match="positions"):
        contact_trials(guide, dict(contact_mm=[1, 4.1]), "J02", 4)
    bad = deepcopy(plan)
    bad["assembly"]["components"][3]["place"]["offset"][0] += .1
    with pytest.raises(ValueError, match="translation axis"):
        trial_travel(bad, back, travel, shapes)
    items[2]["place"]["offset"][2] = 9
    assert trial_travel(plan, back, travel, shapes)["centered_cup"]["unresolved"]


def test_contact_readback_distinguishes_clearance_and_nominal_overclosure(monkeypatch):
    from cadmcp import radial_guide

    cup = box(-5, -5, -5, 10, 10, 10)
    pad = box(-1, 0, -1, 2, 2, 2)
    names = {"Cup1": "body", "Pad1": "jaw"}
    monkeypatch.setattr(radial_guide, "match_guide_trial", lambda *args: (names, "a"*64))
    position = dict(offset=[0, 5.5, 0], rotate=[0, 0, 0])
    trial = dict(nominal_radial_gap_mm=.5, assembly=dict(components=[dict(id="Pad1", place=position)]))
    hits = []
    evidence = dict(structure={}, interference=dict(interferences=hits))

    def verify():
        return radial_guide.verify_contact_trial(trial, None, evidence, cup, pad)

    assert verify()["step_gap_mm"]["Pad1"] == pytest.approx(.5)
    position["offset"][1] = 5.3
    with pytest.raises(ValueError, match="gap"):
        verify()
    trial["nominal_radial_gap_mm"] = -.5
    position["offset"][1] = 4.5
    with pytest.raises(ValueError, match="overlaps"):
        verify()
    hits.append(dict(components=["jaw", "body"], volume_mm3=2.))
    result = verify()
    assert result["interference_detected"] and not result["motion_authorized"]
    hits[0]["volume_mm3"] = 1.
    with pytest.raises(ValueError, match="overlaps"):
        verify()
