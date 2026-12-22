"""Review one bored centring ring. IR +Z maps to the turned drawing's +X."""
import hashlib
import json
import math
import re
from pathlib import Path

from ...ir.part import PartSpec
from ...ir.resolve import resolve_part
from ...learn.port_body import axial_section
from ...learn.step_pair import _mounted, _require_solid
from ...learn.turned_step import transverse_section
from ...turned_layout import section_layout
from ...turned_sheet import feature_rows
from ..native import NativeOp
from .port_body import _revolve, replay_port_geometry
from .turned_drawing import review_ops


def pivot_spec(*, part_no, title, material, diameter_mm, length_mm, bore_mm, counterbore_mm,
               depth_mm, side="start", chamfer_mm=0., diameter_deviations_mm=None) -> PartSpec:
    step = dict(length=length_mm, diameter=diameter_mm)
    if diameter_deviations_mm is not None:
        lower, upper = diameter_deviations_mm
        step["diameter_tolerance"] = dict(lower=lower, upper=upper)
    # Explicit end tapers preserve the exact frustum volumes in resolve_part.
    tapers = [dict(side=end, length=chamfer_mm, end_diameter=diameter_mm-2*chamfer_mm)
              for end in ("start", "end")] if chamfer_mm else []
    return PartSpec(name="Pivot", part_no=part_no, title=title, material=material,
                    base=dict(type="shaft", steps=[step], end_tapers=tapers, bores=[
                        dict(diameter=bore_mm), dict(diameter=counterbore_mm, length=depth_mm, side=side)]))


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _profiles(spec):
    part = resolve_part(spec)
    base = spec.base
    if (base.type != "shaft" or len(base.steps) != 1 or base.steps[0].tolerance
            or base.opposed_flats or base.center_holes or base.end_holes or base.flange_holes or base.cross_holes
            or spec.features or spec.references or spec.tolerances or spec.datums or spec.roughness
            or spec.heat_treatment or spec.auto_precision or spec.surface_treatment or spec.properties
            or len(part.shaft_bores) != 2 or any(b.keyway or b.spline or b.tolerance for b in base.bores)):
        raise ValueError("expected a plain single-step pivot with two coaxial bore specifications")
    length, od = part.shaft_steps[0]
    small, large = sorted(part.shaft_bores, key=lambda b: b["d"])
    if not small["through"] or large["through"] or small["d"] >= large["d"]:
        raise ValueError("expected a through hole and one larger flat-bottom counterbore")
    c = part.shaft_chamfer
    if tapers := part.shaft_end_tapers:
        c = tapers.get("start", (0.,))[0]
        if set(tapers) != {"start", "end"} or any(
                math.dist(pair, [c, od-2*c]) > 1e-8 for pair in tapers.values()):
            raise ValueError("only matching 45-degree outside chamfers are supported")
    limits = part.shaft_diameter_deviations.get(0)
    if limits and limits[0] >= limits[1]:
        raise ValueError("invalid pivot diameter limits")
    if not (0 <= c < length/2 and od+(limits[0] if limits else 0) > large["d"]+2*c):
        raise ValueError("invalid pivot chamfer or wall")
    half, radius, r, big = length/2, od/2, small["d"]/2, large["d"]/2
    depth = large["z1"]-large["z0"]
    start = large["side"] == "start"
    shoulder = depth-half if start else half-depth
    a, b = (big, r) if start else (r, big)
    outer = [[-half, radius], [half, radius]]
    if c:
        outer = [[-half, radius-c], [-half+c, radius], [half-c, radius], [half, radius-c]]
    bore = [[-half, a], [shoulder, a], [shoulder, b], [half, b]]
    profiles = dict(outer=outer, bores=[[0, 0, bore]], flats=[], rims=[])
    removed = math.pi*(big**2-r**2)*depth
    volume = math.pi*((radius**2-r**2)*length-2*c*c*(radius-c/3))-removed
    x = (1 if start else -1)*removed*(length-depth)/(2*volume)
    return profiles, dict(volume_mm3=volume, center_mm=[x, 0., 0.]), limits


def _layout(profiles, shape, limits):
    axial = axial_section(shape)
    station, _, _ = transverse_section(shape, profiles)
    layout = section_layout(list(feature_rows(profiles)), station, axial, None)
    k = layout["scale"]
    cx, cy = layout["front"]
    targets = layout["dimensions"]
    outer = profiles["outer"]
    right, r = outer[-1][0], max(p[1] for p in outer)
    bore = profiles["bores"][0][2]
    mouth, radius = max((bore[0], bore[-1]), key=lambda p: p[1])
    shoulder = bore[1][0]
    if min(abs(mouth-shoulder), radius-min(p[1] for p in bore), outer[-1][1]-radius,
           right-(outer[1][0] if len(outer) == 4 else -right))*k < 2:
        raise ValueError("pivot section edges too short for unambiguous picks")
    # Locate opposite OD edges and both depth witnesses on the actual section.
    edges = [(a, b) for loop in axial for a, b in zip(loop, loop[1:]+loop[:1])]

    def pick(axis, at):
        spans = [(a, b) for a, b in edges if abs(a[axis]-at) < 1e-7 and abs(b[axis]-at) < 1e-7
                 and (axis or max(a[1], b[1]) < 0) and math.dist(a, b)*k >= 2]
        if len(spans) != 1:
            raise ValueError("missing or ambiguous pivot section edge")
        a, b = spans[0]
        return [cx+k*(a[0]+b[0])/2, cy+k*(a[1]+b[1])/2]

    targets[0]["pos"] = [cx+right*k+14, cy+r*k+8]
    od = dict(ref="pivot_od", axis="z", orient="v", prefix="<MOD-DIAM>", value=2*r,
              pts=[pick(1, -r), pick(1, r)], pos=[cx-right*k-40, cy])
    if limits:
        if limits[0] == -limits[1]:
            od["plus_minus_mm"] = limits[1]
        else:
            od["deviations"] = list(limits)
    targets.extend([od, dict(ref="pivot_depth", axis="x", orient="h", value=abs(mouth-shoulder),
                             pts=[pick(0, mouth), pick(0, shoulder)],
                             pos=[cx+mouth*k+math.copysign(12, mouth), cy-r*k-11])])
    if (len(targets) != 5 or any(not 17 <= d["pos"][0] <= 233 for d in targets)
            or any(a["orient"] == b["orient"] and abs(a["value"]-b["value"]) <= .002
                   for i, a in enumerate(targets) for b in targets[:i])):
        raise ValueError("unreadable or ambiguous pivot dimensions")
    return dict(layout, section_x_mm=station)


def compile_pivot_review(spec: PartSpec, *, source_sha256=None, revision="", drawing_pm_mm=None):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from .review_run import compile_stages

    if source_sha256 is not None and not re.fullmatch("[0-9a-f]{64}", source_sha256):
        raise ValueError("invalid pivot source digest")
    profiles, expected, limits = _profiles(spec)
    half = profiles["outer"][-1][0]
    if drawing_pm_mm is not None and (
            not isinstance(drawing_pm_mm, dict) or set(drawing_pm_mm) != {"length", "holes", "depth"}
            or any(type(t) not in (float, int) or not math.isfinite(t) or t <= 0
                   for t in drawing_pm_mm.values())):
        raise ValueError("invalid pivot drawing tolerances")
    digest = _digest([spec.model_dump(mode="json"), source_sha256, revision, drawing_pm_mm])
    name = "TurnedReview_"+digest[:24]
    props = dict(PartNo=spec.part_no, Description=spec.title, Material=spec.material, DesignedBy="AI",
                 DrawnBy="AI", CADMCP_REVIEW="hold", CADMCP_SCOPE="pivot_geometry", CADMCP_SPEC_SHA256=digest)
    if source_sha256:
        props["CADMCP_SOURCE_SHA256"] = source_sha256
    if revision:
        props["Revision"] = revision
    ops = [NativeOp("new_document", dict(kind="part", template="")),
           NativeOp("set_units", dict(system="MMGS")),
           NativeOp("set_custom_properties", dict(properties=props))]
    _revolve(ops, "PivotBlank", [0, 0, 0], [1, 0, 0], profiles["outer"], cut=False)
    _revolve(ops, "PivotBore", [0, 0, 0], [1, 0, 0], profiles["bores"][0][2], cut=True)
    shape = _require_solid(replay_port_geometry(ops))
    mass = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, mass, True)
    if (not math.isclose(mass.Mass(), expected["volume_mm3"], rel_tol=1e-8)
            or math.dist(mass.CentreOfMass().Coord(), expected["center_mm"]) > 1e-6):
        raise ValueError("pivot volume or bore orientation mismatch")
    ops.extend([NativeOp("rebuild", dict(force=True)), NativeOp("collect_feature_errors"),
                NativeOp("verify_port_body", expected), NativeOp("save_as", dict(name=name, ext=".SLDPRT"))])
    layout = _layout(profiles, shape, limits)
    if drawing_pm_mm:
        for target in layout["dimensions"]:
            ref = target["ref"]
            if ref == "pivot_od":
                continue
            key = {"overall_x": "length", "pivot_depth": "depth"}.get(ref, "holes")
            target["plus_minus_mm"] = drawing_pm_mm[key]
    k = layout["scale"]
    fields = dict(props, Scale=f"{k:g}:1" if k >= 1 else f"1:{1/k:g}")
    notes = ["定心件试算　禁止投产", "设计 AI　制图 AI　单位 mm", "材料、配合及承载待核"]
    if len(profiles["outer"]) == 4:
        c = profiles["outer"][1][0]+half
        notes.append(f"外圆两端倒角 2×C{c:g}")
    if limits:
        notes.append(f"外径上偏差 {limits[1]:+g}　下偏差 {limits[0]:+g}")
    draw = review_ops(name, fields, layout, notes)
    drawing = dict(status="offline_planned", model=name+".SLDPRT", executed=False, production_release=False,
                   section_layout=layout, operations=[op.to_dict() for op in draw])
    plan = dict(status="offline_replayed", executed=False, production_release=False, spec_sha256=digest,
                spec=spec.model_dump(mode="json"), revision=revision,
                source_sha256=source_sha256, drawing_pm_mm=drawing_pm_mm,
                operations=[op.to_dict() for op in ops], drawing=drawing,
                profiles=profiles, **expected,
                ir_to_review=[[0, 0, 1, -half], [0, 1, 0, 0], [-1, 0, 0, 0], [0, 0, 0, 1]],
                review_to_ir=[[0, 0, -1, 0], [0, 1, 0, 0], [1, 0, 0, half], [0, 0, 0, 1]])
    compile_stages(plan)
    plan["plan_sha256"] = _digest(plan)
    return plan


def _check(plan):
    if plan["plan_sha256"] != _digest({k: v for k, v in plan.items() if k != "plan_sha256"}):
        raise ValueError("pivot plan changed after compilation")


def replay_pivot(plan):
    """Return a single solid in the original PartSpec frame, +Z from the start face."""
    _check(plan)
    shape = replay_port_geometry([NativeOp(**op) for op in plan["operations"]])
    return _require_solid(_mounted(shape, plan["review_to_ir"][:3]))


def _saved_dimensions(ex, view, targets):
    from .executor import drawing_dimension_id

    rows = ex._native_view_dimensions(view)
    found = {}
    ids = set()
    for target in targets:
        diameter = bool(target.get("prefix"))
        key = target["ref"]
        matches = [row for row in rows if row["associative"] and row["nominal"]
                   and row["kind"] == ("diameter" if diameter else "linear")
                   and bool(row.get("projected_diameter")) == diameter
                   and (not diameter or ((row.get("prefix") or "").strip() == target["prefix"]
                                         and not (row.get("suffix") or "").strip()))
                   and math.isclose(row["value_mm"], target["value"], abs_tol=.001, rel_tol=0)
                   and row.get("plus_minus_mm") == target.get("plus_minus_mm")
                   and row.get("deviations_mm") == target.get("deviations")]
        if len(matches) != 1:
            raise ValueError("pivot saved dimension missing, ambiguous or changed: "+key)
        row, = matches
        identity = drawing_dimension_id(row["name"])
        if not identity or identity in ids or row["view"] != view.Name:
            raise ValueError("pivot dimension identity mismatch")
        if key == "overall_x" and ex.readback["overall_dimension_bindings"].get(key) != dict(
                role="front", view=view.Name, id=identity):
            raise ValueError("pivot length binding changed")
        ids.add(identity)
        rows.remove(row)
        found[key] = row
    if rows or len(found) != 5:
        raise ValueError("unexpected pivot dimension count")
    return found


def _bindings(rows):
    from .executor import drawing_dimension_id

    return {key: dict(view=row["view"], id=drawing_dimension_id(row["name"])) for key, row in rows.items()}


def capture_dimensions(ex, plan):
    """Remember plain identities, never view or display wrappers from before the save."""
    layout = plan["drawing"]["section_layout"]
    rows = _saved_dimensions(ex, ex.views["front"], layout["dimensions"])
    ex.readback["pivot_bindings"] = _bindings(rows)


def verify_saved(ex, plan: dict, source: Path, configuration: str) -> dict:
    """Inspect the reopened drawing via fresh handles without switching configurations."""
    from ...changeset import _sha256
    from ...pdf_delivery import match_native_notes
    from .bend_readback import _markers
    from .executor import MM, sheet_projection, standard_view_role
    from .plate_sections import _read

    _check(plan)
    sheet = plan["drawing"]
    layout = sheet["section_layout"]
    doc = ex.model
    drawing = source.with_name(source.stem+"_Review.SLDDRW")
    if (not configuration.strip() or not source.is_absolute() or source.name != sheet["model"]
            or any(p.is_symlink() or not p.is_file() or not p.stat().st_size for p in (source, drawing))
            or ex.saved_path != drawing or Path(doc.GetPathName()).resolve() != drawing.resolve()
            or doc.GetSaveFlag() or not doc.IsOpenedReadOnly()):
        raise ValueError("expected a clean read-only pivot drawing and its saved part")
    digests = [_sha256(p) for p in (source, drawing)]
    current = doc.GetCurrentSheet()
    _, w, h = current.GetSize()
    views, = doc.GetViews()
    if (len(views) != 4 or sheet_projection(current.GetProperties2()) != "first_angle"
            or not math.dist([w/MM, h/MM], [420, 297]) <= .01):
        raise ValueError("unexpected pivot sheet")
    markers = plan["operations"][2]["args"]["properties"]
    _markers(doc, markers)
    live = {}
    for view in views[1:]:
        x, y, u, v = [value/MM for value in view.GetOutline()]
        roles = [k for k in ("top", "front", "right") if math.dist([(x+u)/2, (y+v)/2], layout[k]) <= .35]
        if (len(roles) != 1 or roles[0] in live or not view.Name or not (15 <= x < u <= 405 and 55 <= y < v <= 283)
                or not math.isclose(view.ScaleDecimal, layout["scale"], abs_tol=1e-6, rel_tol=0)):
            raise ValueError("changed pivot view placement or scale")
        live[roles[0]] = view
    parent = live["top"]
    if standard_view_role(parent) != "top" or len({v.Name for v in live.values()}) != 3:
        raise ValueError("changed pivot view orientation or identity")
    sections = {}
    radius = max(r for _, r in plan["profiles"]["outer"])
    station = layout["section_x_mm"]
    half = plan["profiles"]["outer"][-1][0]
    for role, view in live.items():
        model = ex._qi(view.ReferencedDocument, "ModelDoc2")
        config = view.ReferencedConfiguration
        if role != "top":
            base = view.GetBaseView()
            if base is None or base.Name != parent.Name:
                raise ValueError("unexpected pivot section parent")
            if model is None:
                model = ex._qi(parent.ReferencedDocument, "ModelDoc2")
            config = config or parent.ReferencedConfiguration
            axial = role == "front"
            fixed = 1 if axial else 0
            span = [[s*half, 0, 0] if axial else [station, s*radius, 0] for s in (-1, 1)]
            line = layout["longitudinal" if axial else "transverse"]
            sections[role] = _read(ex, view, parent, dict(label="B" if axial else "A", fixed=fixed,
                                                         span_mm=span, sheet_mm=line[0][fixed]))
        if (model is None or Path(model.GetPathName()).resolve() != source.resolve() or model.GetSaveFlag()
                or config != configuration or model.ConfigurationManager.ActiveConfiguration.Name != configuration):
            raise ValueError("wrong pivot model or configuration")
        if role == "top":
            _markers(model, markers)
        if role != "front" and ex._native_view_dimensions(view):
            raise ValueError("extra pivot dimensions outside axial section")
    notes = sheet["operations"][-1]["args"]["expected_notes"]
    match_native_notes(notes, ex.drawing_technical_notes())
    ex.op_count_dangling(require_clear=True, sheets=[views])
    dimensions = _saved_dimensions(ex, live["front"], layout["dimensions"])
    if _bindings(dimensions) != ex.readback.get("pivot_bindings"):
        raise ValueError("pivot dimension identities changed across save and reopen")
    if doc.GetSaveFlag() or digests != [_sha256(p) for p in (source, drawing)]:
        raise ValueError("pivot drawing or source changed during readback")
    return dict(status="verified", source=str(source), configuration=configuration, dimensions=dimensions,
                sections=sections, note_count=len(notes), part_sha256=digests[0], drawing_sha256=digests[1])
