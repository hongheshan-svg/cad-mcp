"""Offline six-body transfer review. Independent of native assembly evidence."""
import base64
from hashlib import sha256
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.assembly_resolve import apply, invert_rigid, matmul, same_frame, translate
from .ir.common import Strict
from .jaw_grip_trial import _targets
from .jaw_pickup import Pose
from .jaw_route import JawRoute, Offset, review_route
from .stepped_joint import _rigid_matrix


class TransferTarget(Strict):
    basis: Label = Field(description="终点工件与起点同一零件坐标系的登记依据，不得用另一版本的局部坐标")
    drive_from_product_mm: Pose = Field(description="终点工件在起点气爪坐标系中的目标位姿")
    datum_mm: Offset = Field(description="在工件局部坐标系中比较两端位置的同一工艺基准点")

    @model_validator(mode="after")
    def rigid(self):
        _rigid_matrix(self.drive_from_product_mm)
        return self


class TrialRoute(JawRoute):
    destination: TransferTarget | None = None


def _arrival(route, initial):
    if not route.destination:
        return dict(status="unresolved", issues=["missing_destination"])
    target = route.destination.drive_from_product_mm
    datum = route.destination.datum_mm
    actual = matmul(translate(*route.offsets_mm[-1]), initial)
    rotation = matmul(target, invert_rigid(actual))
    sine = math.hypot(rotation[2][1]-rotation[1][2], rotation[0][2]-rotation[2][0],
                      rotation[1][0]-rotation[0][1])/2
    cosine = (sum(rotation[i][i] for i in range(3))-1)/2
    angle = math.degrees(math.atan2(sine, cosine))
    offset = [a-b for a, b in zip(apply(target, datum), apply(actual, datum))]
    issues = []
    if angle > 1e-6:
        issues.append("orientation_change")
    if math.hypot(*offset) > 1e-6:
        issues.append("datum_mismatch")
    if not issues and not same_frame(actual, target):
        issues.append("frame_mismatch")
    return dict(status="blocked" if issues else "matched", issues=issues,
                rotation_deg=angle, target_minus_actual_mm=offset, actual_mm=actual)


def _review(route, moving, load_scene, proof):
    if load_scene is None or len(moving) != 6:
        raise ValueError("expected the registered scene and all six reopened contact bodies")
    fixed, members = load_scene(route)
    result = review_route(route, moving, fixed, proof["sha256"], members=members, diagnose_transfer=True)
    result["contact_step_sha256"] = result.pop("assembly_sha256")
    result.update(native_verified=False, mechanism_declared=route.mechanism is not None,
                  arrival=_arrival(route, proof["drive_from_product_mm"]))
    return result


def contact_trials(study, spec, saved, solids, products, remount, group, load_scene, heads):
    from .learn.jaw_contact_trial import export_contact

    loads = study.grip
    targets, transfers = {}, {}
    for key in group["products"]:
        route = (study.routes or {}).get(key)
        if not (route or loads):
            continue
        moving = {}
        raw, proof = export_contact(spec, saved, solids, products, key, remount, _capture=moving)
        if not proof["passed"] or proof["solid_count"] != 6 or proof["sha256"] != sha256(raw).hexdigest():
            raise ValueError("contact trial did not round-trip")
        if study.export_step:
            proof["step_base64"] = base64.b64encode(raw).decode("ascii")
        product = spec["request"]["pickup"]["products"][key]
        if loads:
            targets[key] = _targets(loads.products[key], loads.preload_trials, proof,
                                    product["error_mm"], group["support"][key]["lower_mm2"])
        if route:
            if study.release:
                from .jaw_release import capture_head

                heads[key] = capture_head(moving, proof, spec["request"])
                if key in (study.top_pickup or {}):
                    heads[key].update(center=proof["product_center_mm"], mass=targets[key]["trial_upper_kg"],
                                      initial=proof["drive_from_product_mm"])
            result = _review(route, moving, load_scene, proof)
            # Return the (potentially large) STEP once even when both screens run.
            if not loads:
                result["contact"] = proof
            result["part_no"] = group["part_no"]
            transfers[key] = result
        moving.clear()
    return targets, transfers


def _station(keys, results):
    missing = sorted(keys-results.keys())
    summary = dict(missing=missing, common_paths=[], selection_credit=False)
    if missing:
        return dict(summary, status="incomplete")
    # Path indices or lift values alone do not identify an entire motion.
    # Compare every waypoint in the common local pickup frame.
    by_product = {key: {tuple(map(tuple, p["points_mm"])): i for i, p in enumerate(results[key]["paths"])}
                  for key in sorted(keys)}
    shared = set.intersection(*(set(values) for values in by_product.values()))
    for points in sorted(shared):
        indices = {k: lookup[points] for k, lookup in by_product.items()}
        paths = {k: results[k]["paths"][i] for k, i in indices.items()}
        blocked = [k for k, path in paths.items() if path["status"] == "blocked"]
        unknown = [k for k, path in paths.items() if path["status"] == "unresolved"]
        status = "blocked" if blocked else "unresolved" if unknown else "clear"
        summary["common_paths"].append(dict(indices=indices, points_mm=points, status=status,
                                            blocked=blocked, unresolved=unknown,
                                            length_mm=next(iter(paths.values()))["length_mm"]))
    rows = summary["common_paths"]
    rows.sort(key=lambda row: row["length_mm"])
    states = {r["status"] for r in rows}
    status = next((s for s in ("clear", "unresolved", "blocked") if s in states), "no_common_path")
    mismatched = sorted(k for k in keys if results[k]["arrival"]["status"] == "blocked")
    unknown = sorted(k for k in keys if results[k]["arrival"]["status"] == "unresolved")
    overall = "blocked" if mismatched else "unresolved" if unknown and status == "clear" else status
    return dict(summary, path_status=status, status=overall,
                destination_mismatch=mismatched, destination_unverified=unknown)


def summarize_routes(study, results):
    if study.routes.keys() != results.keys():
        raise ValueError("incomplete route trial results")
    stations = {name: _station(set(seq), results) for name, seq in study.batches.items()}
    return dict(scope="registered_scenes_common_local_offsets_only", products=results, stations=stations,
                native_verified=False, motion_authorized=False, purchase_authorized=False, production_release=False)
