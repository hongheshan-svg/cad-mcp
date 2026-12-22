"""Offline closed-document boundary, using the actual compiled bend and measurements."""
import copy
import hashlib
import math
from types import SimpleNamespace as Obj

import pytest

pytest.importorskip("OCP")

from cadmcp.adapters.solidworks import review_run as run
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from test_sw_bend_review import trial  # noqa: F401


@pytest.mark.parametrize("fault", ["spec", "name", "source", "hold", "designer", "feature"])
def test_bend_plan_binds_part_markers_to_the_drawing(trial, fault):
    plan = copy.deepcopy(trial[2])
    rows = plan["operations"]
    props = rows[2]["args"]["properties"]
    if fault == "spec":
        plan["spec_sha256"] = "b"*64
    elif fault == "name":
        rows[-1]["args"]["name"] = "BendReview_"+"e"*24
    elif fault == "feature":
        rows[5]["args"]["feature"] = "Similar"
    else:
        props[dict(source="CADMCP_SOURCE_SHA256", hold="CADMCP_REVIEW", designer="Designer")[fault]] = "x"
    with pytest.raises(ValueError, match="binding mismatch"):
        run.compile_stages(plan)


@pytest.mark.parametrize("fault", [
    "ok", "wrong_trial", "user_file", "dirty", "different_path", "wrong_owner", "locked", "memory", "second_sw",
    "host_changed", "not_closed", "swapped", "other_open", "configuration", "writable", "reopen_dirty",
    "spec", "source", "arc", "designer", "hold", "linked", "expression", "cached", "missing", "imported",
    "suppressed", "feature_error", "angle", "thin", "cut", "body_count", "positive_z", "extent",
    "volume", "center", "nan", "during_readback", "after_drawing", "after_unload",
])
def test_reopen_only_this_clean_part_then_measure_before_drawing(tmp_path, monkeypatch, trial, fault):
    stages, names = run.compile_stages(copy.deepcopy(trial[2]))
    part, sheet, pdf = [tmp_path / n for n in names]
    part_ops = stages[0]
    properties = part_ops[2].args["properties"]
    revolve = part_ops[5].args
    expected = part_ops[-2].args
    bounds = list(revolve["bend"]["bounds_mm"])
    center = list(expected["center_mm"])
    volume = expected["volume_mm3"]
    if fault == "positive_z":
        bounds[2], bounds[5] = -bounds[5], -bounds[2]
    if fault == "extent":
        bounds[0] += .05
    if fault == "center":
        center[1] -= .1
    if fault == "nan":
        center[2] = math.nan
    if fault == "volume":
        volume *= .99

    def mass(density):
        assert density == 1
        if fault == "during_readback":
            part.write_bytes(b"changed")
        return (*(c/1000 for c in center), volume/1e9)

    body = Obj(GetExtremePoint=lambda *args: (True, *[bounds[i+3*(v > 0)]/1000
                                                      for i, v in enumerate(args[:3])]),
               GetMassProperties=mass)
    definition = Obj(IsBossFeature=lambda: fault != "cut", IsThinFeature=lambda: fault == "thin",
                     GetRevolutionAngle=lambda first: math.radians(revolve["angle"]+int(fault == "angle")))
    feature = Obj(Name="BendArc", GetTypeName2=lambda: "Imported" if fault == "imported" else "Revolution",
                  GetDefinition=lambda: definition, IsSuppressed2=lambda *_: [fault == "suppressed"],
                  GetErrorCode2=lambda: (int(fault == "feature_error"), False))
    identity = dict(pid=42, started="old", revision="32.5")
    calls, resident = [], {}
    ex = SwExecutor.__new__(SwExecutor)
    ex._k = lambda name, default: default
    ex._qi = lambda obj, name: obj
    ex.pythoncom = Obj()
    ex.readback = {}

    def document(reopened):
        def get(key, cached):
            assert not cached
            value = properties[key]
            if reopened:
                changed = dict(spec="CADMCP_SPEC_SHA256", source="CADMCP_SOURCE_SHA256",
                               arc="CADMCP_ARC_SHA256", designer="Designer", hold="CADMCP_REVIEW")
                if changed.get(fault) == key:
                    value = "changed"
                return (0 if fault == "cached" else 2, "formula" if fault == "expression" else value,
                        value, True, fault == "linked")
            return (2, "old" if fault == "wrong_owner" else value, value, True, False)

        other = fault == ("other_open" if reopened else "different_path")
        config = "wrong" if reopened and fault == "configuration" else "Original"
        return Obj(GetTitle=lambda: part.name, GetPathName=lambda: str(tmp_path/"other" if other else part),
                   GetSaveFlag=lambda: fault == ("reopen_dirty" if reopened else "dirty"),
                   ConfigurationManager=Obj(ActiveConfiguration=Obj(Name=config)),
                   Extension=Obj(CustomPropertyManager=lambda _: Obj(Get6=get)),
                   IsOpenedReadOnly=lambda: reopened and fault != "writable",
                   GetBodies2=lambda *_: [body]*(2 if fault == "body_count" else 1),
                   FeatureByName=lambda n: feature if n == "BendArc" and fault != "missing" else None)

    def execute(ops, folder, label):
        calls.append(label)
        if label == "part":
            ex.saved_path = part
            part.write_bytes(b"saved")
            ex.model = resident[part] = document(False)
            if fault == "user_file":
                resident[tmp_path/"user.SLDPRT"] = Obj()
        else:
            assert ex.saved_path == part and ex.model.IsOpenedReadOnly()
            ex.saved_path = sheet
            ex.model = resident[sheet] = Obj(GetSaveFlag=lambda: False)
            sheet.write_bytes(b"sheet")
            pdf.write_bytes(b"pdf")
            ex.readback["drawing_pdf_inspection"] = dict(sha256=hashlib.sha256(b"pdf").hexdigest(),
                                                         planned_note_check=dict(status="verified"))
            if fault == "after_drawing":
                part.write_bytes(b"changed")
        return dict(status="ok")

    def unload(paths):
        assert ex.model is None
        assert paths == ([sheet, part] if sheet.exists() else [part])
        calls.append("unload")
        if fault != "not_closed":
            for path in paths:
                resident.pop(path)
        if fault == ("after_unload" if sheet.exists() else "swapped"):
            part.write_bytes(b"changed")

    def reopen(path, readonly, configuration):
        assert not resident and ex.model is None and path == str(part)
        assert readonly is True and configuration == "Original"
        calls.append("open")
        ex.model = resident[part] = document(True)

    def connect(version, recovery_host):
        assert identity == recovery_host and version == "2024"
        return Obj(sw=Obj(GetDocumentCount=lambda: len(resident), CommandInProgress=False),
                   _executor=lambda: ex, _open_documents=lambda: resident, unload_generated=unload,
                   project_host_identity=lambda: identity,
                   project_connection_identity=lambda: {} if fault == "host_changed" else identity)

    def headroom(n):
        assert n == 4096
        if fault == "memory" and calls:
            raise ValueError("low memory")

    ex.run, ex.op_open_document = execute, reopen
    monkeypatch.setattr(run, "SolidWorksAdapter", connect)
    monkeypatch.setattr(run, "require_headroom", headroom)
    monkeypatch.setattr(run, "cad_processes", lambda: {42: "sldworks.exe", 85: "xtop.exe"} if fault != "second_sw" else
                        {42: "sldworks.exe", 99: "sldworks.exe"})
    monkeypatch.setattr(run, "_desktop_lock_state", lambda _: "locked" if fault == "locked" and calls
                        else "unlocked")
    result = dict(product_sha256="changed" if fault == "wrong_trial" else trial[1]["product_sha256"],
                  spec_sha256=trial[2]["spec_sha256"], arc_sha256=trial[2]["arc_sha256"])
    args = stages, names, identity, tmp_path, result
    if fault == "ok":
        run.execute_stages(*args)
        assert calls == ["part", "unload", "open", "drawing", "unload"] and not resident
        proof = result["bend_readback"]
        assert proof["part_sha256"] == hashlib.sha256(b"saved").hexdigest()
        assert proof["readonly"] and proof["configuration"] == "Original"
        assert proof["feature"]["angle_deg"] == pytest.approx(revolve["angle"])
        assert proof["volume_mm3"] == pytest.approx(volume)
        assert proof["bounds_mm"] == pytest.approx(bounds)
        assert proof["center_mm"] == pytest.approx(center)
        assert proof["direction"] == "-Z" and proof["status"] == "verified"
        return
    with pytest.raises((ValueError, OpFailed)):
        run.execute_stages(*args)
    if fault == "wrong_trial":
        assert not calls
    elif fault in {"after_drawing", "after_unload"}:
        assert result["stage"] == "unload"
    else:
        assert result["stage"] == "reopen_part" and not sheet.exists() and not pdf.exists()
        assert "bend_readback" not in result
        if fault in {"user_file", "dirty", "different_path", "wrong_owner", "locked",
                     "memory", "second_sw", "host_changed"}:
            assert calls == ["part"]
        elif fault in {"not_closed", "swapped"}:
            assert calls == ["part", "unload"]
        else:
            assert calls == ["part", "unload", "open"]
