"""Register the two ordinate chains of a rectangular, centred -X edge notch."""
import math

from ...errors import SPEC_INVALID, CadError
from ..native import NativeOp
from .executor import MM, OpFailed
from .plate_drawing import DIM_TOL


def _outline(profile):
    points = list(profile.outline)
    if len(points) != 8:
        return
    xs, ys = (sorted({p[i] for p in points}) for i in (0, 1))
    if len(xs) != 3 or len(ys) != 4:
        return
    x, root, end = xs
    y, lo, hi, far = ys
    if abs((lo-y) - (far-hi)) > 1e-7:
        return
    outline = [(x, y), (end, y), (end, far), (x, far), (x, hi), (root, hi), (root, lo), (x, lo)]
    # Reject the same set of points connected in any other order.
    for path in (points, points[::-1]):
        if any(path[i:] + path[:i] == outline for i in range(8)):
            return outline


def bind(plan, model_file, model, ops):
    if (model.profile.shape != "polygon" or model.holes or model.pockets or model.bosses
            or model.finishes or plan.sections or plan.title_block.get("designer") != "AI"):
        return
    outline = _outline(model.profile)
    roles = [op.args["view"] for op in ops if op.op == "model_view"]
    if not outline or "top" not in roles or not set(roles) <= {"top", "front", "left", "right", "iso"}:
        return
    chains = [op.args for op in ops if op.op == "ordinate_dimensions"]
    if not chains:
        return
    if not model.part_no or not model.part_no.strip() or plan.title_block.get("part_no") != model.part_no:
        raise CadError(SPEC_INVALID, "A notched plate review requires a matching drawing and part number")
    if len(chains) != 2 or {c["orient"] for c in chains} != {"h", "v"}:
        raise CadError(SPEC_INVALID, "Missing notched plate coordinate chain")
    vertices = [[*p, model.bbox.zmax] for p in outline]
    x, y = outline[0]
    lo, hi = outline[6][1], outline[5][1]
    groups = []
    refs = {}
    for chain in chains:
        orient = chain["orient"]
        axis = "hv".index(orient)
        indices = [0, 5] if orient == "h" else [0, 6, 4]
        values = {chain["datum_ref"]: 0., **{t["ref"]: t["value_mm"] for t in chain["targets"]}}
        if (chain["view"] != "top" or len(values) != len(indices) or len(chain["targets"]) != len(indices)-1
                or any(t["arc"] for t in chain["targets"])
                or any(abs(vertices[i][axis] - vertices[0][axis] - v) > DIM_TOL
                       for i, v in zip(indices, values.values(), strict=True))):
            raise CadError(SPEC_INVALID, "Planned ordinates do not locate the rectangular notch")
        chain.update(profile_vertices_mm=[vertices[i] for i in indices], required=True)
        refs[orient] = list(values)
        groups.append(dict(view="top", orient=orient, values=values))
    notch = dict(vertices_mm=vertices, refs=refs, width_mm=hi-lo, depth_mm=outline[5][0]-x,
                 center_from_datum_mm=(outline[2][1]-y)/2)
    recipe = dict(notch=notch, groups=groups, diameters=[], pitches={})
    identity = dict(model=str(model_file), part_no=model.part_no, roles=roles, require_title=True,
                    bind_standard_views=True, hole_ordinates=recipe)
    index = next(i for i, op in enumerate(ops) if op.op == "save_as")
    ops.insert(index, NativeOp("verify_plate_identity", dict(expected=identity)))
    export, = [op.args for op in ops if op.op == "export" and op.args["format"] == "pdf"]
    export.update(expected_hole_dimensions=dict(recipe, identity=identity),
                  expected_notes=list(plan.notes), required=True, reopen_saved=True)


def _point(ex, entity):
    return [v / MM for v in ex._qi(entity, "Vertex").GetPoint()]


def _vertices(ex, view, points):
    doc = view.ReferencedDocument
    visible = [(item, _point(ex, vertex)) for component in view.GetVisibleComponents() or ()
               for item in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Vertex) or ()
               if (vertex := doc.Extension.GetCorresponding2(item)) is not None]
    for point in points:
        matches = [item for item, xyz in visible if math.dist(xyz, point) <= DIM_TOL]
        if len(matches) != 1:
            raise OpFailed(f"Missing or ambiguous notch vertex {point} in {view.Name}")
        yield ex._qi(matches[0], "Entity")


def select(ex, view, vertices):
    data = ex.model.SelectionManager.CreateSelectData()
    data.View = view
    for index, entity in enumerate(_vertices(ex, view, vertices)):
        if not entity.Select4(index > 0, data):
            raise OpFailed(f"Could not select notch vertex {vertices[index]}")


def verify(ex, view, rows, coordinates, expected):
    vertices = expected["vertices_mm"]
    # A notch can move off centre without changing either ordinate difference.
    list(_vertices(ex, view, vertices))
    names = {item["ref"]: item["name"] for item in coordinates}
    if len(names) != 5 or sum(bool(row and row["kind"] == "ordinate") for _, row in rows.values()) != 5:
        raise OpFailed("Missing or extra notch ordinate")
    values = {}
    for orient, indices in (("h", [0, 5]), ("v", [0, 6, 4])):
        measured = []
        for ref, index in zip(expected["refs"][orient], indices, strict=True):
            display, row = rows[names[ref]]
            annotation = ex._qi(display.GetAnnotation(), "Annotation")
            targets = ex._native_annotation_targets(annotation)
            kinds = tuple(annotation.GetAttachedEntityTypes() or ())
            if (row["view"] != view.Name or not targets
                    or kinds != (ex._k("swSelVERTICES", 3),) * len(targets)):
                raise OpFailed(f"{ref}: missing native notch vertex reference")
            points = [_point(ex, entity) for entity in targets]
            if (not any(math.dist(p, vertices[index]) <= DIM_TOL for p in points)
                    or not all(any(math.dist(p, vertices[i]) <= DIM_TOL for i in (0, index)) for p in points)):
                raise OpFailed(f"{ref}: wrong native notch vertex")
            measured.append(row["value_mm"])
        values[orient] = measured
    start, root = values["h"]
    base, lo, hi = values["v"]
    result = dict(width_mm=hi-lo, depth_mm=root-start, center_from_datum_mm=(lo+hi)/2-base)
    if any(not math.isclose(v, expected[k], abs_tol=DIM_TOL, rel_tol=0) for k, v in result.items()):
        raise OpFailed("Saved notch width, depth or centring differs from the profile")
    return result
