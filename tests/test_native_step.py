from contextlib import nullcontext
from pathlib import Path

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.gateway.native_step import NativeStepCheck


@pytest.fixture
def check_case(svc, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from test_module_board import _write

    def drilled(offset):
        block = BRepPrimAPI_MakeBox(40, 30, 10).Shape()
        axis = gp_Ax2(gp_Pnt(15+offset, 10, -1), gp_Dir(0, 0, 1))
        return BRepAlgoAPI_Cut(block, BRepPrimAPI_MakeCylinder(axis, 3, 12).Shape()).Shape()

    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Trial")
    session = svc._session()
    work = session.work
    native, root = work/"底板.SLDPRT", work/"Frame.SLDASM"
    native.write_bytes(b"plate")
    root.write_bytes(b"frame")
    ref = _write(work/"base.step", drilled(0))
    part = dict(file=native.name, sha256=_sha256(native), configuration="A",
                step=ref["file"], step_sha256=ref["sha256"])
    assembly = dict(file=root.name, sha256=_sha256(root), configuration="main")
    request = NativeStepCheck(parts=[part], assembly=assembly)
    snapshot = dict(native_sha256={str(f): _sha256(f) for f in (root, native)}, configuration="main",
                    locations=[dict(definition=str(native)+"|A", path=[name]) for name in ("P-1", "P-2")])
    monkeypatch.setattr(svc, "read_assembly_structure", lambda file: snapshot)
    adapter = svc._target(session.target_id).adapter
    calls = []
    state = dict(calls=calls, offset=0, change=None)

    def export(path, config, dest):
        assert path == native and config == "A"
        calls.append("export")
        _write(dest, drilled(state["offset"]))
        if state["change"]:
            (work/state["change"]).write_bytes(b"changed")

    monkeypatch.setattr(svc.drawing_pool, "require_document_headroom",
                        lambda adapter, assembly=False: calls.append("assembly" if assembly else "part"))
    for key, value in dict(export_contact_step=export, single_project=lambda: nullcontext(1),
                           project_memory=lambda pid: nullcontext(), require_idle_readback=lambda: None,
                           release_project_references=lambda pid: calls.append("release")).items():
        monkeypatch.setattr(adapter, key, value, raising=False)

    def check():
        result = server.cad_check_native_step(request)
        assert not list(session.root.glob(".step-check-*"))
        return result

    return request, snapshot, state, check


def test_installed_repeated_and_standalone(check_case):
    request, snapshot, state, check = check_case
    result = check()
    assert result["ok"] and not result["production_release"] and not result["purchase_authorized"]
    row, = result["parts"]
    assert row["occurrences"] == [["P-1"], ["P-2"]]
    assert row["comparison"]["matched"] and row["comparison"]["source_only_mm3"] < 1e-7
    assert state["calls"] == ["assembly", "release", "part", "export", "release", "release"]
    request.assembly = None
    assert check()["parts"][0]["occurrences"] is None


def test_equal_volume_wrong_hole_location(check_case):
    _, _, state, check = check_case
    state["offset"] = .2
    error = check()["error"]
    assert error["code"] == "CHECKS_NOT_PASSED"
    report = error["details"]["comparison"]
    assert report["reason"] == "solid difference exceeds numerical tolerance"
    assert report["source_mm3"] == pytest.approx(report["rebuilt_mm3"])
    assert not report["matched"] and min(report["source_only_mm3"], report["rebuilt_only_mm3"]) > 1
    assert state["calls"][-1] == "release"


def test_assembly_advice_for_native_parts_only():
    from cadmcp.design_workflow import advice
    from cadmcp.ir import AssemblySpec
    from cadmcp.library import Library

    for filename, suggested in (("Plate.SLDPRT", True), ("Frame.SLDASM", False), ("Plate.step", False)):
        spec = AssemblySpec(name="Setup", part_no="T1", title="Setup",
                            components=[dict(id="Base", source="file:"+filename, place=dict(mode="fixed"))])
        assert ("cad_check_native_step" in advice(spec, Library.default()).report()["suggested_tools"]) == suggested


@pytest.mark.parametrize("case", ["mixed", "missing", "digest", "assembly", "duplicate", "step", "native"])
def test_reject_before_export(check_case, case):
    request, snapshot, state, check = check_case
    if case == "mixed":
        snapshot["locations"][1]["definition"] += "2"
    elif case == "missing":
        snapshot["locations"].clear()
    elif case == "digest":
        snapshot["native_sha256"][str(Path(request.parts[0].step).parent/request.parts[0].file)] = "0"*64
    elif case == "assembly":
        snapshot["configuration"] = "Other"
    elif case == "duplicate":
        request.parts.append(request.parts[0])
    elif case == "step":
        request.parts[0].step_sha256 = "0"*64
    else:
        request.parts[0].sha256 = "0"*64
    assert check()["error"]["code"] == "CHECKS_NOT_PASSED"
    assert "export" not in state["calls"]


@pytest.mark.parametrize("file", ["Frame.SLDASM", "底板.SLDPRT", "base.step"])
def test_edited_while_reading(check_case, file):
    _, _, state, check = check_case
    state["change"] = file
    assert check()["error"]["code"] == "CHECKS_NOT_PASSED"
    assert "export" in state["calls"]


def test_offline_preflight_uses_no_native_calls_and_cannot_sign_off(check_case, monkeypatch):
    from cadmcp.learn import step_reference
    request, _, state, check = check_case
    request.preflight_only = True
    item = request.parts[0]
    other = Path(item.step).parent / "copy.SLDPRT"
    other.write_bytes(b"plate")
    request.parts.append(item.model_copy(update={"file": other.name}))
    seen = []
    inspect = step_reference.inspect_reference

    def observe(data):
        seen.append(len(data))
        return inspect(data)

    monkeypatch.setattr(step_reference, "inspect_reference", observe)
    result = check()
    assert result["ok"] and result["check_level"] == "reference_preflight"
    assert result["ready_parts"] == 2 and result["distinct_steps"] == len(seen) == 1
    assert not result["native_verified"] and not result["assembly_verified"]
    assert not result["purchase_authorized"] and not result["production_release"]
    assert state["calls"] == []


@pytest.mark.parametrize("dry", [True, False])
def test_bad_reference_holds_before_entering_sw(check_case, dry):
    from OCP.BRep import BRep_Builder
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopoDS import TopoDS_Compound
    from OCP.gp import gp_Pnt
    from cadmcp.learn.step_pair import _write_step

    request, _, state, check = check_case
    item = request.parts[0]
    request.preflight_only = dry
    path = Path(item.step)
    compound, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(compound)
    for x in (0., 20.):
        builder.Add(compound, BRepPrimAPI_MakeBox(gp_Pnt(x, 0, 0), 10, 10, 10).Shape())
    path.write_bytes(_write_step(compound))
    item.step_sha256 = _sha256(path)
    result = check()
    if not dry:
        assert result["error"]["code"] == "CHECKS_NOT_PASSED"
        result = result["error"]["details"]
    assert not result["ok"] and result["held_parts"] == 1
    hold, = result["holds"]
    assert hold["step_sha256"] == item.step_sha256
    assert hold["imported"]["solids"] == 2
    assert hold["source"]["simple_entity_counts"]["MANIFOLD_SOLID_BREP"] == 2
    assert not state["calls"]


def test_reference_source_diagnostics_respect_strings_comments_and_forward_refs():
    from cadmcp.learn.step_reference import _source_topology

    sample = b"""ISO-10303-21;
    HEADER; ENDSEC;
    DATA;
    #5=ADVANCED_FACE('example #44; ''#47',(#6,#7,#8),#9,.T.);
    #6=FACE_OUTER_BOUND('',#13,.T.);
    #7=FACE_BOUND('inside',#11,.T.);
    #8=FACE_OUTER_BOUND('',#12,.T.);
    /* #8=FACE_BOUND('',#14,.T.); */
    #9=TOROIDAL_SURFACE('t',#22,0.8,0.05);
    ENDSEC; END-ISO-10303-21;"""
    found = _source_topology(sample)
    assert found["multiple_outer_examples"] == [
        dict(face=5, outer=[6, 8], surface=9, type="TOROIDAL_SURFACE")]
    with pytest.raises(ValueError, match="duplicate STEP"):
        _source_topology(sample.replace(b"#9=TOROIDAL", b"#8=TOROIDAL"))
