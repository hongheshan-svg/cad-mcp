"""Two straight, concentric pin steps. The projecting end is Z=0 and the flange is last."""
import base64
import hashlib
import math

from ..ir.resolve import ResolvedPart, resolve_part
from ..stepped_joint import _rigid_matrix
from ..traverse_trial import _walls
from ..trial_project import TrialUse
from .backed_joint import _planes
from .bench_export import _roundtrip
from .channel_export import _solid
from .pad_support import _area
from .step_change import _difference
from .step_pair import _bounds, _mounted, _read, _volume
from .trial_pin import pin_use


def flange_pin_use(*, part_no: str, diameter_mm: float, length_mm: float, flange_diameter_mm: float,
                   flange_thickness_mm: float, source: str, quantity: int, material: str,
                   title: str = "凸缘靠销试件", surface_treatment: str = "待核", sheet: str = "A4") -> dict:
    """length_mm is the overall length including the flange."""
    entry = pin_use(part_no=part_no, diameter_mm=diameter_mm, length_mm=length_mm,
                    source=source, quantity=quantity, material=material, title=title,
                    surface_treatment=surface_treatment, sheet=sheet)
    if (any(type(v) not in (int, float) or not math.isfinite(v)
            for v in (flange_diameter_mm, flange_thickness_mm))
            or not (diameter_mm < flange_diameter_mm and 0 < flange_thickness_mm < length_mm)):
        raise ValueError("expected a wider tail flange thinner than the overall pin length")
    part = entry["part"]
    part["properties"]["TrialGeometry"] = "FlangePin"
    part["parameters"].update(FlangeDiameter=flange_diameter_mm, FlangeThickness=flange_thickness_mm)
    part["base"] = dict(type="shaft", chamfer=0, steps=[
        dict(length="Length-FlangeThickness", diameter="Diameter"),
        dict(length="FlangeThickness", diameter="FlangeDiameter")])
    use = TrialUse.model_validate(entry)
    resolve_part(use.part)
    return {**use.model_dump(mode="json", exclude={"drawing"}), "drawing": use.drawing.planning_payload()}


def _supported(p: ResolvedPart) -> bool:
    return (p.base_type == "shaft" and len(p.shaft_steps) == 2 and p.shaft_steps[0][1] < p.shaft_steps[1][1]
            and not any((p.shaft_end_tapers, p.shaft_chamfer, p.shoulder_fillets, p.shaft_features, p.shaft_bores,
                         p.flange_holes, p.cross_holes, p.end_holes, p.center_holes, p.holes, p.pockets,
                         p.bosses, p.finishes, p.gear, p.casting)))


def _measure(solid, diameter, length, flange_diameter, flange_thickness):
    """Require the complete outer wall of each step and a rear-facing annular shoulder."""
    shoulder = length - flange_thickness
    expected = [(0., 0., diameter, 0., shoulder), (0., 0., flange_diameter, shoulder, length)]
    walls = sorted(_walls(solid, 2, inner=False), key=lambda wall: wall[3])
    if len(walls) != 2 or any(math.dist(w, e) > 2e-6 for w, e in zip(walls, expected, strict=True)):
        raise ValueError("missing or changed flanged pin diameter, axis or axial span")
    (_, _, d, tip, seat), (_, _, big, seat2, tail) = walls
    if abs(seat2-seat) > 1e-6:
        raise ValueError("discontinuous flange shoulder")
    for z, sign, area in ((tip, -1, d**2), (seat, -1, big**2-d**2), (tail, 1, big**2)):
        actual = math.fsum(_area(f) for f in _planes(solid, z, sign))
        if not math.isclose(actual, math.pi/4*area, rel_tol=1e-7, abs_tol=2e-6):
            raise ValueError("missing or changed flat end or annular flange shoulder")
    return dict(diameter_mm=d, length_mm=tail-tip, shank_length_mm=seat-tip,
                flange_diameter_mm=big, flange_thickness_mm=tail-seat, ends_z_mm=[tip, tail], shoulder_z_mm=seat)


def export_flange_pin(p: ResolvedPart, source: bytes | None = None, *, source_to_part=None) -> dict:
    """Export a nominal solid and optionally compare an independently registered STEP."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    from .step_access import _cylinder

    if not _supported(p):
        raise ValueError("expected two flat-ended solid pin steps with a larger tail flange")
    if source_to_part is not None:
        if source is None:
            raise ValueError("source registration requires STEP bytes")
        _rigid_matrix(source_to_part)
    (shank, diameter), (thickness, flange) = p.shaft_steps
    length = shank + thickness
    shank_body = _cylinder((0, 0, 0), (0, 0, 1), diameter/2, 0, shank)
    head = _cylinder((0, 0, 0), (0, 0, 1), flange/2, shank, length)
    fused = BRepAlgoAPI_Fuse(shank_body, head)
    if not fused.IsDone():
        raise ValueError("failed to join the flange to its shank")
    body = _solid(fused.Shape())
    restored, raw = _roundtrip({"Pin": body})
    saved = restored["Pin"]
    reading = _measure(saved, diameter, length, flange, thickness)
    if not math.isclose(_volume(saved), p.volume_mm3, abs_tol=1e-6) or not _difference(body, saved)["same_solid"]:
        raise ValueError("flanged pin volume or material changed on STEP roundtrip")
    difference = None
    if source is not None:
        reference = _read(source)
        if source_to_part is not None:
            reference = _mounted(reference, source_to_part[:3])
        difference = _difference(reference, saved)
        if difference["same_solid"]:
            _measure(reference, diameter, length, flange, thickness)
    return dict(scope="trial_flange_pin", passed=difference is None or difference["same_solid"], **reading,
                source_checked=source is not None, source_to_part=source_to_part,
                source_sha256=hashlib.sha256(source).hexdigest() if source is not None else None,
                difference=difference, volume_mm3=_volume(saved), bounds_mm=_bounds(saved),
                step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                native_verified=False, strength_verified=False, production_release=False, purchase_authorized=False)
