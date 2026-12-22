import copy
import hashlib
import json
import math
from types import SimpleNamespace as Obj

import pytest

pytest.importorskip("OCP")

from OCP.BRepGProp import BRepGProp
from OCP.GProp import GProp_GProps
from OCP.TopAbs import TopAbs_SOLID

from cadmcp.adapters.solidworks import review_run
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.adapters.solidworks.pivot_review import compile_pivot_review, pivot_spec, replay_pivot, verify_saved
from cadmcp.adapters.solidworks.review_run import compile_stages
from cadmcp.learn.step_pair import _bounds, _mounted, _write_step


def spec(**changes):
    return pivot_spec(**(dict(part_no="TEST-01", title="定位环", material="S45C", diameter_mm=39.96,
                              length_mm=12, bore_mm=8.4, counterbore_mm=14., depth_mm=8.5, side="start",
                              chamfer_mm=1., diameter_deviations_mm=[-.01, .01]) | changes))


@pytest.fixture(scope="module")
def pivot():
    plan = compile_pivot_review(spec(), source_sha256="a"*64, revision="01",
                                drawing_pm_mm=dict(length=.05, depth=.1, holes=.05))
    return json.loads(json.dumps(plan, allow_nan=False))


@pytest.mark.parametrize("fault", ["ok", "wrong_kind", "not_required", "wrong_ref", "lost_tolerance"])
def test_depth_tolerance_requires_associative_horizontal_section_dimension(pivot, fault):
    target = next(t for t in pivot["drawing"]["section_layout"]["dimensions"] if t["ref"] == "pivot_depth")
    row = dict(kind="angle" if fault == "wrong_kind" else "linear", value_mm=8.5,
               nominal=True, associative=True)
    display = Obj(SetPrecision3=lambda *args: 0)

    def apply(disp, upper, lower, ref, symmetric):
        assert disp is display and (upper, lower, symmetric) == (.1, -.1, True)
        if fault != "lost_tolerance":
            row["plus_minus_mm"] = upper
        return True

    ex = Obj(views={"front": Obj()}, readback={}, _qi=lambda obj, _: obj, _k=lambda name, default: default,
             _dim_between_edges=lambda *a, **kw: display, _set_dimension_affixes=lambda *a: None,
             _native_view_dimension=lambda *a: row, _set_bilateral=apply)
    args = dict(target, view="front", required=fault != "not_required")
    if fault == "wrong_ref":
        args["ref"] = "unrelated"
    if fault == "ok":
        assert SwExecutor.op_overall_dimension(ex, **args)["plus_minus_mm"] == .1
    else:
        with pytest.raises(OpFailed):
            SwExecutor.op_overall_dimension(ex, **args)


def test_plan_and_canonical_solid(pivot):
    (part, sheet), files = compile_stages(pivot)
    assert len(files) == 3 and [o.args["cut"] for o in part if o.op == "revolve"] == [False, True]
    assert [o.args["label"] for o in sheet if o.op == "section_cut"] == ["B", "A"]
    assert part[2].args["properties"]["CADMCP_SOURCE_SHA256"] == "a"*64
    assert [o.args["value"] for o in sheet if o.op == "overall_dimension"] == [12, 14, 8.4, 39.96, 8.5]
    assert [o.args["plus_minus_mm"] for o in sheet if o.op == "overall_dimension"] == [.05, .05, .05, .01, .1]
    assert "2×C1" in "".join(sheet[-1].args["expected_notes"])
    assert pivot["profiles"]["outer"] == [[-6, 18.98], [-5, 19.98], [5, 19.98], [6, 18.98]]
    shape = replay_pivot(pivot)
    assert shape.ShapeType() == TopAbs_SOLID
    low, high = _bounds(shape)
    assert low == pytest.approx([-19.98, -19.98, 0], abs=1e-8)
    assert high == pytest.approx([19.98, 19.98, 12])
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props, True)
    assert props.Mass() == pytest.approx(13423.621609413445, abs=1e-6)
    assert props.CentreOfMass().Coord() == pytest.approx([0, 0, 6.1091724859], abs=1e-8)
    assert not pivot["production_release"] and not pivot["executed"]


def test_plain_turned_step_and_opposite_side():
    plan = compile_pivot_review(spec(diameter_mm=40, bore_mm=9, depth_mm=8, side="end",
                                     chamfer_mm=0, diameter_deviations_mm=[-.06, -.02]))
    assert plan["volume_mm3"] == pytest.approx(math.pi*(40**2*12-14**2*8-9**2*4)/4)
    assert plan["center_mm"][0] < 0
    targets = plan["drawing"]["section_layout"]["dimensions"]
    assert [t["value"] for t in targets] == [12, 9, 14, 40, 8]
    assert targets[3]["deviations"] == [-.06, -.02]
    assert targets[4]["pts"][0][0] > targets[4]["pts"][1][0]


@pytest.mark.parametrize("fault", ["shallow", "same_diameter", "unmodelled", "changed"])
def test_invalid_pivot(fault, pivot):
    with pytest.raises(ValueError):
        if fault == "shallow":
            compile_pivot_review(spec(depth_mm=1))
        elif fault == "same_diameter":
            compile_pivot_review(spec(bore_mm=14))
        elif fault == "unmodelled":
            compile_pivot_review(spec().model_copy(update=dict(surface_treatment="other")))
        else:
            plan = copy.deepcopy(pivot)
            plan["operations"][7]["args"]["points"][2][0] += 1
            replay_pivot(plan)


def _saved_drawing(tmp_path, pivot, fault, *, saved=True):
    sheet = pivot["drawing"]
    layout = sheet["section_layout"]
    model = tmp_path/sheet["model"]
    drawing = tmp_path/(model.stem+"_Review.SLDDRW")
    if not model.exists():
        model.write_bytes(b"model")
    if saved and not drawing.exists():
        drawing.write_bytes(b"drawing")
    props = pivot["operations"][2]["args"]["properties"]

    def custom(scope):
        def get(name, cached):
            value = "wrong" if fault == "hash" and name == "CADMCP_SPEC_SHA256" else props[name]
            return 2, value, value, True, False
        return Obj(Get6=get)

    extension = Obj(CustomPropertyManager=custom)
    config = Obj(ActiveConfiguration=Obj(Name="other" if fault == "active" else "built"))
    source = Obj(GetPathName=lambda: str(model if fault != "model" else tmp_path/"other"),
                 Extension=extension, GetSaveFlag=lambda: False, ConfigurationManager=config)
    views = {}
    for role in ("top", "front", "right"):
        x, y = layout[role]
        view = Obj(Name=role, ReferencedDocument=source if role == "top" else None,
                   ReferencedConfiguration="other" if role == "front" and fault == "config" else "built",
                   GetOrientationName=lambda: "*Top" if fault == "orientation" else "*Front",
                   ScaleDecimal=2 if fault == "scale" else 1, Angle=0., ModelToViewTransform=None,
                   GetOutline=lambda x=x, y=y: [(x-10)/1000, (y-20)/1000, (x+10)/1000, (y+20)/1000],
                   rows=[])
        views[role] = view
        if role != "top":
            path = layout["longitudinal" if role == "front" else "transverse"]
            label = "B" if role == "front" else "A"
            coords = [v/1000 for x, y in path for v in (x, y+int(fault == "shift"), 0)]
            section = Obj(GetLabel=lambda label=label: "X" if fault == "label" else label,
                          GetSectionView=lambda view=view: view, GetLineInfo=lambda coords=coords: coords,
                          GetPartialSection=lambda: False, GetDisplayOnlySurfaceCut=lambda: False,
                          GetReversedCutDirection=lambda: False, GetView=lambda: views["top"])
            view.GetSection = lambda section=section: section
            view.GetBaseView = lambda: Obj(Name="other") if fault == "parent" else views["top"]
    rows = views["front"].rows
    for i, target in enumerate(layout["dimensions"]):
        diameter = bool(target.get("prefix"))
        rows.append(dict(name=f"D{i}@front@doc", view="front", value_mm=target["value"],
                         nominal=fault != "override", associative=fault != "detached",
                         projected_diameter=diameter, kind="diameter" if diameter else "linear",
                         prefix=target.get("prefix", ""), suffix="",
                         plus_minus_mm=target.get("plus_minus_mm")))
    if fault == "new_dimension":
        rows[3]["name"] = "D42@front@doc"
    if fault == "wrong_count":
        rows[1]["prefix"] = "2×<MOD-DIAM>"
    if fault == "wrong_suffix":
        rows[1]["suffix"] = " THRU"
    if fault == "extra":
        rows.append(dict(rows[1]))
    if fault == "missing":
        rows.pop()
    if fault == "wrong_depth":
        rows[4]["value_mm"] -= .5
    if fault.startswith("lost_pm"):
        rows[int(fault[-1])].pop("plus_minus_mm")
    if fault == "old_fit":
        rows[3]["plus_minus_mm"] = .02
    current = Obj(GetSize=lambda: (0, .42, .297), GetProperties2=lambda: [0]*4+[1]+[0]*3)
    doc = Obj(GetPathName=lambda: str(drawing), GetSaveFlag=lambda: fault == "dirty", Extension=extension,
              GetViews=lambda: [[Obj(), views["right"], views["top"], views["front"]]],
              IsOpenedReadOnly=lambda: fault != "not_readonly", GetCurrentSheet=lambda: current)
    length = dict(role="front", view="front", id="other" if fault == "stale_length" else "D0@front")
    note = "\n".join(sheet["operations"][-1]["args"]["expected_notes"])
    ex = Obj(model=doc, saved_path=drawing, readback=dict(overall_dimension_bindings=dict(overall_x=length)),
             math=Obj(CreatePoint=lambda p: Obj(MultiplyTransform=lambda _: Obj(ArrayData=(.125+p[0], .104+p[1])))),
             _qi=lambda obj, kind: obj, _native_view_dimensions=lambda v: list(v.rows),
             op_count_dangling=lambda **kwargs: None,
             drawing_technical_notes=lambda: [dict(page=1, text=note+"!" if fault == "notes" else note)])
    ex.readback["pivot_bindings"] = {t["ref"]: dict(view="front", id=f"D{i}@front")
                                     for i, t in enumerate(layout["dimensions"])}
    return ex, model


@pytest.mark.parametrize("fault", ["ok", "model", "config", "active", "dirty", "not_readonly", "hash",
                                   "orientation", "label", "parent", "scale", "shift", "extra", "missing",
                                   "wrong_depth", "stale_length", "old_fit", "detached", "override", "notes",
                                   "lost_pm0", "lost_pm1", "lost_pm2", "lost_pm3", "lost_pm4",
                                   "new_dimension", "wrong_count", "wrong_suffix"])
def test_cold_reopen_uses_no_cached_views(tmp_path, pivot, fault):
    ex, model = _saved_drawing(tmp_path, pivot, fault)
    if fault == "ok":
        result = verify_saved(ex, pivot, model, "built")
        assert result["status"] == "verified" and len(result["dimensions"]) == 5
        assert result["dimensions"]["pivot_od"]["plus_minus_mm"] == .01
        assert result["sections"]["front"]["label"] == "B"
    else:
        with pytest.raises((OpFailed, ValueError)):
            verify_saved(ex, pivot, model, "built")


@pytest.fixture(scope="module")
def export(pivot):
    return _write_step(_mounted(replay_pivot(pivot), pivot["ir_to_review"][:3]))


@pytest.mark.parametrize("fault", [
    "ok", "no_plan", "old_operations", "other_output", "used", "dirty_part", "foreign", "locked",
    "swapped", "new_host", "wrong_config", "writable", "wrong_spec", "noncut", "suppressed",
    "angle", "body_count", "bounds", "volume", "center", "old_step", "reversed_step", "changed_step",
    "wrong_depth", "changed_drawing", "wrong_pdf", "after_release", "new_dimension", "wrong_count",
    "wrong_suffix", "pre_save_id", "late_pdf", "late_foreign", "stale_printed_notes", "existing_log",
])
def test_guarded_run(tmp_path, pivot, export, monkeypatch, fault):
    stages, names = compile_stages(pivot)
    part, sheet, pdf = [tmp_path/n for n in names]
    identity = dict(pid=14, started="test", revision="32.5")
    calls, resident, result = [], {}, {}
    props = pivot["operations"][2]["args"]["properties"]
    if fault == "old_operations":
        stages = copy.deepcopy(stages)
        stages[0][5].args["angle"] = 350
    if fault == "other_output":
        names[-1] = "previous.pdf"
    if fault == "used":
        pdf.write_bytes(b"previous")
    ex = SwExecutor.__new__(SwExecutor)
    ex._k = lambda key, default: default
    ex._qi = lambda obj, name: obj
    ex.readback = {}
    ex.pythoncom = Obj()

    def feature(name):
        boss = name == "PivotBlank"
        kind = "Revolution" if boss or fault == "noncut" else "RevCut"
        definition = Obj(IsThinFeature=lambda: False, IsBossFeature=lambda: boss,
                         GetRevolutionAngle=lambda _: math.pi if fault == "angle" else math.tau)
        return Obj(Name=name, GetTypeName2=lambda: kind, GetDefinition=lambda: definition,
                   GetErrorCode2=lambda: (0, False), IsSuppressed2=lambda *_: [fault == "suppressed"])

    def opened(readonly):
        def get(key, cached):
            value = "other" if readonly and fault == "wrong_spec" else props[key]
            return 2, value, value, True, False

        config = "other" if readonly and fault == "wrong_config" else "built"
        bounds = [-6, -19.98, -19.98, 6, 19.98, 19.98]
        bounds[0] += int(fault == "bounds")
        cx = pivot["center_mm"][0] + int(fault == "center")
        volume = pivot["volume_mm3"] + int(fault == "volume")
        body = Obj(GetExtremePoint=lambda *a: (True, *[bounds[i+3*(n > 0)]/1000 for i, n in enumerate(a[:3])]),
                   GetMassProperties=lambda _: (cx/1000, 0., 0., volume/1e9))
        return Obj(GetTitle=lambda: part.name, GetPathName=lambda: str(part), GetSaveFlag=lambda: fault == "dirty_part",
                   ConfigurationManager=Obj(ActiveConfiguration=Obj(Name=config)),
                   Extension=Obj(CustomPropertyManager=lambda _: Obj(Get6=get)),
                   IsOpenedReadOnly=lambda: readonly and fault != "writable", FeatureByName=feature,
                   GetBodies2=lambda *_: [body]*(2 if fault == "body_count" else 1))

    def run(ops, out, label):
        ex.out_dir = out
        if label == "part":
            calls.append("part")
            part.write_bytes(b"model")
            ex.log = [dict(i=0, op="previous")]
            ex.model = resident[part] = opened(False)
            ex.saved_path = part
            if fault == "foreign":
                resident[tmp_path/"user"] = Obj()
        elif ops[0].op == "new_drawing":
            calls.append("new")
            ex.model = Obj(GetPathName=lambda: "")
            pending, _ = _saved_drawing(tmp_path, pivot, "new_dimension" if fault == "pre_save_id" else "ok",
                                        saved=False)
            ex.views = {"front": pending.model.GetViews()[0][-1]}
            ex._native_view_dimensions = pending._native_view_dimensions
            ex.readback.update(overall_dimension_bindings=pending.readback["overall_dimension_bindings"])
            if fault == "existing_log":
                (out/"save_drawing.oplog.json").write_bytes(b"user")
        elif ops[0].op == "save_as":
            calls.append("save")
            sheet.write_bytes(b"drawing")
            ex.model = resident[sheet] = Obj(GetPathName=lambda: str(sheet), GetSaveFlag=lambda: False)
            ex.saved_path = sheet
        if label != "part":
            for op in ops:
                setattr(ex, "op_"+op.op, lambda **kwargs: {})
            return SwExecutor.run(ex, ops, out, label)
        return dict(status="ok")

    def reopen_sheet():
        calls.append("reopen")
        cold, _ = _saved_drawing(tmp_path, pivot, fault)
        ex.views = {}
        ex.__dict__.update({k: v for k, v in vars(cold).items() if k != "readback"})
        resident[sheet] = ex.model
        if fault == "changed_drawing":
            sheet.write_bytes(b"changed")
        if fault == "late_pdf":
            pdf.write_bytes(b"user")
        if fault == "late_foreign":
            resident[tmp_path/"other"] = Obj()

    def reopen(path, readonly, configuration):
        assert path == str(part) and not resident and ex.model is None and readonly and configuration == "built"
        calls.append("open")
        ex.model = resident[part] = opened(True)
        if fault == "old_step":
            part.with_suffix(".step").write_bytes(b"user")

    def export_copy(path, fmt, **kwargs):
        if fmt == "pdf":
            calls.append("print")
            assert result["drawing_readback"]["status"] == "verified"
            assert kwargs["inspect_notes"] and kwargs["expected_notes"]
            notes = "\n".join(kwargs["expected_notes"])
            pdf.write_bytes(b"other" if fault == "wrong_pdf" else b"pdf")
            return dict(sha256=hashlib.sha256(b"pdf").hexdigest(),
                        technical_note_print_checks=[dict(status="verified", page=1,
                        text="old" if fault == "stale_printed_notes" else notes)])
        assert fmt == "step" and ex.model.IsOpenedReadOnly()
        calls.append("step")
        if fault == "reversed_step":
            wrong = compile_pivot_review(spec(side="end"))
            path.write_bytes(_write_step(_mounted(replay_pivot(wrong), wrong["ir_to_review"][:3])))
        else:
            path.write_bytes(export)

    def unload(paths):
        assert ex.model is None and paths == ([sheet, part] if sheet.exists() else [part])
        calls.append("unload")
        for path in paths:
            resident.pop(path)
        if fault == ("after_release" if sheet.exists() else "swapped"):
            part.write_bytes(b"changed")

    def connect(version, recovery_host):
        assert version == "2024" and recovery_host == identity
        calls.append("attach")
        return Obj(_executor=lambda: ex, project_host_identity=lambda: identity,
                   project_connection_identity=lambda: {} if fault == "new_host" and "unload" in calls else identity,
                   sw=Obj(GetDocumentCount=lambda: len(resident)+int(calls[-1] == "new"), CommandInProgress=False),
                   _open_documents=lambda: resident, unload_generated=unload)

    def lock(pid):
        if fault == "changed_step" and "step_readback" in result:
            part.with_suffix(".step").write_bytes(b"changed")
        return "locked" if fault == "locked" and "part" in calls else "unlocked"

    ex.run, ex.op_open_document, ex.export_copy = run, reopen, export_copy
    ex._reopen_saved_drawing = reopen_sheet
    monkeypatch.setattr(review_run, "SolidWorksAdapter", connect)
    monkeypatch.setattr(review_run, "_desktop_lock_state", lock)
    monkeypatch.setattr(review_run, "require_headroom", lambda _: None)
    monkeypatch.setattr(review_run, "cad_processes", lambda: {14: "sldworks.exe"})
    args = stages, names, identity, tmp_path, result
    if fault == "ok":
        review_run.execute_stages(*args, pivot=pivot)
        assert not resident and calls == ["attach", "part", "unload", "open", "step", "new", "save",
                                          "reopen", "print", "unload"]
        for label, batch in zip(("drawing", "save_drawing", "reopen_drawing"),
                                (stages[1][:-2], stages[1][-2:-1], stages[1][-1:]), strict=True):
            log = json.loads((tmp_path/(label+".oplog.json")).read_text("utf-8"))
            assert [entry["op"] for entry in log] == [op.op for op in batch]
            assert [entry["i"] for entry in log] == list(range(len(batch)))
        assert result["step_readback"]["difference"]["same_solid"]
        assert len(result["drawing_readback"]["dimensions"]) == 5
        assert result["pivot_bindings"]["pivot_od"] == dict(view="front", id="D3@front")
        assert result["pivot_readback"]["configuration"] == "built"
        assert result["drawing_readback"]["drawing_sha256"] == result["drawing_sha256"]
        return
    with pytest.raises((ValueError, OpFailed)):
        review_run.execute_stages(*args, pivot=None if fault == "no_plan" else pivot)
    if fault in {"no_plan", "old_operations", "other_output", "used"}:
        assert not calls
    elif fault in {"dirty_part", "foreign", "locked"}:
        assert calls == ["attach", "part"]
    elif fault in {"swapped", "new_host"}:
        assert calls[-1] == "unload" and "open" not in calls
    elif fault in {"wrong_pdf", "stale_printed_notes"}:
        assert calls[-1] == "print"
    elif fault in {"wrong_depth", "changed_drawing", "new_dimension", "wrong_count", "wrong_suffix",
                   "pre_save_id", "late_pdf", "late_foreign"}:
        assert calls[-1] == "reopen" and "print" not in calls
        if fault == "late_pdf":
            assert pdf.read_bytes() == b"user"
        else:
            assert not pdf.exists()
        report, = json.loads((tmp_path/"reopen_drawing.oplog.json").read_text("utf-8"))
        assert not report["ok"] and report["op"] == "export"
        assert result["saved"]["drawing"] == str(sheet) and "pdf" not in result["saved"]
    elif fault == "existing_log":
        assert calls[-1] == "new" and (tmp_path/"save_drawing.oplog.json").read_bytes() == b"user"
    elif fault == "after_release":
        assert not resident and calls[-1] == "unload"
    else:
        assert "new" not in calls
        if fault == "reversed_step":
            assert not result["step_readback"]["difference"]["same_solid"]
