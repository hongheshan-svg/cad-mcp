"""Single-sheet change review with edge-linked dimensions and a coordinate note."""
import inspect
import math
import tempfile
from contextlib import closing
from pathlib import Path

from ...pdf_delivery import _PDFIUM_LOCK, _render_print_region, match_native_notes
from ..native import NativeOp
from . import access_dimension, access_pitch
from .bend_readback import _markers
from .compile import SW_VIEW
from .executor import MM, SwExecutor, sheet_projection, standard_view_role
from .part_drawing_geometry import project_model_points_mm
from .pivot_readback import _CheckedPrint


def drawing_plan(plan):
    spec = plan["spec"]
    name = plan["operations"][-1]["args"]["name"]
    model = name+".SLDPRT"
    x, y, z, u, v, w = plan["bounds_mm"]
    width, height, thickness = u-x, v-y, w-z
    scale = next((k for k in (5, 2, 1, .5, .2, .1, .05, .02, .01)
                  if width*k <= 196 and height*k <= 184 and thickness*k <= 34), None)
    if not scale or spec["diameter_mm"]*scale < 3:
        raise ValueError("access views or hole rims cannot be verified at the A3 review scale")
    corners = access_pitch.rectangle(spec["centers_mm"])
    # Leave room between the vertical dimension and the left GB frame.
    cx = 138 if corners else 133
    views = [dict(type="top", origin_on_sheet=[cx, 123], size_mm=[width*scale, height*scale]),
             dict(type="front", origin_on_sheet=[cx, 252], size_mm=[width*scale, thickness*scale])]
    fields = dict(plan["operations"][1]["args"]["properties"], DrawnBy="AI", Weight="待核",
                  Scale=f"{scale:g}:1" if scale >= 1 else f"1:{1/scale:g}")
    metadata = {key: fields[key] for key in ("PartNo", "Description", "DesignedBy", "DrawnBy", "Material", "Revision")
                if key in fields}
    spots = spec["centers_mm"]
    notes = ["技术要求", "仅供变更评审　禁止投产", "设计 AI　单位 mm",
             f"新增检修通孔 {len(spots)} 个　直径 {spec['diameter_mm']:.12g}",
             "孔轴平行 Z　坐标取自原件局部坐标系", "俯视图向右为 X 正向，向上为 Y 正向"]
    rows = [f"{i:02d}   X {a:.12g}   Y {b:.12g}" for i, (a, b) in enumerate(spots, 1)]
    columns = 1 if len(rows) <= 12 else 2
    notes.extend("　　　".join(rows[i:i+columns]) for i in range(0, len(rows), columns))
    notes.extend(["仅核新增孔，原件其余特征不作加工依据", "材料、强度、孔位公差和拆装条件待核"])
    ops = [NativeOp("new_drawing", dict(sheet="A3", template="", width=420, height=297, scale=scale,
                                        projection="first_angle", review_weight=True, model_material=True,
                                        bind_revision=bool(spec["revision"]))),
           NativeOp("set_custom_properties", dict(properties=fields))]
    for view in views:
        role = view["type"]
        orientation, angle = SW_VIEW[role]
        ops.append(NativeOp("model_view", dict(view=role, model=model, sw_view=orientation, rotate_deg=angle,
                                                center=view["origin_on_sheet"], scale=scale, from_saved_part=True,
                                                display="hidden_removed" if role == "top" else "hidden_visible",
                                                verify_role=True)))
    diameter, expected = access_dimension.plan_dimension(spec, w)
    pitches, expected["pitches"] = access_pitch.plan_pitches(plan, corners, views[0], scale)
    ops.extend([diameter, *pitches,
                NativeOp("note", dict(text="\n".join(notes), at=[253, 255], anchor="above_title_block")),
                NativeOp("rebuild"), NativeOp("fit_gb_signatures"),
                NativeOp("record_title_metadata", dict(expected=metadata)),
                NativeOp("save_as", dict(name=name+"_Review", ext=".SLDDRW")),
                NativeOp("export", dict(format="pdf", required=True, reopen_saved=True, expected_notes=notes,
                                        expected_hole_dimensions=expected,
                                        print_plan=dict(sheet_size_mm=[420, 297], expects_bom=False, views=views)))])
    for op in ops:
        inspect.signature(getattr(SwExecutor, "op_"+op.op)).bind(None, **op.args)
    return dict(status="offline_planned", executed=False, production_release=False, scale=scale,
                model=model, scope="access_coordinate_review", associative_drawing_dimensions=True,
                associative_refs=[diameter.args["ref"], *expected["pitches"]], xy_coordinates_associative=False,
                operations=[op.to_dict() for op in ops])


def _title(cells, fields, *, printed=False):
    for prop in ("PartNo", "Description", "DrawnBy", "Material"):
        found = [row for row in cells if row["property"] == prop]
        if (not found or any(row["native_value"] != fields[prop] or row.get("page", 1) != 1
                             or printed and row["status"] != "verified" for row in found)):
            raise ValueError("unverified access title field: "+prop)


def verify_saved(ex, plan, part, configuration, names):
    sheet = plan["drawing"]
    doc = ex.model
    path = part.with_name(plan["files"][2])
    if (ex.saved_path != path or Path(doc.GetPathName()).resolve() != path or doc.GetSaveFlag()
            or not doc.IsOpenedReadOnly() or not configuration.strip() or part.name != sheet["model"]):
        raise ValueError("expected a clean read-only access drawing and its master")
    current = doc.GetCurrentSheet()
    _, width, height = current.GetSize()
    properties = current.GetProperties2()
    views, = doc.GetViews()
    scale = sheet["scale"]
    if (len(views) != 3 or sheet_projection(properties) != "first_angle"
            or not math.dist([width/MM, height/MM], [420, 297]) <= .01 or not properties[3]
            or not math.isclose(properties[2]/properties[3], scale, rel_tol=0, abs_tol=1e-7)):
        raise ValueError("unexpected access sheet size, projection or scale")
    fields = sheet["operations"][1]["args"]["properties"]
    _markers(doc, fields)
    _title(ex.drawing_title_metadata_cells(), fields)
    export = sheet["operations"][-1]["args"]
    match_native_notes(export["expected_notes"], ex.drawing_technical_notes())
    ex.op_count_dangling(require_clear=True, sheets=[views])
    targets = {view["type"]: view for view in export["print_plan"]["views"]}
    measured = {}
    for view in views[1:]:
        role = standard_view_role(view)
        if (role not in targets or role in measured or not view.Name or names[role] != view.Name
                or not math.isclose(view.ScaleDecimal, scale, abs_tol=1e-6, rel_tol=0)):
            raise ValueError("access view identity, rotation or scale changed")
        model = ex._qi(view.ReferencedDocument, "ModelDoc2")
        if (model is None or Path(model.GetPathName()).resolve() != part or model.GetSaveFlag()
                or view.ReferencedConfiguration != configuration
                or model.ConfigurationManager.ActiveConfiguration.Name != configuration):
            raise ValueError("wrong access view source or configuration")
        _markers(model, plan["operations"][1]["args"]["properties"])
        x, y, u, v = [coord/MM for coord in view.GetOutline()]
        center = [(x+u)/2, (y+v)/2]
        if (not math.dist(center, targets[role]["origin_on_sheet"]) <= .35
                or not (20 < x < u < 246 and 10 < y < v < 284)):
            raise ValueError("access view placement changed")
        measured[role] = dict(name=view.Name, bounds_mm=[x, y, u, v])
        if role == "top":
            diameter, = [op["args"] for op in sheet["operations"] if op["op"] == "through_hole_diameter"]
            pitches = access_pitch.verify_native(ex, view, sheet)
            binding = access_dimension.verify_native(ex, view, diameter, pitches=pitches)
            spots = plan["spec"]["centers_mm"]
            z = plan["bounds_mm"][5]
            rims = project_model_points_mm(ex, view, [[*p, z] for p in spots])
            if any(not (x < a < u and y < b < v) for a, b in rims):
                raise ValueError("access hole outside top view")
            if pitches:
                # Validate the signed mapping even when a square would hide
                # exchanged axes or a reflection in an unordered circle set.
                x0, y0, _, x1, y1, _ = plan["bounds_mm"]
                cx, cy = targets["top"]["origin_on_sheet"]
                for (a, b), point in zip(spots, rims, strict=True):
                    at = [cx + scale*(a-(x0+x1)/2), cy + scale*(b-(y0+y1)/2)]
                    if not math.dist(at, point) <= .35:
                        raise ValueError("access pitch projection changed")
        elif view.GetDisplayDimensions():
            raise ValueError("unexpected dimensions outside the access top view")
    if len(set(names.values())) != 2 or doc.GetSaveFlag():
        raise ValueError("ambiguous or changed access document")
    return dict(status="verified", source=str(part), configuration=configuration, views=measured, diameter=binding,
                pitches=pitches,
                centers_on_sheet_mm=rims, radius_on_sheet_mm=plan["spec"]["diameter_mm"]*scale/2)


def _printed_rims(path, proof):
    """Look for visible circular ink around each projected rim, independent of the note."""
    import pypdfium2 as pdfium

    r = proof["radius_on_sheet_mm"]
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as document, closing(document[0]) as page:
        for x, y in proof["centers_on_sheet_mm"]:
            box = (x-r-1, y-r-1, x+r+1, y+r+1)
            image = _render_print_region(page, box)
            if image is None:
                raise ValueError("access hole print not measurable")

            def ink(a, distance):
                px = image.width*(.5+math.cos(a)*distance/(2*r+2))
                py = image.height*(.5+math.sin(a)*distance/(2*r+2))
                return image.crop((px-3, py-3, px+3, py+3)).getextrema()[0] < 200

            angles = [math.tau*(i+.5)/32 for i in range(32)]
            if sum(ink(a, r) for a in angles) < 30 or sum(ink(a, r*.57) for a in angles) > 12:
                raise ValueError(f"missing or obscured printed access rim at {x:g}, {y:g}")
    return len(proof["centers_on_sheet_mm"])


def _design_signature(ex, staged):
    """A legacy DrawnBy property alone does not establish the printed role."""
    from ...drawing_set import check_design_signature

    views, = ex.model.GetViews()
    notes = [dict(note, sheet_name=views[0].Name) for view in views
             for note in ex._native_view_notes(view, identity_sheet=1)]
    cells = ex.drawing_title_metadata_cells()
    native = dict(title_metadata_cells=cells, note_details=notes)
    info = dict(title={c["property"]: c["native_value"] for c in cells}, pending=["missing_DesignedBy"])
    check_design_signature(staged, dict(native=native), info)
    if "design_signature" not in info:
        raise ValueError("unverified access design signature")
    return info["design_signature"]


class _StagedPrint(_CheckedPrint):
    """Keep the candidate private until the access-specific checks pass."""

    def __init__(self, ex, before_print, staged):
        super().__init__(ex, before_print)
        self.staged = staged

    def export_copy(self, destination, fmt, **kwargs):
        inspection = self._ex.export_copy(self.staged, fmt, **kwargs)
        return dict(inspection, file=str(destination))


def draw(adapter, ex, plan, part, drawing, pdf, guard, result):
    from .access_review import _file_digest, _fresh

    ops = [NativeOp(**op) for op in plan["drawing"]["operations"]]
    fields = ops[1].args["properties"]

    def run(stage, batch, executor=ex):
        result["stage"] = stage
        guard()
        _fresh(part.parent / (stage+".oplog.json"))
        ex.log = []
        if executor.run(batch, part.parent, stage)["status"] != "ok":
            error = next((row["error"] for row in ex.log if row.get("error")), "inspect "+stage+".oplog.json")
            raise ValueError(f"access {stage} failed: {error}")
        guard()

    run("drawing", ops[:-2])
    _title(ex.readback.get("title_metadata_cells", []), fields)
    names = {role: view.Name for role, view in ex.views.items()}
    if (set(names) != {"top", "front"} or adapter.sw.GetDocumentCount() != 2
            or ex.model.GetPathName() or set(adapter._open_documents()) != {part}):
        raise ValueError("access drawing not isolated")
    diameter, = [op.args for op in ops if op.op == "through_hole_diameter"]
    pitches = access_pitch.verify_native(ex, ex.views["top"], plan["drawing"])
    access_dimension.verify_native(ex, ex.views["top"], diameter, pitches=pitches)
    _fresh(drawing)
    run("save_drawing", ops[-2:-1])
    digest = result["drawing_sha256"] = _file_digest(drawing)
    result["saved"]["drawing"] = str(drawing)

    def check():
        guard()
        if (ex.saved_path != drawing or Path(ex.model.GetPathName()).resolve() != drawing
                or ex.model.GetSaveFlag() or _file_digest(drawing) != digest
                or adapter.sw.GetDocumentCount() != 2 or set(adapter._open_documents()) != {part, drawing}):
            raise ValueError("access drawing changed or no longer isolated")

    def before_print():
        check()
        result["drawing_readback"] = verify_saved(ex, plan, part, result["access_readback"]["configuration"], names)
        check()
        _fresh(pdf)

    check()
    _fresh(pdf)
    with tempfile.TemporaryDirectory(dir=part.parent) as folder:
        staged = Path(folder) / pdf.name
        run("reopen_drawing", ops[-1:], _StagedPrint(ex, before_print, staged))
        check()
        inspection = ex.readback["drawing_pdf_inspection"]
        proof = result["drawing_readback"]
        if (not ex.model.IsOpenedReadOnly() or inspection["planned_note_check"]["status"] != "verified"
                or sorted(row["view"] for row in inspection["printed_views"]) != ["front", "top"]
                or _file_digest(staged) != inspection["sha256"]):
            raise ValueError("access PDF inspection missing or stale")
        _title(inspection["title_metadata_print_checks"], fields, printed=True)
        proof["printed_diameter"] = access_dimension.verify_print(inspection, proof["diameter"])
        proof["printed_pitches"] = access_pitch.verify_print(inspection, proof["pitches"])
        proof["design_signature"] = _design_signature(ex, staged)
        proof["printed_rims"] = _printed_rims(staged, proof)
        check()
        if _file_digest(staged) != inspection["sha256"]:
            raise ValueError("access PDF changed during inspection")
        with pdf.open("xb") as stream:
            stream.write(staged.read_bytes())
    if _file_digest(pdf) != inspection["sha256"]:
        raise ValueError("access PDF changed during inspection")
    result.update(pdf_sha256=inspection["sha256"], note_check=inspection["planned_note_check"])
    result["saved"]["pdf"] = str(pdf)
