"""Read a saved part's mass before any geometry query in a fresh document."""
from __future__ import annotations

import math
from pathlib import Path

from ...changeset import _sha256
from ...errors import CHECKS_NOT_PASSED, CadError


def measure(adapter, path: Path, configuration: str | None = None, *, with_inertia: bool = False) -> dict:
    path = path.resolve(strict=True)
    if path.suffix.lower() != ".sldprt" or adapter.sw.GetOpenDocumentByName(str(path)) is not None:
        raise CadError(CHECKS_NOT_PASSED, "a closed, saved SolidWorks part is required")
    digest = _sha256(path)
    with adapter._close_opened_documents(), adapter._native_document(
        path, configuration=configuration, readonly=True, close_after=True
    ) as ex:
        model = ex.model
        prop = model.Extension.CreateMassProperty()
        if with_inertia:
            prop.UseSystemUnits = True
        mass = float(prop.Mass)
        volume = float(prop.Volume)
        override = prop.OverrideMass
        if with_inertia:
            center = [float(v) * 1000 for v in prop.CenterOfMass]
        active = model.ConfigurationManager.ActiveConfiguration.Name
        if not active or (configuration is not None and active != configuration):
            raise CadError(CHECKS_NOT_PASSED, f"unexpected active configuration {active!r}")
        material, database = model.GetMaterialPropertyName2(active, "")
        part = ex._qi(model, "PartDoc")
        solids = part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
        bodies = []
        for item in solids:
            props = ex._qi(item, "Body2").GetMassProperties(1.)
            bodies.append({"volume_mm3": float(props[3]) * 1e9, "area_mm2": float(props[4]) * 1e6})
        data = dict(sha256=digest, configuration=active, configurations=list(model.GetConfigurationNames()),
                    material=material, database=database, mass_kg=mass, volume_mm3=volume * 1e9,
                    override_mass=override, bodies=bodies)
        if with_inertia:
            if len(bodies) != 1 or volume <= 0 or mass <= 0 or override:
                raise CadError(CHECKS_NOT_PASSED, "expected one solid with positive mass and no mass override")
            # IBody2.GetMassProperties at unit density returns the geometric
            # centroid and moments in SI. Scale only after checking the body.
            if len(props) != 12 or not math.isclose(props[5], volume, rel_tol=1e-8, abs_tol=1e-16):
                raise CadError(CHECKS_NOT_PASSED, "invalid unit-density solid")
            data.update(center_mm=center, solid_center_mm=[float(v)*1000 for v in props[:3]],
                        inertia_diagonal_kg_m2=[float(v)*mass/volume for v in props[6:9]])
    if _sha256(path) != digest:
        raise CadError(CHECKS_NOT_PASSED, "part changed during measurement")
    return data


def _rigid_matrix(values):
    """Read a SW row-vector transform as a proper column-vector transform in mm."""
    if (len(values) < 13 or not all(math.isfinite(x) for x in values[:13])
            or abs(values[12] - 1.) > 1e-8):
        return None
    rows = [[values[3*j+i] for j in range(3)] for i in range(3)]
    a, b, c = rows
    cross = [a[1]*b[2] - a[2]*b[1], a[2]*b[0] - a[0]*b[2], a[0]*b[1] - a[1]*b[0]]
    if (any(abs(math.hypot(*row) - 1) > 1e-8 for row in rows) or math.dist(cross, c) > 1e-8
            or abs(sum(x*y for x, y in zip(a, b))) > 1e-8
            or not all(math.isfinite(t * 1000) for t in values[9:12])):
        return None
    return [row + [values[9+i] * 1000] for i, row in enumerate(rows)] + [[0., 0., 0., 1.]]


def coincidence(adapter, paths, configurations):
    """Compare temporary solids. Keep property discrepancies independent of the result."""
    bodies = []
    for path, config in zip(paths, configurations, strict=True):
        if adapter.sw.GetOpenDocumentByName(str(path)) is not None:
            raise CadError(CHECKS_NOT_PASSED, "a closed, saved SolidWorks part is required")
        with adapter._close_opened_documents(), adapter._native_document(
            path, configuration=config, readonly=True, close_after=True
        ) as ex:
            if ex.model.ConfigurationManager.ActiveConfiguration.Name != config:
                raise CadError(CHECKS_NOT_PASSED, "configuration changed during solid comparison")
            solids = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
            if len(solids) != 1:
                raise CadError(CHECKS_NOT_PASSED, "expected a single body during solid comparison")
            try:
                body = ex._qi(ex._qi(solids[0], "Body2").Copy(), "Body2")
            except (AttributeError, TypeError, ex.pythoncom.com_error):
                body = None
            if body is None:
                return {"status": "unavailable", "reason": "copy_failed"}
            bodies.append(body)
    original, replica = bodies
    try:
        result = original.GetCoincidenceTransform2(replica, None)
        if not isinstance(result, tuple) or len(result) != 2:
            return {"status": "unavailable", "reason": "unexpected_result"}
        if result[0] is False:
            return {"status": "no_match"}
        if result[0] is not True or result[1] is None:
            return {"status": "unavailable", "reason": "unexpected_result"}
        matrix = _rigid_matrix(ex._qi(result[1], "MathTransform").ArrayData)
    except (AttributeError, TypeError, ValueError, ex.pythoncom.com_error):
        return {"status": "unavailable", "reason": "transform_read_failed"}
    if matrix is None:
        return {"status": "unavailable", "reason": "not_a_rigid_transform"}
    return {"status": "matched", "original_from_replica_mm": matrix}
