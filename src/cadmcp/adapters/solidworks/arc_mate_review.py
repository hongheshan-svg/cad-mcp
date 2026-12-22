"""Compile a screened arc mate and compare both SW instructions and SW output with its trial."""
import base64
import hashlib
import inspect
import json
import math
from dataclasses import dataclass

from ...detailing import plan_part_drawing
from ...ir import DrawingSpec, PartSpec
from ...ir.resolve import ResolvedPart, resolve_part
from ...learn.arc_slot import _body
from ...learn.step_change import _difference
from ..native import NativeOp
from .compile import compile_model_drawing, compile_part
from .executor import SwExecutor


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _fingerprint(value):
    return _sha(json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode())


def _operations(stages):
    return _fingerprint([[op.to_dict() for op in ops] for ops in stages])


def _replay(ops):
    """Recreate through cuts in SW sketch order, independently of resolved hole positions."""
    from ...learn.arc_mate import _vertical
    from ...learn.channel_export import _solid
    from ...learn.slot_bridge import _box
    from ...learn.step_change import _cut_shape

    shapes = [op for op in ops if op.op in {
        "sketch_on_plane", "sketch_center_rectangle", "extrude_boss",
        "sketch_on_face", "sketch_circles", "extrude_cut"}]
    if [op.op for op in shapes] != (["sketch_on_plane", "sketch_center_rectangle", "extrude_boss"]
                                    + ["sketch_on_face", "sketch_circles", "extrude_cut"] * 2):
        raise ValueError("unexpected arc mate feature sequence")
    plane, rect, base, *cuts = [op.args for op in shapes]
    if (plane["plane"] != "Front Plane" or rect["sketch"] != plane["sketch"]
            or base["sketch"] != plane["sketch"] or base.get("mid_plane")):
        raise ValueError("unexpected arc mate base")
    x, y = rect["center"]
    w, h, t = rect["width"]/2, rect["height"]/2, base["depth"]
    body = _box(x-w, x+w, y-h, y+h, 0., t)
    for name, i in (("Pass", 0), ("Fasten", 3)):
        face, circles, cut = cuts[i:i+3]
        if (face["face"] != "top" or face["plane_coord"] != t or cut["end"] != "through_all"
                or cut["feature"] != name or not face["sketch"] == circles["sketch"] == cut["sketch"]):
            raise ValueError("inconsistent arc mate bore instructions")
        for u, v, z in circles["points"]:
            if z != t:
                raise ValueError("unexpected arc mate bore plane")
            cutter = _vertical((u, v), circles["diameter"]/2, -1., t+1.)
            body = _solid(_cut_shape(body, cutter))
    return body


def _compare(reference, candidate):
    original, extra = _body(reference, "Z")
    trial, shells = _body(candidate, "Z")
    if extra or shells:
        raise ValueError("unexpected loose shells in arc mate")
    return _difference(original, trial)


def _check_table(part, drawing):
    """A plausible annotation at the right position can still describe the wrong tap."""
    holes = dict(drawing["holes"])
    labels = {tag: size for tag, _, _, size in drawing["table"]["rows"]}
    for group in part.holes:
        for inst in group.instances:
            tags = [tag for tag, entry in holes.items() if math.dist(entry["center_mm"], inst.xyz) < 1e-5
                    and abs(entry["radius_mm"]*2-group.drill) < 1e-5]
            if len(tags) != 1:
                raise ValueError("missing or ambiguous projected arc mate bore")
            tag, = tags
            size = labels[tag]
            if group.type == "tapped":
                if size != group.size_label+"-6H 通":
                    raise ValueError("wrong arc mate thread in hole table")
            elif (not size.startswith("Φ") or not size.endswith(" 通")
                  or not math.isclose(float(size[1:-2]), group.drill, abs_tol=1e-6, rel_tol=0)):
                raise ValueError("wrong arc mate passage in hole table")
            del holes[tag]
    if holes:
        raise ValueError("unexpected extra arc mate hole")


@dataclass
class ArcReview:
    part: ResolvedPart
    stages: list[list[NativeOp]]
    drawing: dict
    reference: bytes
    manifest: dict

    def check(self, stages, names):
        expected = [self.part.name+suffix for suffix in (".SLDPRT", "_DRW.SLDDRW", "_DRW.pdf")]
        if (stages is not self.stages or _operations(stages) != self.manifest["operations_sha256"]
                or names != self.manifest["files"] or names != expected
                or _fingerprint(self.drawing) != self.manifest["drawing_plan_sha256"]
                or _sha(self.reference) != self.manifest["plate_sha256"]):
            raise ValueError("arc mate review changed after compilation")

    def check_export(self, ex, path, result):
        if path.exists() or path.is_symlink():
            raise ValueError("arc mate STEP target already exists")
        ex.export_copy(path, "step")
        if path.is_symlink() or not path.is_file():
            raise ValueError("missing generated arc mate STEP")
        data = path.read_bytes()
        proof = dict(sha256=_sha(data), reference_sha256=self.manifest["plate_sha256"], file=str(path))
        result["step_readback"] = proof
        proof["difference"] = _compare(self.reference, data)
        if not proof["difference"]["same_solid"]:
            raise ValueError("exported SW plate differs from the selected trial")

    def draw(self, adapter, ex, out, paths, guard, result):
        from ...changeset import _sha256
        from ...pdf_delivery import verify_title_metadata_print
        from .arc_mate_drawing import verify
        from .arc_mate_readback import check_digest

        model, drawing, pdf = paths
        proof = result["arc_mate_readback"]
        config = proof["configuration"]
        ops = self.stages[1]

        def run(batch):
            guard()
            check_digest(model, proof["part_sha256"])
            receipt = ex.run(batch, out, "drawing")
            if receipt["status"] != "ok":
                raise ValueError("arc mate drawing failed, inspect drawing.oplog.json")
            guard()
            return receipt

        run(ops[:-2])
        result["stage"] = "check_drawing"
        baseline = verify(ex, self.drawing, model, config)
        result["drawing_before_save"] = baseline
        if (ex.model.GetPathName() or adapter.sw.GetDocumentCount() != 2 or drawing.exists()
                or drawing.is_symlink() or baseline["part_sha256"] != proof["part_sha256"]):
            raise ValueError("arc mate drawing is no longer an isolated new document")
        result["stage"] = "save_drawing"
        run(ops[-2:-1])
        if (ex.saved_path != drawing or not drawing.is_file() or drawing.is_symlink()
                or ex.model.GetPathName().casefold() != str(drawing).casefold()
                or ex.model.GetSaveFlag() or adapter.sw.GetDocumentCount() != 2
                or set(adapter._open_documents()) != {model, drawing} or pdf.exists() or pdf.is_symlink()):
            raise ValueError("changed document or PDF destination before drawing reopen")
        result["saved"]["drawing"] = str(drawing)
        digest = result["drawing_sha256"] = _sha256(drawing)
        result["stage"] = "reopen_drawing"
        receipt = run(ops[-1:])
        if not ex.model.IsOpenedReadOnly() or ex.model.GetSaveFlag():
            raise ValueError("drawing did not reopen cleanly read-only")
        result["drawing_readback"] = verify(ex, self.drawing, model, config, baseline=baseline)
        check_digest(drawing, digest)
        result["stage"] = "printed_title"
        metadata = ex.drawing_title_metadata_cells()
        result["title_check"] = verify_title_metadata_print(pdf, metadata, require_ai=True)
        return receipt


def compile_review(request, report):
    from .arc_mate_drawing import planned
    from .arc_mate_readback import _expected

    trial = report.get("trial")
    if (not trial or report["source_sha256"] != request.source.sha256
            or trial["key"] not in report["geometric_candidates"]
            or request.trial_key not in (None, trial["key"])
            or report["candidates"][trial["key"]]["issues"]
            or trial["production_release"] is not False):
        raise ValueError("no eligible arc mate trial")
    job = trial["job"]
    payload = request.model_dump(mode="json", exclude={
        "source": {"file"}, "built": {"file"}, "neighbors": {"__all__": {"part": {"file"}}},
        "handling": {"tools": {"__all__": {"part": {"file"}}}}})
    digest = _fingerprint([payload, trial["key"], job])
    name = "ArcMateReview_"+digest[:16]
    model = name+".SLDPRT"
    sheet = name+"_DRW"
    files = [model, sheet+".SLDDRW", sheet+".pdf"]
    spec = PartSpec.model_validate(dict(job["part"], name=name))
    drw = DrawingSpec.model_validate(dict(job["drawing"], model=name, name=sheet))
    part = resolve_part(spec)
    layout = plan_part_drawing(drw, part, frame_left_mm=25)
    layout.name = sheet
    first = compile_part(spec, part)
    thread, = [op for op in first if op.op == "cosmetic_thread"]
    thread.args["exact_rim"] = True
    _, _, mass = _expected(part)
    first.insert(-1, NativeOp("verify_port_body", mass))
    second = compile_model_drawing(layout, model, part, {}, "cut")
    stages = [first, second]
    for ops in stages:
        props, = [op.args["properties"] for op in ops if op.op == "set_custom_properties"]
        if props["PartNo"] != request.part_no:
            raise ValueError("arc mate part number mismatch")
        props.update(DesignedBy="AI", CADMCP_REVIEW="hold", CADMCP_SOURCE_SHA256=request.source.sha256,
                     CADMCP_SPEC_SHA256=digest)
    for op in second:
        if op.op == "model_view":
            if op.args["model"] != model:
                raise ValueError("arc mate drawing source mismatch")
            op.args["from_saved_part"] = True
    export = second[-1].args
    if ([op.op for op in second[-2:]] != ["save_as", "export"] or first[-1].op != "save_as"
            or first[-1].args != dict(name=name, ext=".SLDPRT")
            or second[-2].args != dict(name=sheet, ext=".SLDDRW")
            or drw.title_block["designer"] != "AI" or layout.projection != "first_angle"
            or not any("禁止投产" in line for line in layout.notes)
            or not export.get("required") or not export.get("reopen_saved") or export["format"] != "pdf"):
        raise ValueError("incomplete arc mate review plan")
    export.update(expected_notes=list(layout.notes))
    for ops in stages:
        for op in ops:
            inspect.signature(getattr(SwExecutor, "op_"+op.op)).bind(None, **op.args)
    reference = base64.b64decode(trial["plate"]["step_base64"], validate=True)
    if _sha(reference) != trial["plate"]["sha256"]:
        raise ValueError("arc mate trial file changed")
    difference = _compare(reference, _replay(first))
    if not difference["same_solid"]:
        raise ValueError("arc mate operation replay differs from the trial")
    drawing = planned(second)
    _check_table(part, drawing)
    manifest = dict(status="offline_replayed", executed=False, production_release=False, files=files,
                    trial_key=trial["key"], spec_sha256=digest, source_sha256=request.source.sha256,
                    entry=report["candidates"][trial["key"]]["entry"], drawing_plan_sha256=_fingerprint(drawing),
                    plate_sha256=_sha(reference), difference=difference, operations_sha256=_operations(stages),
                    operations=[len(ops) for ops in stages], designer="AI", version="2024",
                    pending=report["pending"])
    if request.reference_pattern:
        ref = report["reference"]
        manifest["reference"] = dict(assignment=ref["full_travel"]["status"],
                                     comparison=ref["candidates"][trial["key"]],
                                     interchangeability_verified=False)
    if request.handling:
        manifest.update(before_release_sha256=trial["before_release"]["sha256"], grip_verified=False)
    return ArcReview(part, stages, drawing, reference, manifest)
