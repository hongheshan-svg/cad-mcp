"""Canonical twin-lug interface in the XY mounting frame, with the pin along X."""
from __future__ import annotations

from dataclasses import replace
import math
from typing import TYPE_CHECKING

from .part import PartSpec

if TYPE_CHECKING:
    from .resolve import ResolvedPart


def clevis_spec(*, part_no, material, length_mm, width_mm, base_mm, corner_mm, web_mm, ear_width_mm,
                ear_thickness_mm, gap_mm, height_mm, tip_chamfer_mm, axle_z_mm, axle_bore_mm,
                pitch_mm, clearance_bore_mm, head_bore_mm, recess_mm, material_density_kg_m3=None) -> PartSpec:
    """The open central channel spans the full base width even on a widened foot."""
    values = dict(Length=length_mm, Width=width_mm, Foot=base_mm, Corner=corner_mm, Web=web_mm,
                  EarWidth=ear_width_mm, Ear=ear_thickness_mm, Gap=gap_mm, Height=height_mm,
                  Tip=tip_chamfer_mm, AxisZ=axle_z_mm, PinBore=axle_bore_mm, Pitch=pitch_mm,
                  Bore=clearance_bore_mm, Head=head_bore_mm, Recess=recess_mm)
    if (not all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in values.values())
            or not all(isinstance(s, str) and s.strip() and s.strip() == s for s in (part_no, material))):
        raise ValueError("expected finite positive bracket dimensions, trial number and material")
    outer = gap_mm + 2*ear_thickness_mm
    setback = (length_mm-pitch_mm)/2
    r = axle_bore_mm/2
    if not (ear_width_mm <= width_mm and web_mm < base_mm and 2*corner_mm < min(length_mm, width_mm)
            and outer < length_mm-2*corner_mm and 2*tip_chamfer_mm < ear_width_mm
            and tip_chamfer_mm < height_mm-base_mm and 2*r < ear_width_mm
            and base_mm+r < axle_z_mm < height_mm-r
            and height_mm-axle_z_mm+ear_width_mm/2-tip_chamfer_mm > math.sqrt(2)*r
            and clearance_bore_mm < head_bore_mm < min(2*setback, pitch_mm-outer, width_mm)
            and setback+width_mm/2-corner_mm > head_bore_mm/math.sqrt(2) and recess_mm < base_mm):
        raise ValueError("overlapping or unsupported lug, edge cut or bore")
    outline = [
        ("-Length/2+Corner", "-Width/2"), ("Length/2-Corner", "-Width/2"),
        ("Length/2", "-Width/2+Corner"), ("Length/2", "Width/2-Corner"),
        ("Length/2-Corner", "Width/2"), ("-Length/2+Corner", "Width/2"),
        ("-Length/2", "Width/2-Corner"), ("-Length/2", "-Width/2+Corner")]
    ears = [("EarLeft", "-(Gap+Ear)/2"), ("EarRight", "(Gap+Ear)/2")]
    features = [dict(feature="boss", name=name, face="top", at="Foot", height="Height-Foot",
                     profile=dict(shape="rect", center=[x, 0], width="Ear", height="EarWidth"))
                for name, x in ears]
    features.extend([
        dict(feature="pocket", name="Fork", face="top", at="Foot", depth="Foot-Web",
             profile=dict(shape="rect", width="Gap", height="Width")),
        dict(feature="hole", type="counterbore", name="Mounts", face="top", at="Foot", size="Bore",
             counterbore=dict(diameter="Head", depth="Recess"), positions=[["-Pitch/2", 0], ["Pitch/2", 0]]),
        dict(feature="hole", type="simple", name="Axle", face="right", at="Gap/2+Ear",
             size="PinBore", positions=[[0, "AxisZ"]]),
        dict(feature="chamfer", name="EarTips", edges="points", size="Tip",
             points=[[x, y, "Height"] for _, x in ears for y in ("-EarWidth/2", "EarWidth/2")])])
    return PartSpec(name="ClevisMount", part_no=part_no, title="双耳固定座试件", material=material,
                    properties=dict(DesignedBy="AI", DrawnBy="AI", CADMCP_REVIEW="hold"),
                    parameters=values, surface_treatment="待核", features=features,
                    material_density_kg_m3=material_density_kg_m3,
                    base=dict(type="extrude", thickness="Foot", profile=dict(shape="polygon", points=outline)))


def _dimensions(spec):
    p = spec.parameters
    try:
        dims = dict(length_mm=p["Length"], width_mm=p["Width"], base_mm=p["Foot"], corner_mm=p["Corner"],
                    web_mm=p["Web"], ear_width_mm=p["EarWidth"], ear_thickness_mm=p["Ear"], gap_mm=p["Gap"],
                    height_mm=p["Height"], tip_chamfer_mm=p["Tip"], axle_z_mm=p["AxisZ"],
                    axle_bore_mm=p["PinBore"], pitch_mm=p["Pitch"], clearance_bore_mm=p["Bore"],
                    head_bore_mm=p["Head"], recess_mm=p["Recess"])
    except KeyError as exc:
        raise ValueError("missing bracket parameter") from exc
    if spec != clevis_spec(part_no=spec.part_no, material=spec.material,
                           material_density_kg_m3=spec.material_density_kg_m3, **dims):
        raise ValueError("expected an unmodified clevis feature recipe")
    return dims


def is_clevis(spec: PartSpec) -> bool:
    """Match the complete recipe including expressions, without resolving a part."""
    if not isinstance(spec, PartSpec) or spec.name != "ClevisMount":
        return False
    try:
        _dimensions(spec)
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def corrected_clevis(spec: PartSpec, resolved: ResolvedPart) -> ResolvedPart:
    """Through-all crosses air between the lugs. Only solid walls lose mass."""
    if not is_clevis(spec):
        return resolved
    if resolved.name != spec.name or resolved.parameters != spec.parameters:
        raise ValueError("clevis resolved with different parameters")
    p = resolved.parameters
    foot = (p["Length"]*p["Width"]-2*p["Corner"]**2)*p["Foot"] - p["Gap"]*p["Width"]*(p["Foot"]-p["Web"])
    ear = p["Ear"]*((p["Height"]-p["Foot"])*p["EarWidth"]-p["Tip"]**2-math.pi*(p["PinBore"]/2)**2)
    hole = math.pi/4*(p["Head"]**2*p["Recess"] + p["Bore"]**2*(p["Foot"]-p["Recess"]))
    volume = foot + 2*(ear-hole)
    return replace(resolved, volume_mm3=volume, mass_kg=volume*resolved.density*1e-9)
