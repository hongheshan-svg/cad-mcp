from io import BytesIO
import json
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.translation_cycle import TranslationCycle, plan_translation_cycle
from test_translation_cycle import example


def scene(tmp_path):
    q, snap = example(tmp_path, {"Slide": [10, 0, 0]}, {"Slide": [0]*3}, gap=.5)
    # The larger fixed body comes first in the capture, last in volume order in STEP.
    snap["part_bounds_mm"]["Slide"] = [[10, 0, 0, 12, 1, 1], [15, 0, 0, 16, 1, 1]]
    capture = tmp_path/"assembly.json"
    capture.write_text(json.dumps(snap), encoding="utf-8")
    q.update(structure=str(capture), structure_sha256=_sha256(capture), groups=dict(Base=["Slide"], Tip=[]),
             split_parts=dict(Slide=dict(body_groups=["Base", "Tip"], basis="test fixture")),
             stages=[dict(name=name, end_mm=dict(Base=[0]*3, Tip=[x, 0, 0]))
                     for name, x in (("Extend", -1), ("Cross", -7))],
             body_check=dict(stages=["Extend", "Cross"], resolution_mm=.25, distance_error_mm=.01))
    return q, snap


def step(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Builder
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopoDS import TopoDS_Compound

    assembly = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(assembly)
    for x, size in [(0, 2), (5, 1)]:
        builder.Add(assembly, BRepPrimAPI_MakeBox(gp_Pnt(x, 0, 0), float(size), 1., 1.).Shape())
    writer, stream = STEPControl_Writer(), BytesIO()
    writer.Transfer(assembly, STEPControl_AsIs)
    writer.WriteStream(stream)
    path, source = tmp_path/"slide.step", tmp_path/"Slide.SLDPRT"
    path.write_bytes(stream.getvalue())
    return dict(native=str(source), native_sha256=_sha256(source), configuration="part",
                step=str(path), sha256=_sha256(path))


def test_intra_part_screen_and_discovery_need_no_kernel(tmp_path):
    q, s = scene(tmp_path)
    r = plan_translation_cycle(q, s)
    assert r["parts"] == 1 and r["bodies"] == 2
    assert not r["stages"]["Extend"]["issues"]
    issue, = r["stages"]["Cross"]["issues"]
    assert issue["paths"] == ["Slide", "Slide"]
    assert dict(zip(issue["groups"], issue["body_indices"])) == {"Base": 0, "Tip": 1}
    assert not issue["start_below"] and not issue["end_below"]
    assert r["body_check"]["status"] == "needs_exports"
    assert r["body_check"]["missing_exports"][0]["paths"] == ["Slide"]
    assert r["body_check"]["stages"]["Cross"]["pairs"] == []
    assert not r["motion_authorized"]


def test_mcp_binds_opposite_indices_and_measures_midstroke_overlap(tmp_path, monkeypatch):
    q, _ = scene(tmp_path)
    ref = step(tmp_path)
    q["body_check"]["exports"] = [ref]
    q["body_check"]["section"] = dict(normal="Z", coordinate_mm=.5, prefix="Bench", revision="T1")
    monkeypatch.setattr(server, "_svc", SimpleNamespace(policy=SimpleNamespace(check_read=lambda path: None)))
    result = server.cad_plan_translation_cycle(TranslationCycle(**q))
    assert result["ok"]
    check = result["body_check"]
    assert check["bindings"]["Slide"] == dict(step_sha256=ref["sha256"], step_body_ids=[2, 1])
    assert check["stages"]["Extend"]["status"] == "no_box_candidates"
    cross = check["stages"]["Cross"]
    pair, = cross["pairs"]
    assert cross["status"] == pair["status"] == "overlap"
    assert dict(zip(pair["groups"], pair["step_body_ids"])) == {"Base": 2, "Tip": 1}
    assert [pair["samples"][i]["distance_mm"] for i in (0, -1)] == pytest.approx([2, 1])
    peak = max(pair["samples"], key=lambda r: r["largest_body_overlap_mm3"])
    assert peak["largest_body_overlap_mm3"] == pytest.approx(1)
    assert peak["overlapping_step_bodies"] == pair["step_body_ids"]
    section = check["section"]
    assert [page["number"] for page in section["sheets"]] == ["Bench-M01", "Bench-M02"]
    svg = ElementTree.fromstring(section["sheets"][1]["svg"])
    assert "采样存在重叠" in "".join(svg.itertext())
    assert svg.attrib["width"] == "420mm"
    start, end = section["poses"]["Cross"]
    assert start == section["poses"]["Extend"][1]
    fixed, moving = end["members"]
    assert fixed["matrix_mm"][0][3] == 10 and moving["matrix_mm"][0][3] == 3
    assert [fixed["step_body_id"], moving["step_body_id"]] == [2, 1]
    assert min(x for line in moving["lines"] for x, y in line) == pytest.approx(8)
    assert min(x for line in fixed["lines"] for x, y in line) == pytest.approx(10)
    assert not check["production_release"]
    (tmp_path/"slide.step").write_bytes(b"other")
    assert not server.cad_plan_translation_cycle(TranslationCycle(**q))["ok"]


def test_plane_missing_every_body_cannot_make_a_blank_sheet(tmp_path):
    q, s = scene(tmp_path)
    q["body_check"].update(exports=[step(tmp_path)],
                           section=dict(normal="Y", coordinate_mm=5, prefix="Demo", revision="T1"))
    with pytest.raises(ValueError, match="misses all"):
        plan_translation_cycle(q, s, lambda ref: (tmp_path/ref.step).read_bytes())


def test_unequal_opposed_travel_covers_lag_by_relative_position(tmp_path):
    q, s = scene(tmp_path)
    q["stages"] = [dict(name="Cross", end_mm=dict(Base=[2, 0, 0], Tip=[-5, 0, 0]))]
    q["body_check"].update(stages=["Cross"], exports=[step(tmp_path)])
    r = plan_translation_cycle(q, s, lambda ref: (tmp_path/ref.step).read_bytes())
    pair, = r["body_check"]["stages"]["Cross"]["pairs"]
    assert pair["progress_basis"] == "relative_displacement" and pair["progress_dimensions"] == 1
    assert dict(zip(pair["groups"], pair["progress_weights"])) == pytest.approx(dict(Base=2/7, Tip=5/7))
    assert pair["status"] == "overlap" and "separated_tail" not in pair
    assert pair["relative_tail"]["from_progress"] > 6/7
    # An arbitrarily small transverse component invalidates the reduction.
    q["stages"][0]["end_mm"]["Base"][1] = 1e-9
    r = plan_translation_cycle(q, s, lambda ref: (tmp_path/ref.step).read_bytes())
    pair, = r["body_check"]["stages"]["Cross"]["pairs"]
    assert pair["progress_basis"] == "independent" and pair["progress_dimensions"] == 2


@pytest.mark.parametrize("fault", ["unknown", "missing", "duplicates", "identical", "rigid", "trial",
                                   "extra", "stage", "sweep", "pair", "empty"])
def test_no_misleading_rigid_trial_or_partial_body_mapping(tmp_path, fault):
    q, s = scene(tmp_path)
    split = q["split_parts"]["Slide"]
    if fault == "unknown":
        split["body_groups"][1] = "Other"
    if fault == "missing":
        split["body_groups"].append("Tip")
    if fault == "duplicates":
        q["body_check"]["stages"].append("Extend")
    if fault == "identical":
        s["part_bounds_mm"]["Slide"][1] = s["part_bounds_mm"]["Slide"][0]
    if fault == "rigid":
        split["body_groups"][1] = "Base"
    if fault == "trial":
        q["trial"] = dict(stage="Cross", prefix="Bad", revision="T1")
    if fault == "extra":
        q["split_parts"]["Missing"] = split
    if fault == "stage":
        q["body_check"]["stages"] = ["Gone"]
    if fault == "sweep":
        q["sweep"] = dict(stage="Cross", distance_error_mm=.01, resolution_mm=.01)
    if fault == "pair":
        q["solids"] = dict(stage="Cross", paths=["Slide", "Slide"], distance_error_mm=.01,
                           resolution_mm=.01, exports=[step(tmp_path)])
    if fault == "empty":
        q["groups"]["Unused"] = []
    with pytest.raises(ValueError):
        plan_translation_cycle(q, s)
