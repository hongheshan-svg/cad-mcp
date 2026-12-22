"""Review-only through holes on a detached STEP body, in the source part frame."""
import hashlib
import inspect
import json
import math
from pathlib import Path

from ...learn.arc_mate import _vertical
from ...learn.arc_slot import _body
from ...learn.port_body import _cut
from ...learn.step_change import _difference
from ...learn.step_pair import _bounds, _read, _volume_center, _write_step
from ...learn.step_preserve import preserve_first_solid
from ...traverse_trial import _walls
from ..native import NativeOp
from .adapter import SolidWorksAdapter
from .bend_readback import _isolated
from .design_references import require_self_contained
from .executor import MM, SwExecutor, _installed_template, release_document_references
from .memory import cad_processes, require_headroom
from .parallel import _desktop_lock_state
from .plate import TOL, _cylindrical_faces, _dimension, _exact_box
from .step_part import _direct_import, _verify_import_properties

_CUT = "AccessHoles"
_SKETCH = "SK_" + _CUT


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _same(before, after):
    check = _difference(before, after)
    if not check["same_solid"]:
        raise ValueError("access STEP differs from the independently replayed solid")
    return check


def _mass(body):
    volume, center = _volume_center(body)
    return dict(volume_mm3=volume, center_mm=center)


def _limits(body):
    # BRepBndLib includes a modelling tolerance. Keep the actual plane values.
    return [round(v, 6) for corner in _bounds(body) for v in corner]


def _replay(stock, ops):
    """Consume the actual sketch and cut instructions, without the reference STEP."""
    face, circles, controls, cut = (op.args for op in ops)
    bounds = _limits(stock)
    low, high = bounds[2], bounds[5]
    diameter = circles["diameter"]
    points = circles["points"]
    if (face["face"] != "top" or face["plane_coord"] != high or not face["verify_entry"]
            or face["ray_dir"] != [0, 0, -1] or face["ray_from"] != [*points[0][:2], high+1]
            or any(op.args["sketch"] != _SKETCH for op in ops) or controls["diameter"] != diameter
            or cut != dict(feature=_CUT, sketch=_SKETCH, end="through_all", depth=high-low)):
        raise ValueError("inconsistent access sketch or through cut")
    revised = stock
    for x, y, z in points:
        if z != high:
            raise ValueError("access circle off entry plane")
        revised = _cut(revised, _vertical((x, y), diameter/2, low-1, high+1))
    change = _difference(stock, revised)
    removed = change["removed"]
    volume = math.pi*(diameter/2)**2 * (high-low)
    walls = _walls(revised, 2)
    if (change["added"]["count"] or removed["count"] != len(points) or removed["truncated"]
            or any(not any(math.dist(row, (x, y, diameter, low, high)) < 1e-5 for row in walls)
                   for x, y, _ in points)
            or any(not math.isclose(row["volume_mm3"], volume, rel_tol=1e-8, abs_tol=1e-5)
                   for row in removed["regions"])):
        raise ValueError("access holes must remove separate full-height cylinders of solid stock")
    return revised, change


def _compile(source, expected, *, source_sha256, expected_sha256, centers_mm, diameter_mm,
             part_no, title, material, revision=""):
    from .access_drawing import drawing_plan

    if (not isinstance(source, bytes) or not isinstance(expected, bytes)
            or _sha(source) != source_sha256 or _sha(expected) != expected_sha256):
        raise ValueError("access STEP digest mismatch")
    labels = [part_no, title, material]
    if revision != "":
        labels.append(revision)
    if any(not isinstance(v, str) or not v.strip() or not v.isprintable() for v in labels):
        raise ValueError("invalid access part metadata")
    if (not isinstance(centers_mm, list) or not 1 <= len(centers_mm) <= 32
            or any(not isinstance(p, list) or len(p) != 2 for p in centers_mm)
            or any(type(x) not in (int, float) or not math.isfinite(x)
                   for x in [diameter_mm, *(x for point in centers_mm for x in point)])
            or diameter_mm <= 0
            or any(math.dist(a, b) <= diameter_mm for i, a in enumerate(centers_mm) for b in centers_mm[:i])):
        raise ValueError("expected distinct, non-touching access hole centers and positive diameter")
    spec = dict(source_sha256=source_sha256, expected_sha256=expected_sha256, centers_mm=centers_mm,
                diameter_mm=diameter_mm, part_no=part_no, title=title, material=material, revision=revision)
    digest = _sha(_canonical(spec))
    name = "AccessReview_" + digest[:24]
    reference = _read(expected)
    original, loose = _body(source, "Z")
    # Strip only explicitly counted shells from the source. A STEP re-export
    # can refit the original trimmed surfaces, so retain its original graph.
    clean = preserve_first_solid(_write_step(original), source) if loose else source
    stock = _read(clean)
    transfer = _same(original, stock)
    bounds = _limits(stock)
    xmin, ymin, low, _, _, high = bounds
    properties = dict(PartNo=part_no, Description=title, Material=material, DesignedBy="AI", Designer="AI",
                      CADMCP_REVIEW="hold", CADMCP_SOURCE_SHA256=source_sha256,
                      CADMCP_EXPECTED_SHA256=expected_sha256, CADMCP_SPEC_SHA256=digest)
    if revision:
        properties["Revision"] = revision
    edit = [
        NativeOp("sketch_on_face", dict(sketch=_SKETCH, face="top", ray_from=[*centers_mm[0], high+1],
                                       ray_dir=[0, 0, -1], bbox=bounds, plane_coord=high, verify_entry=True)),
        NativeOp("sketch_circles", dict(sketch=_SKETCH, points=[[*xy, high] for xy in centers_mm],
                                        diameter=diameter_mm)),
        NativeOp("hole_sketch_dimensions", dict(sketch=_SKETCH, diameter=diameter_mm,
                                                datum_uv=[xmin-5, ymin-5])),
        NativeOp("extrude_cut", dict(feature=_CUT, sketch=_SKETCH, end="through_all", depth=high-low)),
    ]
    revised, change = _replay(stock, edit)
    difference = _same(revised, reference)
    ops = [NativeOp("set_units", dict(system="MMGS")),
           NativeOp("set_custom_properties", dict(properties=properties)),
           *edit, NativeOp("rebuild"), NativeOp("collect_feature_errors"),
           NativeOp("verify_port_body", _mass(revised)), NativeOp("save_as", dict(name=name, ext=".SLDPRT"))]
    for op in ops:
        inspect.signature(getattr(SwExecutor, "op_"+op.op)).bind(None, **op.args)
    plan = dict(status="offline_replayed", executed=False, production_release=False, material_verified=False,
                spec=spec, spec_sha256=digest, source_sha256=source_sha256, expected_sha256=expected_sha256,
                files=[name+".SLDPRT", name+".step"], operations=[op.to_dict() for op in ops],
                ignored_loose_shells=loose, source_difference=transfer, bounds_mm=bounds,
                stock=_mass(stock), change=change, difference=difference)
    plan["drawing"] = drawing_plan(plan)
    plan["files"].extend([name+"_Review.SLDDRW", name+"_Review.pdf"])
    return plan, clean, stock, reference


def compile_access_review(source: bytes, expected: bytes, *, source_sha256, expected_sha256, centers_mm,
                          diameter_mm, part_no, title, material, revision=""):
    """Bind a clean single-body import and an independently supplied post-edit STEP."""
    return _compile(source, expected, source_sha256=source_sha256, expected_sha256=expected_sha256,
                    centers_mm=centers_mm, diameter_mm=diameter_mm, part_no=part_no, title=title,
                    material=material, revision=revision)[0]


def _check_body(ex, plan, *, edited):
    part = ex._qi(ex.model, "PartDoc")
    bodies = part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1 or part.GetBodies2(ex._k("swSheetBody", 1), False):
        raise ValueError("expected one native solid without additional sheet bodies")
    box = [v/MM for v in _exact_box(ex, bodies[0])]
    if not math.dist(box, plan["bounds_mm"]) <= TOL:
        raise ValueError("native access stock extents changed")
    mass = plan["operations"][-2]["args"] if edited else plan["stock"]
    report = dict(bounds_mm=box, solid_count=1, sheet_count=0, **ex.op_verify_port_body(**mass))
    if not edited:
        return report
    feature = part.FeatureByName(_CUT)
    if feature is None or feature.IsSuppressed() or feature.Name != _CUT:
        raise ValueError("missing active access cut")
    error = feature.GetErrorCode2()
    if (error[0] if isinstance(error, tuple) else error) != 0:
        raise ValueError("native access cut has a feature error")
    datum = plan["operations"][4]["args"]["datum_uv"]
    spec = plan["spec"]
    dimensions = {}

    def dim(label, expected):
        short = label+"@"+_SKETCH
        value, name = _dimension(ex, short, {short: expected})
        dimensions[short] = dict(value_mm=value, name=name)
        return value

    diameter = dim("Hole1Diameter", spec["diameter_mm"])
    cylinders = list(_cylindrical_faces(ex, feature, _CUT))
    holes = []
    for index, center in enumerate(spec["centers_mm"], 1):
        located = [base + dim(f"Hole{index}{axis}", coord-base)
                   for axis, coord, base in zip("UV", center, datum)]
        matches = [row for row in cylinders if math.dist(row[0], located) <= TOL
                   and math.dist(row[0], center) <= TOL and math.dist(row[1], [box[2], box[5]]) <= TOL
                   and abs(row[2] - diameter) <= TOL and abs(row[2] - spec["diameter_mm"]) <= TOL]
        if not matches or not math.isclose(sum(row[3] for row in matches), math.pi*diameter*(box[5]-box[2]),
                                            rel_tol=1e-4, abs_tol=.02):
            raise ValueError(f"missing full native access wall at {center}")
        for row in matches:
            cylinders.remove(row)
        xy, span, d, _ = matches[0]
        holes.append(dict(center_mm=xy, span_mm=span, diameter_mm=d))
    if cylinders:
        raise ValueError("unexpected access cut walls")
    return dict(**report, holes=holes, dimensions=dimensions)


def _import(adapter, ex, path):
    app = adapter.sw
    preferred = app.GetUserPreferenceStringValue(adapter.constants.swDefaultTemplatePart)
    adapter.templates["part"] = _installed_template(preferred, "gb_part.prtdot", revision=adapter.revision)
    with _direct_import(adapter):
        loaded = app.LoadFile4(str(path), "B", None, 0)
        model, *errors = loaded if isinstance(loaded, tuple) else (loaded,)
        if model is None or any(errors) or app.GetDocumentCount() != 1:
            raise ValueError(f"access direct STEP import failed: {errors}")
        ex.model = app.bind_interface("IModelDoc2", model)
        if ex.model.GetType() != adapter.constants.swDocPART:
            raise ValueError("direct STEP import did not create a part")


def _fresh(path):
    if path.exists() or path.is_symlink():
        raise ValueError(f"occupied access review output: {path.name}")


def _file_digest(path):
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError(f"missing regular access review file: {path.name}")
    return _sha(path.read_bytes())


def _export(ex, path, expected):
    _fresh(path)
    ex.export_copy(path, "step")
    raw = path.read_bytes()
    delta = _same(expected, _read(raw))
    if _file_digest(path) != _sha(raw):
        raise ValueError("access export changed during verification")
    return dict(file=str(path), sha256=_sha(raw), difference=delta)


def execute_access_review(plan, source: bytes, expected: bytes, identity, out: Path, result):
    """Caller holds the CAD owner lock. Attach only to the nominated empty desktop."""
    from .access_drawing import draw

    if not out.is_absolute() or out.resolve() != out or out.is_symlink() or any(out.iterdir()):
        raise ValueError("access review requires a fresh isolated directory")
    compiled, clean, stock, reference = _compile(source, expected, **plan["spec"])
    if (_canonical(plan) != _canonical(compiled)
            or any(key in result and result[key] != compiled[key]
                   for key in ("source_sha256", "expected_sha256", "spec_sha256"))):
        raise ValueError("access review plan changed")
    plan = compiled
    ops = [NativeOp(**row) for row in plan["operations"]]
    part, step, drawing, pdf = [out / name for name in plan["files"]]
    source_copy, imported = out / "stock.step", out / "imported.step"
    pid = identity["pid"]
    evidence = {}

    def desktop():
        if _desktop_lock_state(pid) != "unlocked" or cad_processes() != {pid: "sldworks.exe"}:
            raise ValueError("access review requires the original unlocked single SolidWorks host")
        require_headroom(4096)

    def guard():
        desktop()
        if adapter.project_connection_identity() != identity or adapter.sw.CommandInProgress:
            raise ValueError("access review host changed")
        for path, digest in evidence.items():
            if _file_digest(path) != digest:
                raise ValueError(f"changed access review file: {path.name}")

    def stock_document():
        guard()
        filename = ex.model.GetPathName()
        if (adapter.sw.GetDocumentCount() != 1 or not ex.model.GetTitle()
                or filename and Path(filename).resolve() != source_copy):
            raise ValueError("unexpected imported document")
        require_self_contained(ex, ex.model, source_copy)

    def unload(configuration=None):
        guard()
        _isolated(adapter, ex, part, configuration)
        release_document_references(ex)
        adapter.unload_generated([part])
        guard()
        if adapter.project_host_identity() != identity or adapter._open_documents():
            raise ValueError("access review part not released")

    desktop()
    adapter = SolidWorksAdapter("2024", recovery_host=identity)
    guard()
    if adapter.project_host_identity() != identity or any(out.iterdir()):
        raise ValueError("expected original idle desktop and empty directory")
    ex = adapter._executor()
    result.update(stage="import", execution_started=True, production_release=False, material_verified=False,
                  saved={}, spec_sha256=plan["spec_sha256"], source_sha256=plan["source_sha256"],
                  expected_sha256=plan["expected_sha256"])
    with source_copy.open("xb") as stream:
        stream.write(clean)
    evidence[source_copy] = _sha(clean)
    guard()
    _import(adapter, ex, source_copy)
    stock_document()
    result["stage"] = "verify_import"
    result["import_readback"] = dict(copy_sha256=evidence[source_copy], **_check_body(ex, plan, edited=False),
                                     **_export(ex, imported, stock))
    evidence[imported] = result["import_readback"]["sha256"]
    stock_document()
    result["stage"] = "cut"
    _fresh(part)
    _fresh(step)
    _fresh(out / "cut.oplog.json")
    receipt = ex.run(ops[:-1], out, "cut")
    if receipt["status"] != "ok":
        raise ValueError("access review cut failed; inspect cut.oplog.json")
    stock_document()
    result["cut_readback"] = _check_body(ex, plan, edited=True)
    result["stage"] = "save"
    stock_document()
    _fresh(part)
    _fresh(out / "part.oplog.json")
    if ex.run(ops[-1:], out, "part")["status"] != "ok":
        raise ValueError("access review save failed; inspect part.oplog.json")
    evidence[part] = _file_digest(part)
    result["saved"]["part"] = str(part)
    configuration = _isolated(adapter, ex, part)
    properties = ops[1].args["properties"]
    _verify_import_properties(ex.model, properties)
    result["stage"] = "reopen_part"
    unload()
    ex.op_open_document(str(part), readonly=True, configuration=configuration)
    guard()
    _isolated(adapter, ex, part, configuration)
    require_self_contained(ex, ex.model, part)
    _verify_import_properties(ex.model, properties)
    result["access_readback"] = dict(readonly=True, configuration=configuration, part_sha256=evidence[part],
                                     properties=properties, **_check_body(ex, plan, edited=True))
    result["stage"] = "verify_step"
    guard()
    _isolated(adapter, ex, part, configuration)
    result["step_readback"] = _export(ex, step, reference)
    result["saved"]["step"] = str(step)
    evidence[step] = result["step_readback"]["sha256"]
    result["stage"] = "drawing"
    guard()
    _isolated(adapter, ex, part, configuration)
    _fresh(drawing)
    _fresh(pdf)
    draw(adapter, ex, plan, part, drawing, pdf, guard, result)
    evidence[drawing] = result["drawing_sha256"]
    evidence[pdf] = result["pdf_sha256"]
    result["stage"] = "unload"
    guard()
    resident = adapter._open_documents()
    if (set(resident) != {part, drawing} or adapter.sw.GetDocumentCount() != 2
            or any(doc.GetSaveFlag() for doc in resident.values())):
        raise ValueError("access documents changed before unload")
    del resident
    release_document_references(ex)
    adapter.unload_generated([drawing, part])
    guard()
    if adapter.project_host_identity() != identity or adapter._open_documents():
        raise ValueError("access documents not released")
    result.update(executed=True, released=True)
