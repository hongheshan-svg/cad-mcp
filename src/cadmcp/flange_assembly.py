"""Translate one screened retainer into a stationary assembly and its drawing job."""
from hashlib import sha256

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .flange_fastening import FlangeFastening, screen_fastening
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly_resolve import SourceInfo, identity, resolve_assembly, same_frame, translate
from .ir.common import Strict
from .ir.resolve import Box, ResolvedRef, resolve_part
from .materials import density
from .selection_order import screening_only


class FlangeAssembly(Strict):
    fastening: FlangeFastening
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
    plate_material: Label
    insert_material: Label
    screw_material: Label
    material_basis: Label = Field(description="试件材料依据。占位材料只作质量试算，禁止用于放行")

    @model_validator(mode="after")
    def require_sample(self):
        if not self.fastening.inspect_code:
            raise ValueError("select one screw to assemble")
        if self.name.casefold() == "flangedesign":
            raise ValueError("assembly name conflicts with the flange")
        return self


def _info(source, kind, number, title, material, bounds, volume):
    box = Box(*(value for pair in zip(*bounds) for value in pair))
    return SourceInfo(source, kind, number, title, material, volume*density(material)*1e-9, box,
                      {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0., 0., 0.))})


def _check(condition, message):
    if not condition:
        raise ValueError(message)


@screening_only
def plan_flange_assembly(q, load, *, imports=None):
    from .detailing import plan_assembly_drawing
    from .learn.flange_assembly import bottom_targets, prepare_solids, verify_locations

    f = q.fastening
    plate = load(f.design.joint.plate)
    pin = load(f.design.joint.insert)
    trial = f.model_copy(update={"design": f.design.model_copy(update={"export_step": True})})
    built = load(f.design.built) if f.design.built else None
    result = screen_fastening(trial, plate, pin, load, built)
    report = dict(status="hold", review=result, material_basis=q.material_basis, motion_authorized=False,
                  sw_executed=False, assembly=None, drawing=None)
    if "diagnostic" not in result:
        return dict(report, issues=result["issues"])
    diag = result["diagnostic"]
    if any(s["unintended_mm3"] or not s["smooth_pilot_overlap_mm3"] for s in diag["sites"]):
        return dict(report, issues=["installed_geometry"])
    design = result["design"]
    part = PartSpec(**design["trial"]["part"])
    model = resolve_part(part)
    selected, = [c for c in f.candidates if c.code == diag["code"]]
    candidate, = [c for c in result["candidates"] if c["code"] == selected.code]
    raw = load(selected.source)
    _check(sha256(raw).hexdigest() == candidate["measured"]["sha256"], "screw source changed")
    solids, metrics, staged = prepare_solids(plate, pin, raw, model, built, design, candidate)
    root = part.part_no+"-A"
    external = {}
    sources = {}
    keys = {"Flange": "part:"+part.name}
    sources[keys["Flange"]] = SourceInfo(keys["Flange"], "part", part.part_no, part.title,
        part.material, model.volume_mm3*density(part.material)*1e-9, model.bbox, model.references)
    for role, material, title, kind, suffix in (
        ("Plate", q.plate_material, "试装底板", "part", "P"),
        ("Insert", q.insert_material, "浮动接头试件", "part", "I"),
        ("Screw", q.screw_material, "内六角螺钉试件", "standard", "S"),
    ):
        file = q.name+"_"+role+".SLDPRT"
        src = keys[role] = "file:"+file
        number = root+"-"+suffix
        metrics_row = metrics[role]
        sources[src] = _info(src, kind, number, title, material, metrics_row["bounds_mm"], metrics_row["volume_mm3"])
        external[role] = dict(file=file, part_no=number, title=title, kind=kind, material=material, **metrics_row)

    drop = design["joint"]["axial_play_mm"]/2
    poses = {"Plate": identity(), "Flange": identity(), "Insert": translate(0., 0., -drop)}
    for s, site in zip(diag["sites"], result["sites"], strict=True):
        poses[s["site"]] = translate(*site["entry_mm"][:2], site["seat_depth_mm"])
    components = [dict(id=k, source=keys["Screw" if k.startswith("Screw") else k],
                       place=dict(mode="fixed", offset=[row[3] for row in m[:3]])) for k, m in poses.items()]
    spec = AssemblySpec(name=q.name, part_no=root, title="浮动接头法兰试装", components=components,
                        mounting_sites=result["sites"], properties={"Designer": "AI", "CADMCP_REVIEW": "hold"})
    assembly = resolve_assembly(spec, sources.__getitem__)
    targets, first = bottom_targets(assembly, keys, solids)
    sheet = DrawingSpec(model=q.name, sheet="auto", scale="auto", orientation="landscape",
                        dimensions="none", sections="none", views=[dict(type=t) for t in ("front", "bottom", "left")],
                        balloon_view="bottom", balloon_targets_mm=targets,
                        title_block=dict(Project=f.design.project, designer="AI", revision="T1"),
                        notes=["中位固定试装，禁止采购、加工和上机。", "螺纹区按光杆和底孔简化，材料待核。",
                               "工具适配与承载未确认，禁止据此放行。"])
    _check(all(same_frame(i.transform, poses[i.component]) for i in assembly.instances), "changed assembly transform")
    proof = verify_locations(assembly, keys, solids, diag)
    plan = plan_assembly_drawing(sheet, assembly, frame_left_mm=25.)
    bom = assembly.bom()
    _check({row["source"]: row["qty"] for row in bom} == {v: 4 if k == "Screw" else 1 for k, v in keys.items()},
           "assembly BOM differs from sources")
    verify_bom(bom, plan.bom, plan.balloons)
    view, = [v for v in plan.views if v.type == "bottom"]
    cx, cy = view.origin_on_sheet
    box = assembly.bbox
    visible = {}
    for b in plan.balloons:
        u, v = b["anchor"]
        x = (box.xmin+box.xmax)/2 - (u-cx)/view.scale
        y = (box.ymin+box.ymax)/2 + (v-cy)/view.scale
        z, owner = first(x, y)
        _check(owner == b["instance"], "rounded balloon target is obscured")
        visible[owner] = [x, y, z]
    issues = list(dict.fromkeys(candidate["failures"]+["thread_unverified", "strength_unverified", "trial_materials"]))
    if any(b.get("overflow") for b in plan.balloons):
        issues.append("balloon_overflow")
    if imports is not None:
        imports.update(staged)
    return dict(report, issues=issues, selected_code=selected.code, sources=external, readback=proof,
                assembly=spec.model_dump(mode="json", exclude_none=True),
                drawing=sheet.model_dump(mode="json", exclude_none=True), bom=plan.bom,
                layout=dict(sheet=plan.sheet, scale=plan.scale, views=[v.type for v in plan.views],
                            bottom_first_hits_mm=visible,
                            balloons=plan.balloons, findings=plan.extra_findings),
                trial_mass_kg=assembly.mass_kg, part=design["trial"]["part"], part_drawing=design["trial"]["drawing"])


def verify_bom(assembly_rows, drawing_rows, balloons):
    """Drawing layout assigns its own numbers. Match identity before checking leaders."""
    def items(rows):
        return {r["part_no"]: (r["source"], r["title"], r["material"], r["qty"], sorted(r["instances"]))
                for r in rows}

    _check(len(assembly_rows) == len(drawing_rows) == len(items(assembly_rows)) and
           items(assembly_rows) == items(drawing_rows), "drawing BOM differs from assembly")
    _check(len(balloons) == len(drawing_rows) and
           {r["item"] for r in drawing_rows} == set(range(1, len(drawing_rows)+1)) and
           all(any(b["item"] == r["item"] and b["instance"] in r["instances"] and b["part_no"] == r["part_no"]
                   for b in balloons) for r in drawing_rows), "drawing balloons differ from assembly")
