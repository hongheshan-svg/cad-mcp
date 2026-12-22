"""Reopen only the generated pivot, compare its exported solid, then inspect the saved sheet."""
import hashlib
import math
from pathlib import Path

from ...changeset import _sha256
from ...ir.part import PartSpec
from ...learn.arc_slot import _body
from ...learn.step_change import _difference
from ...learn.step_pair import _mounted
from .bend_readback import _isolated, _markers
from .executor import MM, SwExecutor, release_document_references
from .pivot_review import _check, capture_dimensions, compile_pivot_review, replay_pivot, verify_saved
from .plate import _exact_box


def check(plan, stages, names, *, recompile=False):
    from .review_run import compile_stages

    _check(plan)
    if recompile:
        # A digest of caller-supplied operations alone would not bind them to IR.
        fresh = compile_pivot_review(PartSpec.model_validate(plan["spec"]),
                                     source_sha256=plan["source_sha256"], revision=plan["revision"],
                                     drawing_pm_mm=plan["drawing_pm_mm"])
        if fresh["plan_sha256"] != plan["plan_sha256"]:
            raise ValueError("pivot review differs from a fresh compilation")
    expected, files = compile_stages(plan)
    if names != files or stages != expected:
        raise ValueError("pivot operations or filenames changed")


def check_digest(path, expected):
    if path.is_symlink() or not path.is_file() or not path.stat().st_size or _sha256(path) != expected:
        raise ValueError(f"pivot review file changed: {path.name}")


def check_current(adapter, ex, path, proof):
    _isolated(adapter, ex, path, proof["configuration"])
    check_digest(path, proof["part_sha256"])


def _features(ex, model):
    features = {}
    for name, kind in (("PivotBlank", "Revolution"), ("PivotBore", "RevCut")):
        feat = ex._qi(model.FeatureByName(name), "Feature")
        if (feat is None or feat.Name != name or feat.GetTypeName2() != kind
                or list(feat.IsSuppressed2(ex._k("swThisConfiguration", 1), None) or ()) != [False]):
            raise ValueError(f"missing or inactive pivot feature: {name}")
        code = feat.GetErrorCode2()
        data = ex._qi(feat.GetDefinition(), "RevolveFeatureData2")
        if ((code[0] if isinstance(code, tuple) else code) != 0 or not data or data.IsThinFeature()
                or bool(data.IsBossFeature()) != (kind == "Revolution")
                or not math.isclose(data.GetRevolutionAngle(True), math.tau, abs_tol=1e-7, rel_tol=0)):
            raise ValueError(f"pivot feature changed: {name}")
        features[name] = kind
    return features


def reopen(adapter, ex, path, plan, guard):
    guard()
    _check(plan)
    if path != ex.out_dir/plan["drawing"]["model"] or path.is_symlink():
        raise ValueError("unexpected pivot file")
    digest = _sha256(path)
    props = plan["operations"][2]["args"]["properties"]
    _markers(ex.model, props)
    config = _isolated(adapter, ex, path)
    check_digest(path, digest)
    guard()
    if _isolated(adapter, ex, path) != config:
        raise ValueError("pivot configuration changed before unload")
    release_document_references(ex)
    adapter.unload_generated([path])
    guard()
    if adapter.sw.GetDocumentCount() or adapter._open_documents():
        raise ValueError("pivot did not unload into an empty desktop")
    check_digest(path, digest)
    ex.op_open_document(str(path), readonly=True, configuration=config)
    guard()
    _isolated(adapter, ex, path, config)
    _markers(ex.model, props)
    model = ex._qi(ex.model, "PartDoc")
    features = _features(ex, model)
    bodies = model.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise ValueError("expected one solid pivot")
    bounds = [v/MM for v in _exact_box(ex, bodies[0])]
    outer = plan["profiles"]["outer"]
    r, h = max(p[1] for p in outer), outer[-1][0]
    if not math.dist(bounds, [-h, -r, -r, h, r, r]) <= 1e-5:
        raise ValueError("pivot extents changed")
    mass = ex.op_verify_port_body(volume_mm3=plan["volume_mm3"], center_mm=plan["center_mm"])
    proof = dict(status="verified", readonly=True, configuration=config, part_sha256=digest,
                 source_sha256=plan["source_sha256"], spec_sha256=plan["spec_sha256"],
                 solid_count=1, bounds_mm=bounds, features=features, **mass)
    guard()
    check_current(adapter, ex, path, proof)
    return proof


def check_export(adapter, ex, plan, part, step, guard, result):
    guard()
    check_current(adapter, ex, part, result["pivot_readback"])
    if step.exists() or step.is_symlink():
        raise ValueError("pivot STEP already exists")
    ex.export_copy(step, "step")
    guard()
    check_current(adapter, ex, part, result["pivot_readback"])
    if step.is_symlink() or not step.is_file():
        raise ValueError("missing pivot STEP")
    data = step.read_bytes()
    proof = dict(file=str(step), sha256=hashlib.sha256(data).hexdigest(), review_to_ir=plan["review_to_ir"])
    result["step_readback"] = proof
    body, extra = _body(data, "Z")
    if extra:
        raise ValueError("pivot STEP contains extra shells")
    actual = _mounted(body, plan["review_to_ir"][:3])
    proof["difference"] = _difference(replay_pivot(plan), actual)
    if not proof["difference"]["same_solid"]:
        raise ValueError("exported pivot differs from the planned solid")
    guard()
    check_digest(step, proof["sha256"])


class _CheckedPrint:
    """Insert a guard between the standard export operation's reopen and PDF write."""
    run = SwExecutor.run
    op_export = SwExecutor.op_export

    def __init__(self, ex, verify):
        self._ex = ex
        self._verify = verify

    def __getattr__(self, name):
        return getattr(self._ex, name)

    def _reopen_saved_drawing(self):
        self._ex._reopen_saved_drawing()
        self._verify()


def draw(adapter, ex, plan, ops, out, paths, guard, result):
    part, drawing, pdf = paths
    proof = result["pivot_readback"]

    def run(batch, executor=ex):
        guard()
        _check(plan)
        check_digest(part, proof["part_sha256"])
        check_digest(part.with_suffix(".step"), result["step_readback"]["sha256"])
        # SwExecutor.run restarts operation indices but reuses its log list.
        # Give each checkpoint its own file and a matching index sequence.
        stage = result["stage"]
        log = out / (stage+".oplog.json")
        if log.exists() or log.is_symlink():
            raise ValueError("pivot log already exists: "+log.name)
        ex.log = []
        receipt = executor.run(batch, out, stage)
        if receipt["status"] != "ok":
            failure = next((entry["error"] for entry in reversed(ex.log) if entry.get("error")), "operation failed")
            raise ValueError(f"pivot {stage}: {failure}, inspect {log.name}")
        guard()
        return receipt

    run(ops[:-2])
    capture_dimensions(ex, plan)
    result["pivot_bindings"] = ex.readback["pivot_bindings"]
    result["stage"] = "save_drawing"
    if (adapter.sw.GetDocumentCount() != 2 or ex.model.GetPathName()
            or set(adapter._open_documents()) != {part} or drawing.exists() or drawing.is_symlink()):
        raise ValueError("pivot drawing is no longer an isolated new document")
    run(ops[-2:-1])
    if (ex.saved_path != drawing or not drawing.is_file() or drawing.is_symlink()
            or Path(ex.model.GetPathName()).resolve() != drawing or ex.model.GetSaveFlag()
            or adapter.sw.GetDocumentCount() != 2 or set(adapter._open_documents()) != {part, drawing}
            or pdf.exists() or pdf.is_symlink()):
        raise ValueError("pivot drawing or PDF destination changed")
    digest = result["drawing_sha256"] = _sha256(drawing)
    result["saved"]["drawing"] = str(drawing)
    result["stage"] = "reopen_drawing"

    def before_print():
        guard()
        check_digest(drawing, digest)
        saved = verify_saved(ex, plan, part, proof["configuration"])
        if saved["part_sha256"] != proof["part_sha256"] or saved["drawing_sha256"] != digest:
            raise ValueError("pivot drawing or source replaced")
        result["drawing_readback"] = saved
        guard()
        if (pdf.exists() or pdf.is_symlink() or adapter.sw.GetDocumentCount() != 2
                or set(adapter._open_documents()) != {part, drawing}):
            raise ValueError("pivot drawing no longer isolated or PDF destination changed")
        check_digest(part, proof["part_sha256"])
        check_digest(drawing, digest)
        check_digest(part.with_suffix(".step"), result["step_readback"]["sha256"])

    receipt = run(ops[-1:], _CheckedPrint(ex, before_print))
    check_digest(drawing, digest)
    if "drawing_readback" not in result or ex.model.GetSaveFlag() or not ex.model.IsOpenedReadOnly():
        raise ValueError("missing or changed pivot drawing after print")
    return receipt
