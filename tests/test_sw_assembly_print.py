"""Reopened assembly sheets must reference the planned assembly and occurrences."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.adapters.solidworks.assembly_drawing import verify_print_source
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.detailing import plan_assembly_drawing
from cadmcp.errors import CadError
from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.ir.assembly_resolve import SourceInfo, resolve_assembly
from cadmcp.ir.resolve import Box, ResolvedRef


@pytest.mark.parametrize("fault", [None, "file", "assembly", "swapped", "floating", "late_file", "loaded_other",
                                   "late_float", "late_assembly", "during_assembly", "expired", "lost_proof",
                                   "rollback", "rebuild_rollback", "other_adapter", "other_work"])
def test_fixed_trial_keeps_saved_identity_and_verified_bytes_through_print(tmp_path, fault, svc):
    import gc
    from copy import deepcopy
    from dataclasses import replace

    from cadmcp.adapters.solidworks.executor import _assembly_transform_data
    from cadmcp.gateway.service import Model

    if fault in ("rollback", "rebuild_rollback"):
        svc.change_begin("TrialCheckpoint")
        tmp_path = svc._session().work
    trial = tmp_path / "TRIAL_SC_SHCS-M6x16.SLDPRT"
    trial.write_bytes(b"verified nominal screw")
    assembly = tmp_path / "Holder.SLDASM"
    assembly.write_bytes(b"reopened holder")
    spec = AssemblySpec(name="Holder", part_no="A1", title="Holder", properties={"CADMCP_SocketTrial": "1"},
                        components=[dict(id=key, source=f"file:{trial.name}", place=dict(mode="fixed", offset=[x, 0, 0]))
                                    for key, x in (("A", -20), ("B", 20))])
    model = resolve_assembly(spec, lambda ref: SourceInfo(
        ref, "standard", "SHCS-M6x16", "Bolt", "Steel", .01, Box(-5, 5, -5, 5, -16, 6),
        {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0, 0, 0))}, native_configuration="Default"))
    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    adapter.templates, adapter.holes_via, adapter.library_root = {}, "cut", ""
    adapter.ext = {"assembly": ".SLDASM"}
    adapter._close_opened_documents = nullcontext
    evidence = dict(occurrences={"A": "S-1", "B": "S-2"}, placements=dict(fixed=["A", "B"]))

    def run(*_):
        if fault == "during_assembly":
            assembly.write_bytes(b"unverified assembly")
            trial.write_bytes(b"replacement")
        return NS(saved_path=assembly, readback=dict(saved_workspace_occurrences=evidence)), {}

    adapter._run = run
    if fault == "during_assembly":
        with pytest.raises(CadError):
            adapter.build_assembly(spec, model, tmp_path, {"A": trial, "B": trial})
        assert assembly.read_bytes() == b"reopened holder"
        return
    result = adapter.build_assembly(spec, model, tmp_path, {"A": trial, "B": trial})
    if fault == "expired":
        del model
        gc.collect()
        assert not adapter._trial_print_history
        return
    if fault in ("rollback", "rebuild_rollback"):
        svc._models()[spec.name] = Model(spec.name, "assembly", spec, model, assembly, set(),
                                         {"status": "ok"}, [], result.measured)
        adapter._open_documents = lambda *_: {}
        adapter.unload_generated([assembly, trial])
        checkpoint = svc._checkpoint(svc._session(), "saved trial")
        if fault == "rebuild_rollback":
            assembly.write_bytes(b"replacement version")
            adapter.build_assembly(spec, deepcopy(model), tmp_path, {"A": trial, "B": trial})
        del model
        svc.rollback(checkpoint)
        gc.collect()
        model = svc._models()[spec.name].resolved
        assert assembly.read_bytes() == b"reopened holder"
        fault = None
    plan = plan_assembly_drawing(DrawingSpec(model=spec.name, sheet="A3", scale=1., bom_table=False,
                                            balloons=False, sections="none"), model)
    if fault in ("file", "assembly", "lost_proof", "other_adapter", "other_work"):
        if fault == "lost_proof":
            adapter._trial_print_history.clear()
        elif fault == "other_adapter":
            adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
            adapter.templates, adapter.holes_via, adapter.library_root = {}, "cut", ""
        elif fault == "other_work":
            other = tmp_path / "other"
            other.mkdir()
            (other / trial.name).write_bytes(trial.read_bytes())
            (other / assembly.name).write_bytes(assembly.read_bytes())
            assembly = other / assembly.name
        else:
            (trial if fault == "file" else assembly).write_bytes(b"replacement")
        with pytest.raises(CadError) as rejection:
            adapter._drawing_ops(plan, assembly, replace(model))
        assert rejection.value.code == "CHECKS_NOT_PASSED"
        return
    args = adapter._drawing_ops(plan, assembly, replace(model))[-1].args["print_plan"]["assembly_source"]
    loaded = NS(GetPathName=lambda: str(trial))
    parts = [NS(Name2=evidence["occurrences"][inst.id], ReferencedConfiguration="Default",
                GetPathName=lambda: str(trial), GetModelDoc2=lambda: loaded, IsSuppressed=lambda: False,
                IsFixed=lambda: True, Transform2=NS(ArrayData=_assembly_transform_data(inst.transform)))
             for inst in model.instances]
    root = NS(ConfigurationManager=NS(ActiveConfiguration=NS(Name="Default")), GetComponents=lambda top: parts,
              GetPathName=lambda: str(assembly))
    view = NS(ReferencedDocument=root, ReferencedConfiguration="Default")
    ex = SwExecutor.__new__(SwExecutor)
    ex.model = NS(GetViews=lambda: [[object(), view]])
    ex._qi = lambda obj, _: obj
    if fault == "swapped":
        parts[0].Name2, parts[1].Name2 = parts[1].Name2, parts[0].Name2
    if fault == "floating":
        parts[0].IsFixed = lambda: False
    if fault == "loaded_other":
        loaded.GetPathName = lambda: str(tmp_path / "other" / trial.name)
    if fault in ("swapped", "floating", "loaded_other"):
        with pytest.raises(OpFailed):
            verify_print_source(ex, args, capture={})
        return
    bindings = {}
    assert verify_print_source(ex, args, capture=bindings) == "Default"
    parts.reverse()
    if fault == "late_file":
        trial.write_bytes(b"replacement")
    if fault == "late_assembly":
        assembly.write_bytes(b"replacement")
    if fault == "late_float":
        parts[-1].IsFixed = lambda: False
    if fault:
        with pytest.raises(OpFailed):
            verify_print_source(ex, dict(args, bindings=bindings))
    else:
        assert verify_print_source(ex, dict(args, bindings=bindings)) == "Default"


@pytest.mark.parametrize("mode", ["directory", "parameter", "placeholder", "mated_placeholder"])
@pytest.mark.parametrize("fault", [None, "wrong_type", "same_name", "moved", "swapped", "config", "origin",
                                   "deleted", "replaced", "gone_before_capture"])
def test_repeated_library_occurrences_match_resolved_file_and_position(tmp_path, mode, fault):
    from cadmcp.adapters.solidworks.executor import _assembly_transform_data

    library = tmp_path / "library"
    library.mkdir()
    code = "SHCS-M6x16" if mode != "parameter" else "PRF-4040"
    source = f"lib:{code}" + ("?L=250" if mode == "parameter" else "")
    part_no = "PRF-4040-L250" if mode == "parameter" else code
    native = library / f"{code}.SLDPRT"
    if not mode.endswith("placeholder"):
        native.write_bytes(b"catalog")
    actual = {"directory": native, "parameter": tmp_path / f"{part_no}.SLDPRT"}.get(
        mode, tmp_path / f"PH_{part_no}.SLDPRT")
    actual.write_bytes(b"component")
    spec = AssemblySpec(name="Support", part_no="A1", title="Support", components=[
        dict(id="bolt", source=source, array=dict(count=2, step=[40, 0, 0]))])
    model = resolve_assembly(spec, lambda ref: SourceInfo(ref, "standard", part_no, "Bolt", "Steel", .01,
                                                          Box(-5, 5, -5, 5, -16, 6), {}))
    plan = plan_assembly_drawing(DrawingSpec(model=spec.name, sheet="A3", scale=1., bom_table=False,
                                            balloons=False, sections="none"), model)
    assembly = tmp_path / "Support.SLDASM"
    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    adapter.templates, adapter.holes_via, adapter.library_root = {}, "cut", str(library)
    ops = adapter._drawing_ops(plan, assembly, model)
    request = ops[-1].args["print_plan"]["assembly_source"]
    parts = [NS(Name2=f"S-{i}", ReferencedConfiguration="Default", GetPathName=lambda: str(actual),
                IsSuppressed=lambda: False, Transform2=NS(ArrayData=_assembly_transform_data(inst.transform)))
             for i, inst in enumerate(model.instances)]
    if mode == "mated_placeholder":
        for part in parts:
            part.Transform2.ArrayData[11] = -.016
    root = NS(ConfigurationManager=NS(ActiveConfiguration=NS(Name="Default")), GetComponents=lambda top: parts,
              GetPathName=lambda: str(assembly))
    view = NS(ReferencedDocument=root, ReferencedConfiguration="Default")
    ex = SwExecutor.__new__(SwExecutor)
    ex.model = NS(GetViews=lambda: [[object(), view]])
    ex._qi = lambda obj, _: obj
    bindings = {}
    if fault == "gone_before_capture":
        actual.unlink()
        with pytest.raises(OpFailed):
            verify_print_source(ex, request, capture=bindings)
        return
    verify_print_source(ex, request, capture=bindings)
    if fault == "wrong_type":
        parts[0].GetPathName = lambda: str(library / "SHCS-M8x16.SLDPRT")
    elif fault == "same_name":
        parts[1].GetPathName = lambda: str(tmp_path / "other" / actual.name)
    elif fault == "moved":
        parts[1].Transform2.ArrayData[10] += .001
    elif fault == "swapped":
        parts[0].Transform2, parts[1].Transform2 = parts[1].Transform2, parts[0].Transform2
    elif fault == "config":
        parts[0].ReferencedConfiguration = "Other"
    elif fault == "origin":
        parts[0].Transform2.ArrayData[11] = 0. if mode == "mated_placeholder" else -.016
    elif fault == "deleted":
        actual.unlink()
    elif fault == "replaced":
        actual.write_bytes(b"alternate")
    else:
        parts.reverse()
    if fault:
        with pytest.raises(OpFailed):
            verify_print_source(ex, dict(request, bindings=bindings))
    else:
        assert verify_print_source(ex, dict(request, bindings=bindings)) == "Default"
        assert set(bindings) == {"bolt#1", "bolt#2"}


@pytest.mark.parametrize("fault", ["missing_copy", "missing_native", "substitute", "missing_placeholder",
                                   "prior_plan", "saved_copy", "inserted", "inserted_replaced", "kept_placeholder"])
def test_saved_library_source_cannot_be_downgraded_at_drawing_start(tmp_path, fault):
    library = tmp_path / "library"
    library.mkdir()
    query = fault in ("missing_copy", "saved_copy")
    code = "PRF-4040" if query else "SHCS-M6x16"
    part_no = code + ("-L250" if query else "")
    source = f"lib:{code}" + ("?L=250" if query else "")
    spec = AssemblySpec(name="Support", part_no="A1", title="Support", components=[dict(id="bolt", source=source)])
    model = resolve_assembly(spec, lambda ref: SourceInfo(ref, "standard", part_no, "Bolt", "Steel", .01,
                                                          Box(-5, 5, -5, 5, -16, 6), {}))
    plan = plan_assembly_drawing(DrawingSpec(model=spec.name, sheet="A3", scale=1., bom_table=False,
                                            balloons=False, sections="none"), model)
    assembly = tmp_path / "Support.SLDASM"
    assembly.write_bytes(b"saved assembly")
    native = library / f"{code}.SLDPRT"
    copy = tmp_path / f"{part_no}.SLDPRT"
    placeholder = tmp_path / f"PH_{part_no}.SLDPRT"
    saved = copy if query else placeholder if fault in ("missing_placeholder", "kept_placeholder") else native
    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    adapter.templates, adapter.holes_via, adapter.library_root = {}, "cut", str(library)
    def dependencies(path, traverse, search, readonly):
        assert path == str(assembly) and not traverse and not search and not readonly
        if fault in ("prior_plan", "missing_copy", "inserted", "inserted_replaced"):
            return []
        return [saved.name, str(saved)]

    adapter.sw = NS(GetDocumentDependencies2=dependencies)
    if fault in ("inserted", "inserted_replaced"):
        native.write_bytes(b"catalog")
        adapter._close_opened_documents = nullcontext
        adapter._run = lambda *_: (NS(saved_path=assembly, readback={}), {})
        adapter.build_assembly(spec, model, tmp_path, {})
        if fault == "inserted":
            native.unlink()
            placeholder.write_bytes(b"envelope")
        else:
            native.write_bytes(b"altered")
    if fault == "prior_plan":
        native.write_bytes(b"real catalog part")
        adapter._drawing_ops(plan, assembly, model)
        native.unlink()
    if fault == "missing_copy":
        native.write_bytes(b"catalog template")
    if fault in ("substitute", "prior_plan"):
        placeholder.write_bytes(b"envelope")
    if fault == "saved_copy":
        copy.write_bytes(b"generated copy")
        request = adapter._drawing_ops(plan, assembly, model)[-1].args["print_plan"]["assembly_source"]
        assert request["files"] == [str(copy.resolve())]
    elif fault == "kept_placeholder":
        native.write_bytes(b"new catalog item")
        placeholder.write_bytes(b"original envelope")
        request = adapter._drawing_ops(plan, assembly, model)[-1].args["print_plan"]["assembly_source"]
        assert request["files"] == [str(placeholder.resolve())]
    else:
        with pytest.raises(CadError) as rejected:
            adapter._drawing_ops(plan, assembly, model)
        assert rejected.value.code == "CHECKS_NOT_PASSED"


def test_library_without_registered_source_does_not_guess_a_working_file(tmp_path):
    spec = AssemblySpec(name="Support", part_no="A1", title="Support", components=[
        dict(id="bolt", source="lib:SHCS-M6x16")])
    model = resolve_assembly(spec, lambda ref: SourceInfo(ref, "standard", "SHCS-M6x16", "Bolt", "Steel", .01,
                                                          Box(-5, 5, -5, 5, -16, 6), {}))
    plan = plan_assembly_drawing(DrawingSpec(model=spec.name, sheet="A3", scale=1., bom_table=False,
                                            balloons=False, sections="none"), model)
    (tmp_path / "SHCS-M6x16.SLDPRT").write_bytes(b"unrelated working copy")
    adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
    adapter.templates, adapter.holes_via, adapter.library_root = {}, "cut", ""
    ops = adapter._drawing_ops(plan, tmp_path / "Support.SLDASM", model)
    request = ops[-1].args["print_plan"]["assembly_source"]
    assert request["count"] == 1 and not request["files"] and not request["poses"]


def test_repeat_positions_use_one_native_read_per_occurrence(tmp_path):
    from cadmcp.adapters.solidworks.assembly_drawing import _verify_print_poses
    from cadmcp.adapters.solidworks.executor import _assembly_transform_data
    from cadmcp.ir.assembly_resolve import translate

    class Occurrence:
        reads = 0
        ReferencedConfiguration = "Default"

        def __init__(self, x):
            self.x = x

        @property
        def Transform2(self):
            Occurrence.reads += 1
            # Cross cell boundaries, including at the origin.
            return NS(ArrayData=_assembly_transform_data(translate(self.x-.009, 0, 0)))

    ex = SwExecutor.__new__(SwExecutor)
    path = tmp_path.resolve() / "Plate.SLDPRT"
    count = 2000
    components = {path: {str(i): Occurrence(2*i) for i in reversed(range(count))}}
    poses = [dict(instance=str(i), file=path.name, configuration="Default",
                  transform=translate(2*i, 0, 0)) for i in range(count)]
    bindings = {}
    _verify_print_poses(ex, path.parent, dict(poses=poses), components, bindings)
    assert len(bindings) == Occurrence.reads == count
    assert all(bindings[k] == (k, "Default") for k in bindings)


def assembly_print(tmp_path, *, library=False):
    bracket = "lib:Bracket" if library else "part:Bracket"
    spec = AssemblySpec(name="Support", part_no="A1", title="Support", components=[
        dict(id="base", source="part:Plate"),
        dict(id="left", source=bracket, place=dict(mode="fixed", offset=[-25, 0, 6])),
        dict(id="right", source=bracket, place=dict(mode="fixed", offset=[25, 0, 6])),
    ])

    def part(source):
        name = source.split(":")[1]
        box = Box(-40, 40, -20, 20, 0, 6) if name == "Plate" else Box(-5, 5, -15, 15, 0, 30)
        return SourceInfo(source, "part", name, name, "Steel", .1, box,
                          {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0, 0, 0))})

    model = resolve_assembly(spec, part)
    plan = plan_assembly_drawing(DrawingSpec(model=spec.name, sheet="A3", scale=1., bom_table=False,
                                            balloons=False, sections="none"), model)
    if library:
        (tmp_path / "Bracket.SLDPRT").write_bytes(b"component")
        adapter = SolidWorksAdapter.__new__(SolidWorksAdapter)
        adapter.templates, adapter.holes_via, adapter.library_root = {}, "cut", str(tmp_path)
        ops = adapter._drawing_ops(plan, tmp_path / "Support.SLDASM", model)
    else:
        ops = compile_model_drawing(plan, tmp_path / "Support.SLDASM", model, {}, "cut")
    return ops[-1].args


@pytest.mark.parametrize("fault", [None, "other", "config", "missing", "duplicate", "repeated_identity",
                                   "suppressed", "stale", "during_check", "late_loss", "late_switch",
                                   "moved", "rotated", "overlap", "swapped", "late_swap", "no_transform",
                                   "wrong_scale", "within_tolerance", "reordered", "late_library_change"])
def test_reopened_assembly_export_checks_all_views_and_repeated_instances(tmp_path, monkeypatch, fault):
    args = assembly_print(tmp_path, library=fault == "late_library_change")
    ex = SwExecutor.__new__(SwExecutor)
    ex.readback = {}
    ex.saved_path = tmp_path / "Support.SLDDRW"
    ex.c = NS(swSaveAsOptions_Silent=1, swSaveAsOptions_Copy=2)
    ex.sw = NS(GetOpenDocumentByName=lambda _: None)
    ex._qi = lambda obj, _: obj
    dest = ex.saved_path.with_suffix(".pdf")
    dest.write_bytes(b"prior PDF")
    output = []
    printed = b"%PDF-1.7\nnew\n%%EOF\n"

    def save(path, *_):
        output.append(Path(path))
        output[-1].write_bytes(printed)
        return 0

    def component(name, part):
        x = {"Bracket-2": .025, "Bracket-1": -.025}.get(name, 0.)
        z = .006 if part == "Bracket" else 0.
        pose = [1., 0., 0., 0., 1., 0., 0., 0., 1., x, 0., z, 1., 0., 0., 0.]
        return NS(Name2=name, GetPathName=lambda: str(tmp_path / f"{part}.SLDPRT"),
                  Transform2=NS(ArrayData=pose),
                  IsSuppressed=lambda: False, ReferencedConfiguration="Default")

    parts = [component("Bracket-2", "Bracket"), component("Plate-1", "Plate"), component("Bracket-1", "Bracket")]
    doc = NS(GetPathName=lambda: str(tmp_path / "Support.SLDASM"),
             ConfigurationManager=NS(ActiveConfiguration=NS(Name="Default")), GetComponents=lambda top: parts)
    front = NS(ReferencedDocument=doc, ReferencedConfiguration="Default")
    section = NS(ReferencedDocument=None, ReferencedConfiguration="", GetBaseView=lambda: front)
    top = NS(ReferencedDocument=doc, ReferencedConfiguration="Default")
    ex.model = NS(GetViews=lambda: [[object(), front, section, top]])
    ex.op_close_document = lambda: setattr(ex, "model", None)

    def reopen(source, readonly):
        assert ex.model is None and readonly and source == str(ex.saved_path)
        ex.model = NS(GetViews=lambda: [[object(), front, section, top]], SaveAs3=save,
                      Extension=NS(CustomPropertyManager=lambda _: NS(GetNames=lambda: [])))
        if fault == "other":
            top.ReferencedDocument = NS(GetPathName=lambda: str(tmp_path / "old" / "Support.SLDASM"))
        elif fault == "config":
            section.ReferencedConfiguration = "Other"
        elif fault == "missing":
            parts.pop()
        elif fault == "duplicate":
            parts[-1] = component("Plate-2", "Plate")
        elif fault == "repeated_identity":
            parts[-1] = parts[0]
        elif fault == "suppressed":
            parts[-1].IsSuppressed = lambda: True
        elif fault == "moved":
            parts[0].Transform2.ArrayData[9] += .001
        elif fault == "rotated":
            parts[0].Transform2.ArrayData[:6] = [0., 1., 0., -1., 0., 0.]
        elif fault == "overlap":
            parts[0].Transform2 = parts[-1].Transform2
        elif fault == "swapped":
            parts[0].Transform2, parts[-1].Transform2 = parts[-1].Transform2, parts[0].Transform2
        elif fault == "no_transform":
            parts[0].Transform2 = None
        elif fault == "wrong_scale":
            parts[0].Transform2.ArrayData[12] = 1.1
        elif fault == "within_tolerance":
            parts[0].Transform2.ArrayData[9] += .000009
        elif fault == "reordered":
            parts.reverse()

    def technical():
        if fault == "late_library_change":
            (tmp_path / "Bracket.SLDPRT").write_bytes(b"alternate")
        if fault == "late_swap":
            parts[0].Transform2, parts[-1].Transform2 = parts[-1].Transform2, parts[0].Transform2
        if fault == "late_loss":
            parts.pop()
        if fault == "late_switch":
            doc.ConfigurationManager.ActiveConfiguration.Name = "Replacement"
            front.ReferencedConfiguration = top.ReferencedConfiguration = "Replacement"
        if fault == "stale":
            output[-1].write_bytes(b"%PDF-1.7\nstale\n%%EOF\n")
        return ()

    def inspect(path, *a, **kw):
        if fault == "during_check":
            path.write_bytes(b"%PDF-1.7\nstale\n%%EOF\n")
        return {}

    ex.op_open_document = reopen
    ex.drawing_technical_notes = technical
    ex.drawing_title_metadata_cells = ex.drawing_title_treatment_cells = lambda: ()
    ex.drawing_shaft_bore_depths = ex.drawing_pocket_floor_finishes = lambda: ()
    ex._saved_broken_tube_print_plan = lambda: None
    ex.drawing_hole_notes = lambda: ()
    monkeypatch.setattr("cadmcp.adapters.solidworks.executor.inspect_drawing_pdf", inspect)
    monkeypatch.setattr("cadmcp.adapters.solidworks.section_floor_dimension.read", lambda *a, **kw: [])
    monkeypatch.setattr("cadmcp.adapters.solidworks.shaft_diameter_tolerance.read", lambda *a, **kw: [])
    if fault in (None, "within_tolerance", "reordered"):
        assert ex.op_export(**args)["path"] == str(dest)
        assert dest.read_bytes() == printed
    else:
        with pytest.raises(OpFailed):
            ex.op_export(**args)
        assert dest.read_bytes() == b"prior PDF"
        assert not ex.readback.get("exports")
    assert set(tmp_path.iterdir()) == ({dest, tmp_path / "Bracket.SLDPRT"} if fault == "late_library_change" else {dest})
