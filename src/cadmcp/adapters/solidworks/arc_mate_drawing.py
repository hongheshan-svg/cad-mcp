"""Review a centered rectangular arc mate drawing before save and after reload."""
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re

from ...changeset import _sha256
from ...drawing_quality import (OVERALL_BINDINGS, native_drawing_lengths,
                                verify_drawing_length_bindings, verify_drawing_length_measurements)
from ...pdf_delivery import match_native_notes
from .bend_readback import _markers
from .compile import SW_VIEW
from .executor import MM, OpFailed, drawing_dimension_id, sheet_projection, standard_view_role
from .hole_tag_retry import adjusted
from .part_drawing_geometry import project_model_points_mm, visible_circles
from .plate_hole_table import verify_generated
from .plate_identity import _check_views


def _require(ok, message):
    if not ok:
        raise OpFailed("Arc mate drawing: "+message)


def _holes(table, top, lengths):
    tags = {t["text"]: t for t in table["tags"]}
    rows = {t: (float(x), float(y)) for t, x, y, _ in table["rows"]}
    _require(table["view"] == "top" and rows and len(rows) == len(table["rows"])
             and len(tags) == len(table["tags"]) and set(tags) == {*rows, "X0 Y0"}
             and tags["X0 Y0"]["origin"], "incomplete hole table or tags")
    scale = top["scale"]
    cx, cy = top["center"]
    w, h, depth = [lengths["overall_"+k]["value_mm"] for k in "xyz"]
    x0, y0 = cx-w*scale/2, cy-h*scale/2
    box = (x0, y0, cx+w*scale/2, cy+h*scale/2)
    _require(math.dist(tags["X0 Y0"]["view_box_mm"], box) <= .001
             and math.dist(tags["X0 Y0"]["at"], box[:2]) <= .001, "unexpected hole datum")
    holes = {}
    for tag, (u, v) in rows.items():
        mark = tags[tag]
        x, y, r = mark["hole_rim_mm"]
        _require(not mark["origin"] and r > 0 and 0 < u < w and 0 < v < h
                 and math.dist((x, y), (x0+u*scale, y0+v*scale)) <= .008*scale+.001,
                 "table coordinates do not locate "+tag)
        holes[tag] = dict(center_mm=[(x-cx)/scale, (y-cy)/scale, depth], radius_mm=r/scale,
                          sheet_mm=[x, y])
    return holes


def planned(ops):
    """Extract a portable recipe only from locally compiled native drawing operations."""
    rows = [op if isinstance(op, dict) else op.to_dict() for op in ops]

    def one(key):
        args = [row["args"] for row in rows if row["op"] == key]
        _require(len(args) == 1, "expected one "+key)
        return args[0]

    sheet = one("new_drawing")
    one("record_overall_dimension_bindings")
    export = one("export")
    table = export.get("expected_hole_table")
    _require(sheet["projection"] == "first_angle" and export["format"] == "pdf"
             and export.get("required") and export.get("reopen_saved") and table
             and one("retry_hole_tags")["expected"] == table, "unverified PDF or incomplete table plan")
    _require(all(one("hole_table")[k] == table[k] for k in ("columns", "rows"))
             and one("hole_tags")["view"] == table["view"]
             and one("hole_tags")["tags"] == [{k: tag[k] for k in ("text", "at", "origin")}
                                               for tag in table["tags"]], "inconsistent generated table")
    views, lengths = {}, {}
    for row in rows:
        a = row["args"]
        if row["op"] == "model_view":
            key = a["view"]
            _require(key not in views and SW_VIEW.get(key) == (a["sw_view"], a["rotate_deg"])
                     and a["scale"] > 0, "unsupported or duplicate view")
            views[key] = a
        elif row["op"] == "overall_dimension":
            ref = a["ref"]
            _require(ref not in lengths and ref == "overall_"+a["axis"] and a["value"] > 0,
                     "ambiguous overall dimension")
            lengths[ref] = dict(view=a["view"], value_mm=a["value"])
    _require({"top", "front"} <= views.keys() and len({str(v["model"]) for v in views.values()}) == 1
             and set(lengths) == {"overall_x", "overall_y", "overall_z"}
             and all(d["view"] in views for d in lengths.values()), "incomplete views or dimensions")
    props = one("set_custom_properties")["properties"]
    keys = ("CADMCP_SOURCE_SHA256", "CADMCP_SPEC_SHA256")
    markers = {}
    if any(key in props for key in (*keys, "CADMCP_REVIEW")):
        _require(all(re.fullmatch("[0-9a-f]{64}", props.get(k, "")) for k in keys)
                 and props.get("CADMCP_REVIEW") == "hold" and props.get("DesignedBy") == "AI"
                 and Path(views["top"]["model"]).stem == "ArcMateReview_"+props["CADMCP_SPEC_SHA256"][:16],
                 "inconsistent review markers")
        markers = {key: props[key] for key in (*keys, "CADMCP_REVIEW", "DesignedBy")}
    return deepcopy(dict(model=str(views["top"]["model"]), views=views, lengths=lengths,
                         sheet_mm=[sheet["width"], sheet["height"]], table=table,
                         part_no=props["PartNo"], markers=markers,
                         notes=one("note")["text"].splitlines(), holes=_holes(table, views["top"], lengths)))


def _views(ex, sheet, plan, source, configuration):
    _check_views(ex, sheet[1:], source, plan["part_no"])
    found, outlines = {}, {}
    w, h = plan["sheet_mm"]
    for view in sheet[1:]:
        role = standard_view_role(view)
        _require(role in plan["views"] and role not in found and view.Name, "missing or duplicate view")
        model = ex._qi(view.ReferencedDocument, "ModelDoc2")
        active = ex._qi(model.ConfigurationManager, "ConfigurationManager").ActiveConfiguration.Name
        _require(active == view.ReferencedConfiguration == configuration and not model.GetSaveFlag(),
                 "changed source or configuration in "+role)
        expected = plan["views"][role]
        left, bottom, right, top = [v/MM for v in view.GetOutline()]
        _require(0 <= left < right <= w and 0 <= bottom < top <= h
                 and math.isclose(view.ScaleDecimal, expected["scale"], abs_tol=1e-6, rel_tol=0.)
                 and math.dist([(left+right)/2, (bottom+top)/2], expected["center"]) <= .35,
                 "changed view scale or placement in "+role)
        _require(not any(left < c and right > a and bottom < d and top > b
                         for a, b, c, d in outlines.values()), "overlapping views")
        found[role] = view
        outlines[role] = [left, bottom, right, top]
    _require(found.keys() == plan["views"].keys(), "missing model view")
    return found, outlines


def _rims(ex, view, holes):
    # Hole tags are free notes. Tie each table row to a distinct visible
    # entry circle in model coordinates and its actual top-view projection.
    seen = {}
    for center, radius, _ in visible_circles(ex, view):
        if abs(center[2]) <= .001:  # coincident projection of a through exit
            continue
        matches = [tag for tag, info in holes.items() if math.dist(center, info["center_mm"]) <= .001
                   and abs(radius-info["radius_mm"]) <= .001]
        _require(len(matches) == 1, "unexpected visible hole entry")
        tag, = matches
        xy, = project_model_points_mm(ex, view, [center])
        _require(math.dist(xy, holes[tag]["sheet_mm"]) <= .01, "displaced hole projection "+tag)
        seen[tag] = dict(center_mm=list(center), radius_mm=radius, sheet_mm=list(xy))
    _require(seen.keys() == holes.keys(), "missing projected hole entries")
    return seen


class _SheetReader:
    """Supply live view identity to the existing verifier without altering executor state."""
    def __init__(self, ex, top):
        self._ex = ex
        self.readback = {"hole_tag_view": dict(role="top", name=top.Name)}

    def __getattr__(self, name):
        return getattr(self._ex, name)


def verify(ex, plan, source: Path, configuration: str, *, baseline=None):
    """Read the active drawing without reusing view handles across reopen."""
    try:
        source = Path(source)
        path = Path(plan["model"])
        _require(source.is_absolute() and source.is_file() and not source.is_symlink()
                 and source.suffix.lower() == ".sldprt" and source.stat().st_size > 0
                 and path.name == source.name and (not path.is_absolute() or path.resolve() == source.resolve())
                 and configuration.strip(), "invalid saved model or configuration")
        source = source.resolve()
        digest = _sha256(source)
        recipe = hashlib.sha256(json.dumps(plan, sort_keys=True, allow_nan=False).encode()).hexdigest()
        if baseline is not None:
            drawing = Path(ex.model.GetPathName())
            _require(drawing.is_absolute() and drawing.resolve() == source.with_name(source.stem+"_DRW.SLDDRW")
                     and baseline["plan_sha256"] == recipe and baseline["part_sha256"] == digest
                     and baseline["configuration"] == configuration, "saved drawing or source changed")
        doc = ex._qi(ex.model, "DrawingDoc")
        sheet, = doc.GetViews()
        current = doc.GetCurrentSheet()
        _, width, height = current.GetSize()
        _require(sheet_projection(current.GetProperties2()) == "first_angle"
                 and math.dist([width/MM, height/MM], plan["sheet_mm"]) <= .01, "sheet changed")
        views, outlines = _views(ex, sheet, plan, source, configuration)
        if plan["markers"]:
            _markers(ex.model, plan["markers"])
            _markers(ex._qi(views["top"].ReferencedDocument, "ModelDoc2"), plan["markers"])
        names = {key: view.Name for key, view in views.items()}
        notes = match_native_notes(plan["notes"], ex.drawing_technical_notes())
        ex.op_count_dangling(require_clear=True, sheets=[sheet])
        properties = ex.model.Extension.CustomPropertyManager("")
        status, raw, value, evaluated, linked = properties.Get6(OVERALL_BINDINGS, False)
        _require(status == 2 and raw == value and evaluated and not linked, "unresolved dimension bindings")
        bindings = json.loads(value)
        _require(all(names[plan["lengths"][ref]["view"]] == item["view"] for ref, item in bindings.items()),
                 "overall dimension in wrong view")
        dims = [dict(row, native_id=drawing_dimension_id(row["name"])) for view in views.values()
                for row in ex._native_view_dimensions(view, include_targets=True)]
        _require(len(dims) == len(plan["lengths"]) and all(d.get("attachment_targets") for d in dims),
                 "missing or extra dimensions or unresolved attachments")
        lengths = native_drawing_lengths(plan["lengths"], dims, overall_bindings=bindings)
        verify_drawing_length_measurements(plan["lengths"], lengths)
        _require(all(abs(d["measured_mm"]-d["planned_mm"]) <= .001 for d in lengths),
                 "overall dimension differs from model plan")
        if baseline is not None:
            _require(baseline["views"] == names, "saved view identity changed")
            lengths = verify_drawing_length_bindings(plan["lengths"], baseline["lengths"], lengths)
        retry = deepcopy(ex.readback.get("hole_tag_retry") if baseline is None else baseline["retry"])
        table = verify_generated(_SheetReader(ex, views["top"]), adjusted(plan["table"], retry))
        if baseline is not None:
            _require(baseline["table"] == table, "saved hole label owners changed")
        rims = _rims(ex, views["top"], plan["holes"])
        _require(_sha256(source) == digest, "model file changed during verification")
        return dict(status="verified", plan_sha256=recipe, part_sha256=digest, configuration=configuration,
                    views=names, outlines_mm=outlines, lengths=lengths, table=table, holes=rims, retry=retry,
                    technical_note_lines=len(notes["text"].splitlines()), reopened=baseline is not None,
                    scope="live_model_views_extents_hole_table_and_projected_entries",
                    pending=["free_tag_attachment", "broken_out_section", "thread_form_and_depth",
                             "finish_and_center_marks", "print_and_layout"], production_release=False)
    except (ValueError, TypeError, AttributeError, OSError, KeyError, IndexError) as exc:
        raise OpFailed(f"Arc mate drawing readback failed: {exc}") from exc
