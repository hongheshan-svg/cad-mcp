"""Real clevis operations and offline SW readback doubles."""
from contextlib import nullcontext
import json
import math
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.adapters.solidworks.hole_note_print import _text
from cadmcp.changeset import _sha256
from cadmcp.clevis_native import clevis_drawing, clevis_spec, resolve_clevis
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.gateway.clevis_drawing import inspect_drawing


@pytest.fixture
def scene(tmp_path):
    spec = clevis_spec(part_no="TEST-CLEVIS-01", material="SUS304", length_mm=96, width_mm=34,
                       base_mm=18, corner_mm=5, web_mm=10, ear_width_mm=28, ear_thickness_mm=11,
                       gap_mm=15, height_mm=42, tip_chamfer_mm=4, axle_z_mm=31, axle_bore_mm=10,
                       pitch_mm=68, clearance_bore_mm=11, head_bore_mm=18, recess_mm=11)
    part = NS(spec=spec, resolved=resolve_clevis(spec), file=tmp_path/"ClevisMount.SLDPRT")
    drawing_spec = clevis_drawing(spec)
    plan = plan_part_drawing(drawing_spec, part.resolved, frame_left_mm=5.)
    plan.name = drawing_spec.name
    drw = NS(spec=drawing_spec, resolved=plan, file=tmp_path/"ClevisMount_Review.SLDDRW")
    for model in (part, drw):
        model.file.write_bytes(model.spec.name.encode())
        model.spec_basis_sha256 = _sha256(model.file)
    ops = compile_model_drawing(plan, part.file, part.resolved, {}, "cut")
    source = NS(GetPathName=lambda: str(part.file), GetCustomInfoValue=lambda *_: spec.part_no,
                ConfigurationManager=NS(ActiveConfiguration=NS(Name="Current")), GetSaveFlag=lambda: False)
    views, notes, dims, bindings = {}, {}, [], {}
    for op in ops:
        a = op.args
        if op.op == "model_view":
            views[a["view"]] = NS(Name=a["view"].title(), Type=4, Angle=math.radians(a["rotate_deg"]),
                                  GetOrientationName=lambda a=a: a["sw_view"], ReferencedDocument=source,
                                  ReferencedConfiguration="Current", notes=[], dims=[],
                                  ModelToViewTransform=(*(v/1000 for v in a["center"]), a["scale"]))
        if op.op == "section_cut":
            top = views["top"]
            child = views["front"] = NS(Name="Section", Type=2, ReferencedConfiguration="",
                                        ReferencedDocument=None, GetBaseView=lambda: top, notes=[], dims=[])
            raw = [x/1000 for p in a["points"] for x in (*p, 0.)]
            sec = NS(GetLabel=lambda: "A", GetPartialSection=lambda: False,
                     GetDisplayOnlySurfaceCut=lambda: False, GetView=lambda: top, GetSectionView=lambda: child,
                     GetLineInfo=lambda: raw, GetReversedCutDirection=lambda: False)
            child.GetSection = lambda: sec
        if op.op == "leader_note":
            key = a["ref"]
            params = [-.034, 0., .018, 0., 0., 1., .009] if key == "Mounts" else [.0185, 0., .031, 1., 0., 0., .005]
            curve = NS(IsCircle=lambda: True, CircleParams=params)
            ann = NS(GetName=lambda key=key: key+"@view", Layer="", GetLeaderCount=lambda: 1,
                     targets=[NS(GetCurve=lambda c=curve: c)])
            note = notes[key] = NS(GetAnnotation=lambda ann=ann: ann, GetText=lambda a=a: a["text"])
            views[a["view"]].notes.append(note)
        if op.op == "overall_dimension":
            v = views[a["view"]]
            name = a["ref"]+"@"+v.Name
            bindings[a["ref"]] = dict(role=a["view"], view=v.Name, id=name)
            dims.append(dict(kind="linear", associative=True, nominal=True, name=name,
                             view=v.Name, value_mm=a["value"]))
            v.dims.append(dims[-1])
    for v in views.values():
        v.GetNotes = lambda v=v: v.notes
        v.GetNoteCount = lambda v=v: len(v.notes)
    doc = NS(IsOpenedReadOnly=lambda: True, GetSaveFlag=lambda: False,
             GetCustomInfoValue=source.GetCustomInfoValue, GetViews=lambda: [[NS(Name="S"), *views.values()]],
             Extension=NS(CustomPropertyManager=lambda _: NS(Get6=lambda *_: (
                 2, json.dumps(bindings), json.dumps(bindings), True, False))))

    def point(p):
        return NS(MultiplyTransform=lambda t: NS(ArrayData=[t[0]+t[2]*p[0], t[1]+t[2]*p[1], 0.]))

    ex = NS(model=doc, math=NS(CreatePoint=point), _qi=lambda obj, _: obj, _k=lambda _, val: val,
            _native_annotation_targets=lambda a: a.targets, _native_annotation_visible=lambda _: True,
            _annotation_entity_types=lambda _: (1,), _native_view_dimensions=lambda v: v.dims)
    drw.extra = dict(rendered=dict(notes=[*notes, "notes"], sections=["A"], leaders_attached=len(notes),
                                   operation_failures=[]))
    adapter = NS(_drawing_ops=lambda *_: ops, project_part_review=lambda *_: nullcontext(NS(checked=lambda *_: ex)))
    pdf = drw.file.with_suffix(".pdf")
    pdf.write_bytes(b"%PDF-fixture")
    mount = notes["Mounts"]
    cells = [dict(property=k, native_value=value, link=f'$PRP:"{k}"', printed=value, text=value,
                  page=1, status="verified") for k, value in (("DesignedBy", "AI"), ("PartNo", spec.part_no))]
    printed = dict(file=str(pdf), sha256=_sha256(pdf), title_metadata_print_checks=cells,
                   technical_note_print_checks=[dict(text="\n".join(plan.notes), page=1, status="verified")],
                   planned_note_check=dict(status="verified", page=1, lines=len(plan.notes)),
                   hole_note_print_checks=[dict(view=top.Name, name=mount.GetAnnotation().GetName(), page=1,
                                                text=_text(mount.GetText()), status="verified",
                                                frame_status="clear", layout_status="clear")])
    result = dict(drawing_pdf=str(pdf), drawing_pdf_inspection=printed)
    return NS(run=lambda: inspect_drawing(adapter, drw, part, result), views=views, raw=raw, top=top,
              notes=notes, source=source, dims=dims, printed=printed, pdf=pdf, doc=doc, adapter=adapter)


def test_cold_review_requires_no_hole_table(scene):
    proof = scene.run()
    assert proof["saved_section_line"]["label"] == "A" and proof["configuration"] == "Current"
    assert len(proof["saved_lengths"]) == 3 and len(proof["saved_leaders"]) == 6
    assert sum("circle" in note for note in proof["saved_leaders"]) == 2
    assert "section_pdf_contours_and_hatching" in proof["pending"] and not proof["production_release"]
    json.dumps(proof, allow_nan=False)


@pytest.mark.parametrize("alter", [
    lambda s: setattr(s.adapter, "project_part_review", lambda *_: nullcontext(None)),
    lambda s: setattr(s.doc, "IsOpenedReadOnly", lambda: False),
    lambda s: setattr(s.views["right"], "ReferencedConfiguration", "Wrong"),
    lambda s: setattr(s.source, "GetPathName", lambda: "another/ClevisMount.SLDPRT"),
    lambda s: setattr(s.views["front"], "GetBaseView", lambda: s.views["right"]),
    lambda s: s.raw.__setitem__(1, s.raw[1]+.001),
    lambda s: s.raw.__setitem__(3, s.raw[0]+.002),
    lambda s: s.notes["EarLeft"].GetAnnotation().targets.clear(),
    lambda s: s.top.notes.remove(s.notes["EarRight"]),
    lambda s: s.notes["Axle"].GetAnnotation().targets[0].GetCurve().CircleParams.__setitem__(0, .0075),
    lambda s: s.notes["Mounts"].GetAnnotation().targets[0].GetCurve().CircleParams.__setitem__(0, .034),
    lambda s: s.notes["Mounts"].GetAnnotation().targets[0].GetCurve().CircleParams.__setitem__(6, .0055),
    lambda s: s.dims[0].update(nominal=False),
    lambda s: s.pdf.write_bytes(b"%PDF-changed"),
    lambda s: s.printed["technical_note_print_checks"][0].update(text="stale notes"),
    lambda s: s.printed["title_metadata_print_checks"][0].update(printed="Not AI"),
    lambda s: s.printed["title_metadata_print_checks"][1].update(printed="OTHER-PART"),
    lambda s: s.printed["hole_note_print_checks"][0].update(view="Right"),
    lambda s: s.printed["hole_note_print_checks"][0].update(status="unmeasured"),
])
def test_incomplete_or_changed_evidence_never_passes(scene, alter):
    alter(scene)
    with pytest.raises((OpFailed, CadError, ValueError)):
        scene.run()
