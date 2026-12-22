"""Use actual rim references for thin, single-bore circular review parts."""
import json
import math

from ...drawing_quality import OVERALL_BINDINGS
from ...errors import SPEC_INVALID, CadError
from ..native import NativeOp
from .executor import OpFailed
from .hole_note_print import _edge_circle, _matches_rim
from .pitch_print import saved_label


def bind(plan, model_file, model, ops):
    if (not model.profile or model.profile.shape != "circle" or len(model.holes) != 1
            or model.pockets or model.bosses or model.finishes or plan.hole_table or plan.sections
            or plan.title_block.get("designer") != "AI"):
        return
    bore, = model.holes
    center = list(model.profile.data["center"])
    low, high = model.bbox.zmin, model.bbox.zmax
    if (bore.type != "simple" or not bore.plain_through_hole or bore.face != "top" or bore.at is not None
            or len(bore.instances) != 1 or math.dist(bore.instances[0].xyz, [*center, high]) > 1e-7):
        return
    views = {op.args["view"]: op.args for op in ops if op.op == "model_view"}
    if (not {"front", "top"} <= views.keys() or not views.keys() <= {"front", "top", "iso"}
            or (high-low)*views["front"]["scale"] > 2):
        return
    sizes = {op.args["ref"]: op.args for op in ops if op.op == "overall_dimension"}
    diameters = [op.args for op in ops if op.op == "through_hole_diameter"]
    if (set(sizes) != {"overall_x", "overall_z"} or len(diameters) != 1 or diameters[0]["ref"] != bore.name
            or any(d.get("deviations") or d.get("plus_minus_mm") for d in [*sizes.values(), *diameters])):
        return
    outer, thickness = sizes["overall_x"], sizes["overall_z"]
    hole, = diameters
    if (not outer.get("disc_rim") or outer["view"] != "front" or thickness["view"] != "front"
            or outer["orient"] != "h" or thickness["orient"] != "v" or hole["view"] != "top"):
        return
    if not model.part_no or not model.part_no.strip() or plan.title_block.get("part_no") != model.part_no:
        raise CadError(SPEC_INVALID, "A thin annular review needs a matching drawing and part number")

    def rim(z, diameter):
        return dict(center_mm=[*center, z], diameter_mm=diameter, axis=[0, 0, 1])

    od = model.profile.data["diameter"]
    ends = [rim(z, od) for z in (low, high)]
    opening = rim(high, bore.drill)
    outer.update(projected_rim=ends[0], prefix="<MOD-DIAM>", verify_nominal=True, required=True)
    # Two screen picks only ~1 mm apart can select the same edge twice.
    # Use the largest pair of visible end rims and disable the pixel fallback.
    thickness.update(part_extent=True, shaft_end_rims=True, pts=None, verify_nominal=True, required=True)
    group = dict(ref=bore.name, view="top", centers=[center], diameter=bore.drill,
                 prefix=hole["prefix"], suffix=hole["suffix"])
    hole.update(opening_rim=opening, plain_group=group, horizontal_text=True, required=True)
    recipe = dict(annular=dict(ends=ends, opening=opening), through={bore.name: group},
                  pitches={}, groups=[], diameters=[])
    identity = dict(model=str(model_file), part_no=model.part_no, roles=list(views),
                    bind_standard_views=True, require_title=True, hole_ordinates=recipe)
    index = next(i for i, op in enumerate(ops) if op.op == "save_as")
    ops.insert(index, NativeOp("verify_plate_identity", dict(expected=identity)))
    export, = [op.args for op in ops if op.op == "export" and op.args["format"] == "pdf"]
    export.update(expected_hole_dimensions=dict(recipe, identity=identity),
                  expected_notes=list(plan.notes), required=True, reopen_saved=True)


def _check_rims(ex, display, expected):
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    targets = ex._native_annotation_targets(annotation)
    if (len(targets) != len(expected)
            or tuple(annotation.GetAttachedEntityTypes() or ()) != (ex._k("swSelEDGES", 1),)*len(expected)):
        raise OpFailed("Missing annular dimension rim references")
    circles = [_edge_circle(ex, entity) for entity in targets]
    if not any(all(_matches_rim(a, b) for a, b in zip(order, expected, strict=True))
               for order in (circles, circles[::-1])):
        raise OpFailed("Annular dimension attached to incorrect rim or face")
    native = ex._qi(display.GetDimension2(0), "Dimension")
    if display.ShowParenthesis or ex._qi(native.Tolerance, "DimensionTolerance").Type != ex._k("swTolNONE", 0):
        raise OpFailed("Annular dimension has unexpected reference formatting or tolerance")


def verify(ex, views, rows, expected):
    """Return reopened nominal display labels to the registered PDF glyph check."""
    if len(rows["top"]) != 1 or len(rows["front"]) != 2:
        raise OpFailed("Missing or extra annular review dimensions")
    (bore, _), = rows["top"].values()
    _check_rims(ex, bore, [expected["opening"]])
    props = ex.model.Extension.CustomPropertyManager("")
    _, raw, value, _, linked = props.Get6(OVERALL_BINDINGS, False)
    if not raw or linked or value != raw:
        raise OpFailed("Missing annular dimension identities")
    try:
        bindings = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise OpFailed("Unreadable annular dimension identities") from exc
    if (not isinstance(bindings, dict) or set(bindings) != {"overall_x", "overall_z"}
            or not all(isinstance(b, dict) and isinstance(b.get("id"), str) and b["id"]
                       for b in bindings.values())
            or bindings != ex.readback.get("overall_dimension_bindings", bindings)):
        raise OpFailed("Annular dimension binding changed across save")
    ends = expected["ends"]
    labels = []
    for ref, rims, value, direction in (
            ("overall_x", ends[:1], ends[0]["diameter_mm"], 11),
            ("overall_z", ends, ends[1]["center_mm"][2]-ends[0]["center_mm"][2], 12)):
        name = bindings[ref]["id"]
        display, row = rows["front"].get(name, (None, None))
        outer = ref == "overall_x"
        if (not row or not row["associative"] or not row["nominal"] or row["view"] != views["front"].Name
                or bindings[ref] != dict(role="front", view=row["view"], id=name)
                or row["kind"] != ("diameter" if outer else "linear")
                or bool(row.get("projected_diameter")) != outer or display.Type2 not in (2, direction)
                or display.GetText(ex._k("swDimensionTextPrefix", 1)) != ("<MOD-DIAM>" if outer else "")
                or display.GetText(ex._k("swDimensionTextSuffix", 2))
                or not math.isclose(row["value_mm"], value, abs_tol=.0005, rel_tol=0)):
            raise OpFailed(f"{ref}: changed annular value, symbol or attachment")
        _check_rims(ex, display, rims)
        item = dict(value=value, prefix="", suffix="")
        if outer:
            item["diameter"] = value
        label = saved_label(ex, display, ref, item)
        labels.append(dict(label, name=name, view="front"))
    return labels
