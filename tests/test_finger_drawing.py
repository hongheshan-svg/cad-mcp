"""Real finger operations and offline SW readback doubles."""
from contextlib import contextmanager, nullcontext
import json
import math
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.ir.resolve import resolve_part
from cadmcp.changeset import _sha256
from cadmcp.jaw_finger import finger_drawing, finger_spec
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.gateway.finger_drawing import inspect_drawing
from cadmcp.pdf_delivery import MM_PER_POINT


_BASELINES = {
    "X0": ("0", 36., 108., math.pi/2), "X1": ("118", 142.5, 108., math.pi/2),
    "X2": ("130", 152.5, 108., math.pi/2), "Y0": ("0", 172., 124., 0.),
    "Y1": ("4.5", 172., 132., 0.), "overall_x": ("135", 92., 174., 0.),
    "overall_y": ("9", 16., 128., math.pi/2), "overall_z": ("6.5", 26., 185., math.pi/2),
}


def _display_data(key):
    text, x, y, angle = ("2×Ø3.4 通", 146., 145., 0.) if key == "Dia" else _BASELINES[key]
    return NS(GetTextCount=lambda: 1, GetTextAtIndex=lambda i: text,
              GetTextPositionAtIndex=lambda i: [x/1000, y/1000, 0.],
              GetTextAngleAtIndex=lambda i: angle, GetTextHeightAtIndex=lambda i: .0035)


def _pdf(path, target=None, fault=None, *, mount=None):
    # Exercise PDFium text extraction and ink with a synthetic ToUnicode
    # map for ×, Φ, 通. This does not test an installed CJK font.
    cmap = ("begincmap\n1 begincodespacerange\n<00> <ff>\nendcodespacerange\n"
            "3 beginbfchar\n<58> <00D7>\n<44> <03A6>\n<54> <901A>\nendbfchar\nendcmap")
    content = f"{1/MM_PER_POINT} 0 0 {1/MM_PER_POINT} 0 0 cm\n"

    def put(text, x, y, a=0., visible=True):
        nonlocal content
        c, s = round(math.cos(a)), round(math.sin(a))
        content += f"BT /F 3.5 Tf {0 if visible else 3} Tr {c} {s} {-s} {c} {x} {y} Tm ({text}) Tj ET\n"

    for key, (text, x, y, angle) in _BASELINES.items():
        if key == target:
            put(text, x+200, y, angle)
            if fault == "missing":
                continue
            if fault == "duplicate":
                put(text, x, y, angle)
            if fault == "wrong":
                text = str(float(text)+1)
            if fault == "shift":
                x += 5
            if fault == "reverse":
                angle += math.pi
        put(text, x, y, angle, visible=not (key == target and fault == "hidden"))
    put("2XD3.4T", 245., 155.)
    if mount is None:
        put("2XD3.4T", 146., 145.)
    else:
        put("3X" if mount == "count" else "2X", 146., 145.)
        put("3.6" if mount == "value" else "3.4", 154., 145.)
        put("T", 166. if mount == "far" else 159.5, 145., visible=mount != "missing")
        if mount not in ("blank", "slash"):
            points = [(152+1.15*math.cos(i*math.tau/24), 146.3+1.15*math.sin(i*math.tau/24)) for i in range(24)]
            content += ".16 w "+" ".join(f"{x:.4f} {y:.4f} {'l' if i else 'm'}"
                                        for i, (x, y) in enumerate(points+points[:1]))+" S\n"
        if mount not in ("blank", "circle"):
            content += ".16 w 151.05 145.1 m 152.95 147.5 l S\n"
        if mount == "covered":
            content += "1 g 150.7 144.9 2.6 3 re f\n"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {420/MM_PER_POINT} {297/MM_PER_POINT}] "
        "/Resources << /Font << /F 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>",
        *(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream" for stream in (content, cmap)),
    ]
    data = "%PDF-1.4\n"
    offsets = []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{n} 0 obj\n{obj}\nendobj\n"
    start = len(data)
    data += f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n"
    data += "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    data += f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n"
    path.write_bytes(data.encode("ascii"))
    return _sha256(path)


def _edge(x, z):
    return NS(GetCurve=lambda: NS(IsLine=lambda: True),
              GetStartVertex=lambda: NS(GetPoint=lambda: [x/1000, .0045, z/1000]),
              GetEndVertex=lambda: NS(GetPoint=lambda: [x/1000, -.0045, z/1000]))


@pytest.fixture
def scene(tmp_path):
    spec = finger_spec(part_no="TEST-FINGER-01", material="SUS304", reach_mm=110, nose_mm=3,
                       width_mm=9, tip_mm=3.2, root_mm=6.5, transition_mm=75, mount_mm=22,
                       bore_mm=3.4, pitch_mm=12)
    part = NS(spec=spec, resolved=resolve_part(spec), file=tmp_path/"JawFinger.SLDPRT")
    drawing_spec = finger_drawing(spec)
    plan = plan_part_drawing(drawing_spec, part.resolved, frame_left_mm=5.)
    plan.name = drawing_spec.name
    drw = NS(spec=drawing_spec, resolved=plan, file=tmp_path/"JawFinger_Review.SLDDRW")
    for model in (part, drw):
        model.file.write_bytes(model.spec.name.encode())
        model.spec_basis_sha256 = _sha256(model.file)
    ops = compile_model_drawing(plan, part.file, part.resolved, {}, "cut")
    source = NS(GetPathName=lambda: str(part.file), GetCustomInfoValue=lambda *_: spec.part_no,
                ConfigurationManager=NS(ActiveConfiguration=NS(Name="Current")), GetSaveFlag=lambda: False)
    edges = [_edge(-3., 0.), _edge(75., 3.2), _edge(75., 6.5), _edge(132., 6.5)]
    source.GetBodies2 = lambda *_: [NS(GetEdges=lambda: edges)]
    source.Extension = NS(GetCorresponding2=lambda ref: ref.edge)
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
                                        ReferencedDocument=None, GetBaseView=lambda: top, notes=[], dims=[],
                                        ModelToViewTransform=(.09625, .1832, 1., 2, 1.))
            raw = [x/1000 for p in a["points"] for x in (*p, 0.)]
            sec = NS(GetLabel=lambda: "A", GetPartialSection=lambda: False,
                     GetDisplayOnlySurfaceCut=lambda: False, GetView=lambda: top, GetSectionView=lambda: child,
                     GetLineInfo=lambda: raw, GetReversedCutDirection=lambda: False)
            child.GetSection = lambda: sec
        if op.op == "leader_note":
            key = a["ref"]
            ann = NS(GetName=lambda: "Step@view", Layer="", GetLeaderCount=lambda: 1, targets=[NS(edge=edges[2])])
            note = notes[key] = NS(GetAnnotation=lambda ann=ann: ann, GetText=lambda a=a: a["text"])
            views[a["view"]].notes.append(note)
        if op.op == "overall_dimension":
            v = views[a["view"]]
            name = a["ref"]+"@"+v.Name
            bindings[a["ref"]] = dict(role=a["view"], view=v.Name, id=name)
            dims.append(dict(kind="linear", associative=True, nominal=True, name=name,
                             view=v.Name, value_mm=a["value"]))
            v.dims.append(dims[-1])
    displays = []

    def add(name, kind, value, target, entity, **fields):
        dim = NS(FullName=name+"@Top")
        row = dict(kind="diameter" if kind == 6 else "ordinate", associative=True, nominal=True,
                   name=dim.FullName, view="Top", value_mm=value, **fields)
        ann = NS(targets=[target], GetAttachedEntityTypes=lambda: (entity,))
        display = NS(Type2=kind, GetDimension2=lambda _: dim, GetAnnotation=lambda: ann, row=row,
                     GetDisplayData=lambda: _display_data(name))
        displays.append(display)
        top.dims.append(row)
        return display

    def rim(x):
        curve = NS(IsCircle=lambda: True, CircleParams=[x/1000, 0., .0065, 0., 0., 1., .0017])
        return NS(GetCurve=lambda: curve)

    vertex = NS(GetPoint=lambda: [-.003, -.0045, 0.])
    add("X0", 7, 0., vertex, 3)
    add("X1", 7, 118., rim(115), 1)
    add("X2", 7, 130., rim(127), 1)
    add("Y0", 8, 0., vertex, 3)
    add("Y1", 8, 4.5, rim(115), 1)
    add("Dia", 6, 3.4, rim(115), 1, prefix="2×<MOD-DIAM>", suffix=" 通")
    linear = [NS(GetDimension2=lambda _, row=row: NS(FullName=row["name"]), row=row,
                 GetDisplayData=lambda row=row: _display_data(row["name"].split("@")[0])) for row in dims]
    for v in views.values():
        v.GetDisplayDimensions = lambda v=v: [d for d in displays+linear if d.row["view"] == v.Name]
        v.GetNotes = lambda v=v: v.notes
        v.GetNoteCount = lambda v=v: len(v.notes)
    doc = NS(IsOpenedReadOnly=lambda: True, GetSaveFlag=lambda: False,
             GetCustomInfoValue=source.GetCustomInfoValue, GetViews=lambda: [[NS(Name="S"), *views.values()]],
             Extension=NS(CustomPropertyManager=lambda _: NS(Get6=lambda *_: (
                 2, json.dumps(bindings), json.dumps(bindings), True, False))))

    def point(p):
        # The contact origin lies 64.5 mm to the left of the stock centre.
        def project(t):
            axis, sign = t[3:] if len(t) == 5 else (1, 1.)
            return NS(ArrayData=[t[0]+t[2]*(p[0]-.0645), t[1]+t[2]*sign*p[axis], 0.])

        return NS(MultiplyTransform=project)

    ex = NS(model=doc, math=NS(CreatePoint=point), _qi=lambda obj, _: obj, _k=lambda _, val: val,
            _native_annotation_targets=lambda a: a.targets, _native_annotation_visible=lambda _: True,
            _annotation_entity_types=lambda _: (1,), _native_view_dimensions=lambda v: v.dims)
    drw.extra = dict(rendered=dict(notes=[*notes, "notes"], sections=["A"], leaders_attached=len(notes),
                                   operation_failures=[]))
    adapter = NS(_drawing_ops=lambda *_: ops, project_part_review=lambda *_: nullcontext(NS(checked=lambda *_: ex)))
    pdf = drw.file.with_suffix(".pdf")
    _pdf(pdf)
    ex._native_view_dimension = lambda display, view: display.row
    cells = [dict(property=k, native_value=value, link=f'$PRP:"{k}"', printed=value, text=value,
                  page=1, status="verified") for k, value in (("DesignedBy", "AI"), ("PartNo", spec.part_no))]
    printed = dict(file=str(pdf), sha256=_sha256(pdf), title_metadata_print_checks=cells,
                   technical_note_print_checks=[dict(text="\n".join(plan.notes), page=1, status="verified")],
                   planned_note_check=dict(status="verified", page=1, lines=len(plan.notes)))
    native = [dict(c) for c in cells]
    native_notes = [dict(text="\r\n".join(plan.notes), page=1)]
    ex.drawing_title_metadata_cells = lambda: native
    ex.drawing_technical_notes = lambda: native_notes
    result = dict(drawing_pdf=str(pdf), drawing_pdf_inspection=printed)
    return NS(run=lambda: inspect_drawing(adapter, drw, part, result), views=views, raw=raw, top=top,
              notes=notes, source=source, dims=dims, printed=printed, pdf=pdf, doc=doc, adapter=adapter,
              native=native, native_notes=native_notes, displays=displays, part=part, drw=drw, result=result,
              edges=edges, ops=ops)


def test_section_direction_and_step_are_measured_in_their_own_frames(scene):
    proof = scene.run()
    step = proof["saved_step"]
    assert step["step_from_nose_mm"] == pytest.approx(78.)
    assert step["tip_thickness_mm"] == pytest.approx(3.2)
    assert step["depth_mm"] == pytest.approx(3.3)
    assert step["leader_edge_mm"][0] == pytest.approx([75., 4.5, 6.5])
    assert proof["saved_section_projection"]["low_mm"] == pytest.approx([106.75, 186.4])
    assert "section_direction" not in proof["pending"] and "step_leader_target" not in proof["pending"]
    assert "step_leader_arrow_and_print" in proof["pending"]


def test_unknown_section_projection_and_unmapped_leader_remain_pending(scene):
    scene.views["front"].ModelToViewTransform = None
    scene.source.Extension.GetCorresponding2 = lambda _: None
    proof = scene.run()
    assert proof["saved_section_projection"] is None and "leader_edge_mm" not in proof["saved_step"]
    assert {"section_direction", "step_leader_target"} <= set(proof["pending"])


def test_wrong_edge_despite_correct_step_text(scene):
    scene.notes["Step"].GetAnnotation().targets[0].edge = scene.edges[-1]
    with pytest.raises(CadError, match="different edge"):
        scene.run()


def test_shared_corner_alone_does_not_prove_the_step_wall(scene):
    edge = _edge(75., 6.5)
    edge.GetEndVertex = lambda: NS(GetPoint=lambda: [.132, .0045, .0065])
    scene.edges.append(edge)
    scene.notes["Step"].GetAnnotation().targets[0].edge = edge
    proof = scene.run()
    assert "adjacent_edge_mm" in proof["saved_step"] and "step_leader_target" in proof["pending"]


def test_step_note_and_saved_plan_must_not_agree_on_an_incorrect_depth(scene):
    op, = (o for o in scene.ops if o.op == "leader_note")
    op.args["text"] = "78×9 深2.5"
    assert scene.notes["Step"].GetText() == op.args["text"]
    with pytest.raises(CadError, match="step callout"):
        scene.run()


@pytest.mark.parametrize("x,z", [(75., 3.15), (74.99, 3.2)])
def test_stale_step_geometry(scene, x, z):
    scene.edges[1] = _edge(x, z)
    with pytest.raises(CadError, match="finger edge"):
        scene.run()


@pytest.mark.parametrize("scale,axis,sign", [(1., 1, 1.), (.5, 2, 1.), (-1., 2, 1.), (1., 2, -1.)])
def test_correct_cut_line_but_wrong_section_view(scene, scale, axis, sign):
    scene.views["front"].ModelToViewTransform = (.09625, .1832, scale, axis, sign)
    with pytest.raises(CadError, match="section orientation"):
        scene.run()


def test_pinned_trial_rechecks_sources_and_runs_both_saved_checks(scene, monkeypatch, tmp_path):
    pytest.importorskip("OCP")
    from threading import RLock
    from cadmcp.gateway import clevis_design, finger_trial, sw_trial_pair
    from cadmcp.gateway.service import CadService
    from cadmcp.jaw_finger import compile_finger, _parameters
    from cadmcp.learn.jaw_finger import export_finger

    part, drawing, adapter = scene.part, scene.drw, scene.adapter
    dims = _parameters(part.spec)
    raw, proof = export_finger(**dims)
    row = dict(root_mm=6.5, transition_mm=75, issues=[], routes=[0])
    data = dict(issues=["hold"], finger=dict(native=compile_finger(part.spec), dimensions=dims,
                eligible=[0], rows=[row], proof=proof, issues=[], handoff=dict(readback=True)))
    digest = finger_trial.queue_for(data, "c"*64)["plan_sha256"]
    session = NS(id="trial", work=tmp_path, target_id="sw", committed=False)
    target = NS(adapter=adapter, lock=RLock())
    adapter.holes_via = "cut"
    adapter.ext = dict(part=".SLDPRT", drawing=".SLDDRW")
    adapter.saved_reference_paths = lambda *_: {part.file}
    models = {m.spec.name: m for m in (part, drawing)}
    for m in models.values():
        m.edited_outside_spec = m.needs_rebuild = False
    checks = []
    svc = NS(_session=lambda: session, _target=lambda _: target, models={"trial": models}, policy=None,
             _name_of=CadService._name_of, drawing_pool=NS(require_document_headroom=lambda *a, **kw: None))
    part.measured = dict(saved_part_sha256=part.spec_basis_sha256, source="cad",
                         bbox_bounds_mm=[-3, 132, -4.5, 4.5, 0, 6.5])

    def export(path, fmt, out):
        assert path == part.file and fmt == "step"
        out.write_bytes(raw)
        return out

    def execute(service, request, *, expected_pid, verify_step, verify_sources):
        assert service is svc and expected_pid == 72 and request.rehearse
        assert request.steps[0].spec == part.spec and request.steps[1].spec == drawing.spec
        verify_step(part.spec, dict(measured=part.measured, file=part.file), {})
        verify_step(drawing.spec, scene.result, {})
        verify_sources()
        return dict(ok=True, rolled_back=True)

    adapter.export = export
    monkeypatch.setattr(sw_trial_pair, "_host", lambda *args: 72)
    monkeypatch.setattr(sw_trial_pair, "build_checked", execute)
    monkeypatch.setattr(clevis_design, "_run", lambda *args: (None, data, None, None))
    monkeypatch.setattr(clevis_design, "_request", lambda *args: checks.append(args))
    with pytest.raises(CadError, match="changed or withheld"):
        finger_trial.build(svc, "input", "c"*64, "d"*64, "trial", 72, True)
    assert not checks
    actual = finger_trial.build(svc, "input", "c"*64, digest, "trial", 72, True)
    assert len(checks) == 2 and actual["rolled_back"] and not actual["production_release"]
    assert actual["finger_review"]["complete_solid_verified"]
    assert actual["finger_review"]["saved_pitch_mm"] == pytest.approx(12)
    assert not hasattr(adapter, "_saved_part_guard")


def test_cold_review_reads_both_origins_rim_attachments_and_actual_pitch(scene):
    proof = scene.run()
    assert proof["saved_section_line"]["label"] == "A" and proof["configuration"] == "Current"
    assert len(proof["saved_lengths"]) == 3 and len(proof["saved_leaders"]) == 1
    assert proof["saved_pitch_mm"] == 12 and proof["saved_mount_diameter"]["value_mm"] == 3.4
    assert proof["saved_mount_diameter"]["edge"]["center_mm"] == pytest.approx([115., 0., 6.5])
    assert [r["value_mm"] for r in proof["saved_ordinates"]["h"]] == [0., 118., 130.]
    checks = proof["dimension_print_checks"]
    assert len(checks) == 8 and all(r["status"] == "verified" for r in checks)
    assert {r["name"].split("@")[0]: r["printed"] for r in checks} == {
        key: content[0] for key, content in _BASELINES.items()}
    assert proof["mount_print_check"]["symbol"]["kind"] == "text"
    assert proof["mount_print_check"]["printed_text"] == "2×Φ3.4通"
    assert "section_pdf_contours_and_hatching" in proof["pending"] and not proof["production_release"]
    json.dumps(proof, allow_nan=False)


@pytest.mark.parametrize("alter", [
    lambda s: setattr(s.adapter, "project_part_review", lambda *_: nullcontext(None)),
    lambda s: setattr(s.doc, "IsOpenedReadOnly", lambda: False),
    lambda s: setattr(s.views["iso"], "ReferencedConfiguration", "Wrong"),
    lambda s: setattr(s.source, "GetPathName", lambda: "another/JawFinger.SLDPRT"),
    lambda s: setattr(s.views["front"], "GetBaseView", lambda: s.views["iso"]),
    lambda s: s.raw.__setitem__(1, s.raw[1]+.001),
    lambda s: s.raw.__setitem__(3, s.raw[0]+.002),
    lambda s: s.notes["Step"].GetAnnotation().targets.clear(),
    lambda s: s.top.notes.clear(),
    lambda s: s.displays[0].GetAnnotation().targets.clear(),
    lambda s: s.displays[1].row.update(value_mm=129.),
    lambda s: s.displays[2].GetAnnotation().targets.__setitem__(0, s.displays[1].GetAnnotation().targets[0]),
    lambda s: s.displays[2].row.update(nominal=False),
    lambda s: s.displays[4].row.update(associative=False),
    lambda s: s.displays[4].GetAnnotation().targets[0].GetCurve().CircleParams.__setitem__(1, .004),
    lambda s: s.displays[-1].row.update(prefix="1×<MOD-DIAM>"),
    lambda s: s.displays[-1].row.update(value_mm=3.6),
    lambda s: s.displays[-1].GetAnnotation().targets[0].GetCurve().CircleParams.__setitem__(0, .121),
    lambda s: s.displays[-1].GetAnnotation().targets[0].GetCurve().CircleParams.__setitem__(2, .0033),
    lambda s: s.native_notes[0].update(text="stale pitch"),
    lambda s: s.native[0].update(native_value="other"),
    lambda s: s.part.file.write_bytes(b"changed"),
    lambda s: s.drw.file.write_bytes(b"changed"),
    lambda s: s.dims[0].update(nominal=False),
    lambda s: s.pdf.write_bytes(b"%PDF-changed"),
    lambda s: s.printed["technical_note_print_checks"][0].update(text="stale notes"),
    lambda s: s.printed["title_metadata_print_checks"][0].update(printed="Not AI"),
    lambda s: s.printed["title_metadata_print_checks"][1].update(printed="OTHER-PART"),
])
def test_incomplete_or_changed_evidence_never_passes(scene, alter):
    alter(scene)
    with pytest.raises((OpFailed, CadError, ValueError)):
        scene.run()


def test_changed_on_close_does_not_publish(scene):
    original = scene.adapter.project_part_review

    @contextmanager
    def changed(drawing, references):
        with original(drawing, references) as review:
            yield review
        drawing.write_bytes(b"changed on close")

    scene.adapter.project_part_review = changed
    with pytest.raises(CadError, match="changed native finger pair"):
        scene.run()


@pytest.mark.parametrize("target,fault", [
    ("overall_x", "hidden"), ("overall_y", "shift"), ("overall_z", "wrong"),
    ("X0", "missing"), ("X1", "reverse"), ("X2", "wrong"), ("Y0", "duplicate"), ("Y1", "hidden"),
])
def test_matching_hash_and_same_page_decoy_cannot_rescue_bad_dimension(scene, target, fault):
    scene.printed["sha256"] = _pdf(scene.pdf, target, fault)
    with pytest.raises(ValueError, match="overall_|ord:top"):
        scene.run()


def test_displayed_text_cannot_disagree_with_associative_value(scene):
    data = _display_data("X2")
    data.GetTextAtIndex = lambda _: "140.0"
    scene.displays[2].GetDisplayData = lambda: data
    with pytest.raises(OpFailed, match="unexpected dimension display"):
        scene.run()


def test_two_zero_datums_cannot_share_one_printed_mark(scene):
    scene.displays[3].GetDisplayData = scene.displays[0].GetDisplayData
    with pytest.raises(ValueError, match="reused"):
        scene.run()


def test_changed_pdf_after_reading_glyphs_never_passes(scene, monkeypatch):
    from cadmcp.adapters.solidworks import pitch_print
    verify = pitch_print.verify_print

    def replace(path, labels, digest):
        result = verify(path, labels, digest)
        _pdf(path, "overall_x", "hidden")
        return result

    monkeypatch.setattr(pitch_print, "verify_print", replace)
    with pytest.raises(CadError, match="changed PDF"):
        scene.run()


def test_diameter_as_printed_geometry(scene):
    scene.printed["sha256"] = _pdf(scene.pdf, mount="strokes")
    data = _display_data("Dia")
    data.GetTextAtIndex = lambda _: "2×3.4 通"
    scene.displays[-1].GetDisplayData = lambda: data
    proof = scene.run()["mount_print_check"]
    assert proof["symbol"]["kind"] == "strokes" and proof["number"] == "3.4" and proof["quantity"] == 2
    assert proof["quantity_boxes_mm"][-1][2] < proof["symbol"]["bounds_mm"][0]
    assert proof["symbol"]["bounds_mm"][2] < proof["number_boxes_mm"][0][0]
    assert proof["number_boxes_mm"][-1][2] < proof["through_bounds_mm"][0]


@pytest.mark.parametrize("fault", ["count", "value", "far", "missing", "blank", "slash", "circle", "covered"])
def test_diameter_rejects_incomplete_or_displaced_symbol_and_text(scene, fault):
    scene.printed["sha256"] = _pdf(scene.pdf, mount=fault)
    with pytest.raises(CadError, match="Mounts:"):
        scene.run()
