"""Editable, flat-ended solid pin for dimensional trials only."""
import base64
import hashlib
import math

from ..ir import DrawingSpec, PartSpec
from ..ir.resolve import ResolvedPart, resolve_part
from ..stepped_joint import _rigid_matrix
from ..trial_project import TrialUse
from .bench_export import _roundtrip
from .step_change import _difference
from .step_pair import _bounds, _mounted, _read, _volume


def pin_use(*, part_no: str, diameter_mm: float, length_mm: float, source: str, material: str,
            quantity: int = 1, title: str = "平端靠销试件", surface_treatment: str = "待核", sheet: str = "A4") -> dict:
    """Make one queue entry. The supplied material is for modelling, not a purchase specification."""
    if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in (diameter_mm, length_mm)):
        raise ValueError("expected positive finite pin diameter and length")
    part = PartSpec(name="Pin_" + part_no, part_no=part_no, title=title, material=material,
                    category="machined", surface_treatment=surface_treatment,
                    parameters={"Diameter": diameter_mm, "Length": length_mm},
                    base=dict(type="shaft", steps=[dict(length="Length", diameter="Diameter")]))
    resolve_part(part)
    drawing = DrawingSpec(model=part.name, sheet=sheet, title_block={"designer": "AI"},
                          notes=["材料、热处理、配合、防脱及强度待核。", "仅供评审，禁止投产。"])
    use = TrialUse(source=source, quantity=quantity, part=part, drawing=drawing)
    return {**use.model_dump(mode="json", exclude={"drawing"}), "drawing": drawing.planning_payload()}


def _supported(p: ResolvedPart) -> bool:
    return (p.base_type == "shaft" and len(p.shaft_steps) == 1 and not any((
        p.shaft_end_tapers, p.shaft_chamfer, p.shoulder_fillets, p.shaft_features, p.shaft_bores,
        p.flange_holes, p.cross_holes, p.end_holes, p.center_holes, p.holes, p.pockets, p.bosses,
        p.finishes, p.gear, p.casting)))


def _measure(solid, diameter, length):
    """Read the analytic wall radius and the two end planes, allowing STEP face splits."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED

    from .locator_walls import _items
    from .pad_support import _area

    tol = 2e-6
    diameters, walls, ends = [], [], [[], []]
    for face in _items(solid, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() == GeomAbs_Cylinder:
            cylinder = surf.Cylinder()
            axis = cylinder.Axis()
            if (face.Orientation() != (TopAbs_FORWARD if cylinder.Position().Direct() else TopAbs_REVERSED)
                    or math.hypot(*axis.Location().Coord()[:2]) > tol
                    or math.hypot(*axis.Direction().Coord()[:2]) > 1e-9
                    or abs(2*cylinder.Radius()-diameter) > tol):
                raise ValueError("pin wall diameter, axis or position changed")
            diameters.append(2*cylinder.Radius())
            walls.append(_area(face))
        elif surf.GetType() == GeomAbs_Plane:
            axis = surf.Plane().Axis()
            z = axis.Location().Z()
            side = int(z > length/2)
            if math.hypot(*axis.Direction().Coord()[:2]) > 1e-9 or abs(z-side*length) > tol:
                raise ValueError("pin end position or direction changed")
            ends[side].append((z, _area(face)))
        else:
            raise ValueError("unexpected pin surface")
    if (not diameters or not all(ends)
            or not math.isclose(math.fsum(walls), math.pi*diameter*length, abs_tol=tol)
            or any(not math.isclose(math.fsum(a for _, a in end), math.pi*diameter**2/4, abs_tol=tol)
                   for end in ends)
            or not math.isclose(_volume(solid), math.pi*diameter**2*length/4, abs_tol=tol)):
        raise ValueError("incomplete cylindrical wall, end face or solid pin")
    z0, z1 = [end[0][0] for end in ends]
    return dict(diameter_mm=diameters[0], length_mm=z1-z0, ends_z_mm=[z0, z1])


def export_trial_pin(p: ResolvedPart, source: bytes | None = None, *, source_to_part=None) -> dict:
    """Nominal pin along +Z, with optional comparison in the pin's local coordinates."""
    from .step_access import _cylinder

    if not _supported(p):
        raise ValueError("expected one flat-ended solid shaft step without cuts")
    if source_to_part is not None:
        if source is None:
            raise ValueError("source registration requires STEP bytes")
        _rigid_matrix(source_to_part)
    length, diameter = p.shaft_steps[0]
    if not math.isclose(p.volume_mm3, math.pi*diameter**2*length/4, abs_tol=1e-6):
        raise ValueError("inconsistent solid pin volume")
    body = _cylinder((0, 0, 0), (0, 0, 1), diameter/2, 0, length)
    restored, raw = _roundtrip({"Pin": body})
    saved = restored["Pin"]
    reading = _measure(saved, diameter, length)
    if not _difference(body, saved)["same_solid"]:
        raise ValueError("pin changed on STEP roundtrip")
    difference = None
    if source is not None:
        reference = _read(source)
        if source_to_part is not None:
            reference = _mounted(reference, source_to_part[:3])
        difference = _difference(reference, saved)
        if difference["same_solid"]:
            _measure(reference, diameter, length)
    return dict(scope="trial_pin", passed=difference is None or difference["same_solid"], **reading,
                source_checked=source is not None, source_to_part=source_to_part,
                source_sha256=hashlib.sha256(source).hexdigest() if source is not None else None,
                difference=difference, volume_mm3=_volume(saved), bounds_mm=_bounds(saved),
                step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                native_verified=False, strength_verified=False, production_release=False, purchase_authorized=False)
