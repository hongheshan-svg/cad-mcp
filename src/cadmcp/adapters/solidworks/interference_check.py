"""Recheck a possible two-part assembly interference with temporary native solids."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path

from .executor import MM
from .part_properties import _rigid_matrix


def component_solids(ex, component):
    kind = ex._k("swSolidBody", 0)
    com_error = getattr(ex.pythoncom, "com_error", OSError)
    try:
        result = component.GetBodies3(kind, None)
    except (TypeError, com_error):
        info = ex.win32.VARIANT(ex.pythoncom.VT_BYREF | ex.pythoncom.VT_VARIANT, None)
        result = component.GetBodies3(kind, info)
    if isinstance(result, tuple) and len(result) == 2 and (result[0] is None or isinstance(result[0], (tuple, list))):
        result = result[0]
    return tuple(result or ())


def placed_solid(ex, component, body, *, expected_pose=None):
    body = ex._qi(ex._qi(body, "Body2").Copy(), "Body2")
    transform = ex._qi(component.Transform2, "MathTransform")
    if expected_pose is not None and (transform is None or _rigid_matrix(transform.ArrayData) != expected_pose):
        raise ValueError(f"{component.Name2}: placement changed while copying the solid")
    if body is None or transform is None or not body.ApplyTransform(transform):
        raise ValueError(f"could not place the temporary solid for {component.Name2} in assembly coordinates")
    return body


def _single_solid(ex, component, *, expected_pose=None):
    bodies = component_solids(ex, component)
    if len(bodies) != 1:
        raise ValueError(f"{component.Name2} has {len(bodies)} resolved solid bodies")
    return placed_solid(ex, component, bodies[0], expected_pose=expected_pose)


def _kernel_result(ex, modeler, left, right, coincident):
    measure = modeler.CheckInterferenceBetweenTwoBodies
    com_error = getattr(ex.pythoncom, "com_error", OSError)
    try:
        result = measure(left, right, coincident, None, None, None)
    except (TypeError, com_error):
        outputs = [ex.win32.VARIANT(ex.pythoncom.VT_BYREF | ex.pythoncom.VT_VARIANT, None) for _ in range(3)]
        returned = measure(left, right, coincident, *outputs)
        result = returned if isinstance(returned, tuple) else (returned, *(out.value for out in outputs))
    if not isinstance(result, tuple) or len(result) != 4 or not result[0]:
        raise ValueError("the SolidWorks modeler did not return a complete interference check")
    _, left_faces, right_faces, bodies = result
    regions = []
    for raw in bodies or ():
        body = ex._qi(raw, "Body2")
        mass = body.GetMassProperties(1.0)
        box = body.GetBodyBox()
        if not mass or len(mass) < 4 or not box or len(box) != 6:
            raise ValueError("the modeler returned an interference body without mass or bounds")
        center = [float(value) / MM for value in mass[:3]]
        volume = float(mass[3]) / MM ** 3
        bounds = [float(value) / MM for value in box]
        if (not all(map(math.isfinite, [volume, *center, *bounds])) or volume < 0
                or any(not lo <= point <= hi for lo, point, hi in zip(bounds[:3], center, bounds[3:], strict=True))):
            raise ValueError("the modeler returned invalid interference-body measurements")
        regions.append({"volume_mm3": volume, "centroid_mm": center, "body_box_mm": bounds})
    return {"face_counts": [len(left_faces or ()), len(right_faces or ())], "regions": regions}


def _saved_pair(ex, components):
    """Read values, not mutable COM wrappers, for comparison across the modeler call."""
    locations = []
    digests = {}
    for component in components:
        name = component.Name2
        state = component.GetSuppression2()
        if (not isinstance(name, str) or not name.strip() or type(state) is not int or state not in (2, 3)):
            raise ValueError(f"{name}: expected a resolved occurrence")
        path = Path(component.GetPathName())
        doc = ex._qi(component.GetModelDoc2(), "ModelDoc2")
        loaded = Path(doc.GetPathName()) if doc is not None else None
        if (not path.is_absolute() or path.suffix.casefold() != ".sldprt" or loaded is None
                or not loaded.is_absolute() or not path.is_file() or path.resolve() != loaded.resolve()):
            raise ValueError(f"{name} does not resolve to its saved part")
        if doc.GetSaveFlag() is not False:
            raise ValueError(f"{name}: unsaved or unknown part state")
        config = component.ReferencedConfiguration
        active = doc.ConfigurationManager.ActiveConfiguration.Name
        if not isinstance(config, str) or not config.strip() or active != config:
            # A valid alternate configuration may exist, but switching it would
            # change the assembly being measured. Leave that pair unconfirmed.
            raise ValueError(f"{name}: cannot verify referenced configuration {config!r} with active {active!r}")
        data = ex._qi(component.Transform2, "MathTransform").ArrayData
        pose = _rigid_matrix(data)
        if pose is None:
            raise ValueError(f"{name}: expected a rigid occurrence placement")
        path = path.resolve()
        if path not in digests:
            with path.open("rb") as stream:
                digests[path] = hashlib.file_digest(stream, "sha256").hexdigest()
        locations.append(dict(instance=name, file=str(path), configuration=config, suppression=state,
                              matrix_mm=pose, sha256=digests[path]))
    if len({row["instance"].casefold() for row in locations}) != 2:
        raise ValueError("independent solid measurement requires two distinct occurrences")
    return locations


def recheck_possible_interference(ex, components):
    if len(components) != 2:
        return {"status": "unmeasured", "reason": "independent solid measurement requires two occurrences"}
    locations = []
    com_error = getattr(ex.pythoncom, "com_error", OSError)
    try:
        resolved = [ex._qi(raw, "Component2") for raw in components]
        locations = _saved_pair(ex, resolved)
        left, right = (_single_solid(ex, component, expected_pose=row["matrix_mm"])
                       for component, row in zip(resolved, locations, strict=True))
        modeler = ex._qi(ex.sw.GetModeler(), "Modeler")
        measured = _kernel_result(ex, modeler, left, right, False)
        if _saved_pair(ex, resolved) != locations:
            raise ValueError("the saved part, configuration or occurrence placement changed during measurement")
        volume = math.fsum(region["volume_mm3"] for region in measured["regions"])
        return {"status": "positive_volume" if volume > 0 else "no_positive_volume",
                "occurrences": locations, "volume_mm3": volume, **measured}
    except (AttributeError, TypeError, ValueError, ArithmeticError, OSError, com_error) as exc:
        return {"status": "unmeasured", "occurrences": locations, "reason": str(exc)}


def _scale_copy(ex, body, factor):
    """Only called on detached solids already placed in assembly coordinates."""
    before = body.GetMassProperties(1.)
    transform = ex.math.CreateTransform([1., 0., 0., 0., 1., 0., 0., 0., 1.,
                                         0., 0., 0., float(factor), 0., 0., 0.])
    if not body.ApplyTransform(transform):
        raise ValueError("could not scale the temporary solid")
    after = body.GetMassProperties(1.)
    if (not before or not after or min(len(before), len(after)) < 4
            or not all(math.isfinite(v) for v in (*before[:4], *after[:4]))
            or before[3] <= 0 or not math.isclose(after[3], before[3]*factor**3, rel_tol=1e-6)
            or math.dist([x*factor for x in before[:3]], after[:3]) > 1e-7):
        raise ValueError("scaled solid volume or centroid did not follow the transform")


def probe_volume(ex, names, measurement):
    """Compare positive volumes at multiple scales without changing the interference verdict."""
    assembly = ex._qi(ex.model, "AssemblyDoc")
    matches = [c for c in assembly.GetComponents(True) or () if c.Name2 in names]
    by_name = {c.Name2: c for c in matches}
    if len(matches) != 2 or set(by_name) != set(names):
        raise ValueError("expected two distinct top-level component names")
    components = [by_name[n] for n in names]
    hits = [h for h in measurement["interferences"] if set(h["components"]) == set(names)]
    volume = math.fsum(h["volume_mm3"] for h in hits)
    if volume <= 0 or any(set(h["components"]) == set(names) for h in measurement["unconfirmed_interferences"]):
        raise ValueError("choose a confirmed positive interference pair")
    for c in components:
        doc = ex._qi(c.GetModelDoc2(), "ModelDoc2")
        if (doc is None or c.IsSuppressed() or Path(c.GetPathName()).suffix.lower() != ".sldprt"
                or Path(doc.GetPathName()).resolve() != Path(c.GetPathName()).resolve()
                or doc.ConfigurationManager.ActiveConfiguration.Name != c.ReferencedConfiguration):
            raise ValueError("expected resolved single-part occurrences in their active configurations")
    modeler = ex._qi(ex.sw.GetModeler(), "Modeler")
    trials = []
    for factor in (1, 2, 5, 10):
        try:
            bodies = [_single_solid(ex, c) for c in components]
            if factor != 1:
                for body in bodies:
                    _scale_copy(ex, body, factor)
            data = _kernel_result(ex, modeler, *bodies, False)
            raw = math.fsum(r["volume_mm3"] for r in data["regions"])
            if raw <= 0:
                raise ValueError("no positive intersection body")
            trials.append(dict(scale=factor, volume_mm3=raw, normalized_mm3=raw/factor**3,
                               region_count=len(data["regions"])))
        except (ValueError, TypeError, OSError, getattr(ex.pythoncom, "com_error", OSError)) as exc:
            trials.append(dict(scale=factor, error=str(exc)))
        finally:
            bodies = body = None
    result = dict(components=list(names), assembly_volume_mm3=volume, trials=trials,
                  status="incomplete", production_release=False)
    if all("normalized_mm3" in row for row in trials):
        base, *scaled = [row["normalized_mm3"] for row in trials]
        result.update(status="review", native_to_scaled_ratio=base/scaled[-1],
                      scaled_relative_spread=(max(scaled)-min(scaled))/max(scaled))
    return result


def read_pair(ex, names, references):
    """Read top-level part identity and exact extrema from this open assembly."""
    from .workspace_subassembly import solid_bounds

    assembly = ex._qi(ex.model, "AssemblyDoc")
    rows = {}
    for raw in assembly.GetComponents(True) or ():
        component = ex._qi(raw, "Component2")
        name = component.Name2
        if name not in names:
            continue
        if (name in rows or component.IsSuppressed() or component.GetSuppression2() != 2
                or component.IsHidden(False)):
            raise ValueError(f"ambiguous or inactive pair member {name}")
        doc = ex._qi(component.GetModelDoc2(), "ModelDoc2")
        if doc is None or not doc.GetPathName() or not component.GetPathName():
            raise ValueError(f"missing loaded component {name}")
        path = Path(doc.GetPathName()).resolve()
        config = component.ReferencedConfiguration
        if (path.suffix.lower() != ".sldprt" or path not in references
                or path != Path(component.GetPathName()).resolve() or not config
                or doc.ConfigurationManager.ActiveConfiguration.Name != config):
            raise ValueError(f"redirected part or different active configuration for {name}")
        data = ex._qi(component.Transform2, "MathTransform").ArrayData
        if len(data) < 13 or not math.isclose(data[12], 1., rel_tol=1e-10):
            raise ValueError(f"invalid occurrence scale for {name}")
        pose = [[data[3*j+i] for j in range(3)] + [data[9+i]/MM] for i in range(3)]
        pose.append([0., 0., 0., 1.])
        rows[name] = dict(file=str(path), configuration=config, pose=pose,
                          extrema_mm=[v for pair in solid_bounds(ex, [component]) for v in pair])
    if set(rows) != set(names):
        raise ValueError("expected both requested top-level parts")
    return rows
