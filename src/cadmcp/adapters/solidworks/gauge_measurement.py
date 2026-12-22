"""Read direct gauge occurrences in a freshly opened, single-configuration assembly."""
import math
from pathlib import Path

from .interference_check import component_solids
from .shaft import read


def _configuration(model):
    active = model.ConfigurationManager.ActiveConfiguration.Name
    if not active or list(model.GetConfigurationNames() or ()) != [active]:
        raise ValueError("gauge trial requires one saved configuration per document")
    return active


def _pose(data):
    if len(data) < 13 or not all(map(math.isfinite, data[:13])) or abs(data[12]-1) > 1e-8:
        raise ValueError("invalid or scaled gauge transform")
    x, y, z = data[:3], data[3:6], data[6:9]
    cross = (x[1]*y[2]-x[2]*y[1], x[2]*y[0]-x[0]*y[2], x[0]*y[1]-x[1]*y[0])
    if (any(abs(math.hypot(*axis)-1) > 1e-8 for axis in (x, y, z))
            or abs(math.fsum(a*b for a, b in zip(x, y))) > 1e-8 or math.dist(cross, z) > 1e-8):
        raise ValueError("expected a proper rigid gauge rotation")
    return [v*1000 for v in data[9:12]], list(z)


def _steps(profile):
    # The controls have already been checked by shaft.read. Report actual face
    # spans, not the driving values, to the tighter assembly comparison.
    surfaces = profile["shaft_surfaces"]
    if len(surfaces) != 3:
        raise ValueError("expected three distinct gauge cylinders")
    end = 0.
    steps = []
    for surface in surfaces:
        lo, hi = surface["axial_bounds_mm"]
        if abs(lo-end) > 1e-6 or hi <= lo:
            raise ValueError("gauge steps must be contiguous from the origin")
        steps.append([hi-lo, surface["diameter_mm"]])
        end = hi
    return steps


def measure(ex, references):
    active = _configuration(ex.model)
    assembly = ex._qi(ex.model, "AssemblyDoc")
    components = assembly.GetComponents(True) or ()
    if not 1 <= len(components) <= 512:
        raise ValueError("expected 1 to 512 direct gauges")
    profiles, rows, bindings = {}, [], []
    for component in components:
        name = component.Name2
        path = Path(component.GetPathName()).resolve(strict=True)
        if path not in references or component.GetSuppression2() == ex._k("swComponentSuppressed", 0):
            raise ValueError(f"unexpected or suppressed gauge {name}")
        model = ex._qi(component.GetModelDoc2(), "ModelDoc2")
        if model is None or Path(model.GetPathName()).resolve(strict=True) != path:
            raise ValueError(f"unresolved or substituted gauge {name}")
        configuration = _configuration(model)
        if configuration != component.ReferencedConfiguration:
            raise ValueError(f"wrong referenced configuration for {name}")
        if path not in profiles:
            profile = read(ex, model=model)
            if not profile or profile["shaft_bore_mm"] is not None or len(profile["shaft_steps"]) != 3:
                raise ValueError(f"expected a controlled solid three-step gauge for {name}")
            profiles[path] = profile
        profile = profiles[path]
        bodies = component_solids(ex, component)
        if len(bodies) != 1 or not math.isclose(
                ex._qi(bodies[0], "Body2").GetMassProperties(1.)[3]*1e9,
                profile["volume_mm3"], rel_tol=1e-7, abs_tol=1e-5):
            raise ValueError(f"assembly body differs from gauge part for {name}")
        origin, inward = _pose(component.Transform2.ArrayData)
        rows.append(dict(instance=name, origin_mm=origin, inward=inward, steps=_steps(profile)))
        bindings.append(dict(instance=name, path=str(path), configuration=configuration,
                             volume_mm3=profile["volume_mm3"]))
    if set(profiles) != references:
        raise ValueError("assembly does not cover all saved gauge parts")
    return dict(configuration=active, occurrences=rows, bindings=bindings)
