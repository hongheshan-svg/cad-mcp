"""Six-body static first-touch STEP using the remounted JawFit campaign geometry."""
from hashlib import sha256
from itertools import combinations
import math
from pathlib import Path

from ..ir.assembly_resolve import matmul, rotate_xyz, same_frame, translate
from ..jaw_contact import _patch
from ..jaw_fit import EPS, JawFit, _audit, _interface
from ..jaw_pickup import _planes
from ..stepped_joint import _numbers, _rigid_matrix
from .bench_export import _roundtrip
from .step_change import _difference
from .step_pair import _bounds, _common, _mounted


_FINGERS = ("Minus", "Plus")


def _placements(req, trial, remount, delta):
    components = trial["assembly"]["components"]
    if ([c["id"] for c in components] != ["Drive", *_FINGERS]
            or trial["part"]["part_no"] != req.part_no
            or components[0]["source"] != "file:"+Path(req.drive.native).name):
        raise ValueError("jaw contact trial references do not match registration")
    poses = {}
    for component, sign in zip(components, (0, -1, 1), strict=True):
        name, place = component["id"], component["place"]
        if (place["mode"] != "fixed" or place["to"] != "ASM.CS_Origin"
                or place["align"] != "CS_Origin" or component.get("array")):
            raise ValueError("expected three fixed jaw trial occurrences")
        offset, angles = (_numbers(place[k], 3) for k in ("offset", "rotate"))
        if not sign:
            if any(offset) or any(angles):
                raise ValueError("drive must be at the trial origin")
            continue
        base = _rigid_matrix(remount["drive_from_finger_mm"][name])
        if (component["source"] != "part:"+trial["part"]["name"]
                or not same_frame(matmul(translate(*offset), rotate_xyz(*angles)), base, tol=1e-8)):
            raise ValueError(f"stale remounted finger placement: {name}")
        poses[name] = matmul(translate(0, sign*delta, 0), base)
    return poses


def _touch(item, work, fingers, row, edge):
    patches = []
    for sign, name, finger, expected in zip((-1, 1), _FINGERS, fingers, row["sides"], strict=True):
        y = sign*edge
        patch = _patch(list(_planes(work, sign, y)), list(_planes(finger, -sign, y)))
        area = patch["area_mm2"]
        target, = _numbers([expected["area_mm2"]], 1)
        if (area <= 0 or area+EPS < item.min_area_mm2 or abs(area-target) > EPS
                or abs(patch["center_mm"][1]-y) > EPS):
            raise ValueError(f"missing or changed contact patch: {name}")
        if _common(work, finger):
            raise ValueError(f"product penetrates {name}")
        patches.append(dict(patch, side=name, overlap_mm3=0.))
    return patches


def _export(spec, saved, solids, products, key, remount, capture):
    req = JawFit.model_validate(spec["request"])
    pickup = remount["pickup"]
    if (not req.pickup or key not in req.pickup.products or key not in products or len(solids) != 3
            or remount["fit"]["seated"] is not True or pickup["issues"]
            or pickup["source"] != req.pickup.model_dump(mode="json")):
        raise ValueError("expected a matching, seated jaw remount with registered pickup")
    item, row = req.pickup.products[key], pickup["products"][key]
    if [s["side"] for s in row["sides"]] != [-1, 1]:
        raise ValueError("expected both ordered jaw contact records")
    delta, plus = _numbers([s["contact_at_mm"] for s in row["sides"]], 2)
    if not 0 < min(delta, plus) <= max(delta, plus) <= req.pickup.travel_mm or abs(delta-plus) > 1e-7:
        raise ValueError("expected simultaneous positive travel within the registered stroke")
    opening, = _numbers([pickup["opening_mm"]], 1)
    # This is the local contact plane, including for a land inside protruding ribs.
    edge = opening/2+delta
    poses = _placements(req, spec["trial"], remount, delta)
    seats, _ = _interface(solids, req.mouth_mm)
    moves = [0., 0., 0.]
    for sign, (index, _, _) in zip((-1, 1), seats, strict=True):
        moves[index] = sign*delta
    models = {f"Drive{i}": _mounted(body, translate(0, moves[i], 0)[:3])
              for i, body in enumerate(solids)}
    models.update({name: _mounted(saved, pose[:3]) for name, pose in poses.items()})
    registration = _rigid_matrix(item.drive_from_product_mm)
    models["Product"] = _mounted(products[key], registration[:3])
    if any(math.dist(actual, _numbers(expected, 3)) > EPS
           for actual, expected in zip(_bounds(models["Product"]), row["bounds_mm"], strict=True)):
        raise ValueError("product bounds differ from remount")

    reopened, raw = _roundtrip(models, max_bytes=8 << 20)
    if reopened.keys() != models.keys():
        raise ValueError("expected six registered bodies on contact readback")
    for name, body in models.items():
        if not _difference(body, reopened[name])["same_solid"]:
            raise ValueError(f"contact STEP changed placed geometry: {name}")
    work = reopened["Product"]
    drive = [reopened[f"Drive{i}"] for i in range(3)]
    fingers = [reopened[name] for name in _FINGERS]
    seats, _ = _interface(drive, req.mouth_mm)
    fit = _audit(req, drive, seats, fingers)
    if not fit["seated"]:
        raise ValueError("contact STEP fingers not seated on sliders")
    if any(_common(a, b) for a, b in combinations([work, *drive], 2)):
        raise ValueError("drive or product interference at contact")
    patches = _touch(item, work, fingers, row, edge)
    # Curved faces can bias the fixed-order volume integral used for quick
    # interference checks. Use adaptive integration for mass and lever trials.
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(work, props, 1e-9, True, False)
    volume, center = props.Mass(), list(props.CentreOfMass().Coord())
    if not math.isfinite(volume) or volume <= 0 or not all(map(math.isfinite, center)):
        raise ValueError("invalid contact product volume or centroid")
    if capture is not None:
        capture.update(Product=work, Minus=fingers[0], Plus=fingers[1])
        capture.update({f"Drive[{i}]": body for i, body in enumerate(drive)})
    return raw, dict(passed=True, sha256=sha256(raw).hexdigest(), solid_count=len(reopened),
                     product=key, product_center_mm=center, product_volume_mm3=volume,
                     drive_from_product_mm=registration, drive_from_finger_mm=poses,
                     contact_at_mm=delta, patches=patches, fit=fit, roundtrip_same_solids=True,
                     native_verified=False, motion_authorized=False, production_release=False)


def export_contact(spec, saved, solids, products, key, remount, *, _capture=None) -> tuple[bytes, dict]:
    """Use authenticated, already loaded bodies. No product or drive file is opened here."""
    try:
        return _export(spec, saved, solids, products, key, remount, _capture)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"cannot validate jaw contact STEP: {type(exc).__name__}") from exc
