"""Create inspection-only cylinder copies inside a private project workspace."""
from __future__ import annotations

import math
import shutil
from pathlib import Path

from ...changeset import _sha256
from ...cylinder_poses import CylinderPoses, plan_cylinder_poses
from .plate import _exact_box


def _solids(ex, config):
    model = ex.model
    if (ex._qi(model.ConfigurationManager, "ConfigurationManager").ActiveConfiguration.Name != config
            or model.Extension.ListExternalFileReferencesCount() != 0
            or model.ListAuxiliaryExternalFileReferencesCount() != 0):
        raise ValueError("expected a standalone part in the specified configuration")
    part = ex._qi(model, "PartDoc")
    return [ex._qi(b, "Body2") for b in part.GetBodies2(ex._k("swSolidBody", 0), False) or ()]


def _read(ex, solids):
    rows = []
    for body in solids:
        mass = body.GetMassProperties(1.)
        rows.append(dict(name=body.Name, box_mm=[1000*x for x in _exact_box(ex, body)],
                         volume_mm3=mass[3]*1e9, area_mm2=mass[4]*1e6, center_mm=[1000*x for x in mass[:3]]))
    return rows


def _move(ex, solids, moving, vector):
    m = ex.model
    m.ClearSelection2(True)
    try:
        data = m.SelectionManager.CreateSelectData()
        data.Mark = 1
        for b in solids:
            if b.Name in moving and not b.Select2(True, data):
                raise ValueError(f"cannot select moving body {b.Name}")
        if m.SelectionManager.GetSelectedObjectCount2(1) != len(moving):
            raise ValueError("wrong number of bodies selected")
        feature = m.FeatureManager.InsertMoveCopyBody2(
            *(v/1000 for v in vector), 0., 0., 0., 0., 0., 0., 0., False, 1)
        if feature is None or not m.ForceRebuild3(False):
            raise ValueError("could not rebuild the cylinder translation")
        feature = ex._qi(feature, "Feature")
        result = feature.GetErrorCode2()
        if (result[0] if isinstance(result, tuple) else result):
            raise ValueError(f"cylinder translation feature error {result}")
    finally:
        m.ClearSelection2(True)


def _validate_changed(before, after, moving, vector, *, shifts=None):
    # SW can rename the two moved bodies after rebuilding the feature.
    if (len(before) != len(after) or any(len({b["name"] for b in rows}) != len(rows)
                                        for rows in (before, after))
            or not moving.issubset({b["name"] for b in before})):
        raise ValueError("unexpected body inventory after translation")
    for b in (*before, *after):
        if not all(math.isfinite(b[k]) and b[k] > 0 for k in ("volume_mm3", "area_mm2")):
            raise ValueError("invalid solid body measurements")
    remaining = list(after)
    matches = {}
    for b in before:
        shift = (shifts or {}).get(b["name"], vector if b["name"] in moving else [0., 0., 0.])
        expected = [u + v for u, v in zip(b["box_mm"] + b["center_mm"], shift*3, strict=True)]
        candidates = [a for a in remaining if (b["name"] in moving or b["name"] == a["name"])
                      and all(math.isclose(b[k], a[k], rel_tol=1e-8, abs_tol=1e-5)
                              for k in ("volume_mm3", "area_mm2"))
                      and all(abs(x-y) <= 1e-5 for x, y in zip(expected, a["box_mm"]+a["center_mm"], strict=True))]
        if len(candidates) != 1:
            raise ValueError(f"cannot verify unique translation for {b['name']}")
        remaining.remove(candidates[0])
        matches[b["name"]] = candidates[0]["name"]
    return matches


def build_cylinder_pose(adapter, source: Path, destination: Path, request: CylinderPoses, offset_mm: float):
    """Internal batch operation. Source and new file are local staged siblings."""
    req = CylinderPoses.model_validate(request)
    report = plan_cylinder_poses(req)
    pose = next((p for p in report["poses"] if p["offset_mm"] == offset_mm), None)
    if type(offset_mm) not in (int, float) or pose is None:
        raise ValueError("expected a planned inspection position")
    spec = req.bodies
    moving = {spec.rod, spec.locknut}
    vector = pose["translation_mm"]
    seat = pose.get("locknut_translation_mm", vector)
    if (source.suffix.lower() != ".sldprt" or destination.suffix.lower() != ".sldprt"
            or destination.parent.resolve() != source.parent.resolve() or _sha256(source) != spec.source_sha256):
        raise ValueError("cylinder source or staging location mismatch")
    with source.open("rb") as src, destination.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    if _sha256(destination) != spec.source_sha256:
        raise ValueError("unexpected cylinder copy")
    with adapter._close_opened_documents(), adapter._native_document(
            destination, readonly=False, configuration=spec.configuration) as ex:
        solids = _solids(ex, spec.configuration)
        before = _read(ex, solids)
        entries = {b["name"]: b for b in before}
        if len(entries) != len(before) or set(entries) != moving.union(spec.fixed):
            raise ValueError("the fixed and moving groups must cover the exact source body inventory")
        end = "XYZ".index(spec.local_axis) + (3 if spec.alignment == req.drive.extends_toward else 0)
        for body, plane in ((spec.rod, spec.tip_mm), (spec.locknut, spec.locknut_face_mm)):
            if not math.isclose(entries[body]["box_mm"][end], plane, abs_tol=1e-5, rel_tol=0):
                raise ValueError(f"unexpected cylinder datum for {body}")
        if seat != vector:
            if any(vector):
                _move(ex, solids, {spec.rod}, vector)
            if any(seat):
                _move(ex, _solids(ex, spec.configuration), {spec.locknut}, seat)
        elif any(vector):
            _move(ex, solids, moving, vector)
        if any(vector) or any(seat):
            ex.op_save_document()
    with adapter._close_opened_documents(), adapter._native_document(
            destination, readonly=True, configuration=spec.configuration) as ex:
        after = _read(ex, _solids(ex, spec.configuration))
        matches = _validate_changed(before, after, moving, vector, shifts={spec.locknut: seat})
    if _sha256(source) != spec.source_sha256:
        raise ValueError("cylinder source changed")
    return dict(status="hold", production_release=False, request_sha256=report["request_sha256"], pose=pose,
                before=before, after=after, matches=matches, file=destination.name, sha256=_sha256(destination))
