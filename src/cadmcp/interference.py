"""Compare native solid interference by occurrence pair."""

import math

from .errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, CadError


def measured_interferences(name, measurement):
    """Sum disconnected solid intersections between the same native occurrences."""
    if measurement is None or measurement.get("partial_occurrence_paths"):
        raise CadError(CAPABILITY_UNSUPPORTED, f"{name} needs native interference measurement with complete occurrence identities")
    if measurement.get("unconfirmed_interferences"):
        raise CadError(CHECKS_NOT_PASSED, f"{name} has unconfirmed native interference results",
                       hint=str(measurement["unconfirmed_interferences"]))
    volumes = {}
    for row in measurement["interferences"]:
        components = row["components"]
        volume = row["volume_mm3"]
        paths = row.get("component_paths")
        if paths is None:
            identity = tuple(sorted(components))
        else:
            if len(paths) != len(components) or any(not path or any(type(i) is not int or i < 0 for i in path) for path in paths):
                raise CadError(CHECKS_NOT_PASSED, f"{name} returned invalid interference occurrence paths")
            identity = tuple(sorted(tuple(path) for path in paths))
        if len(identity) < 2 or len(set(identity)) != len(identity) or not math.isfinite(volume) or volume < 0:
            raise CadError(CHECKS_NOT_PASSED, f"{name} returned an invalid native interference measurement")
        if identity not in volumes:
            volumes[identity] = {key: value for key, value in row.items() if key != "location"}
            volumes[identity]["volume_mm3"] = 0.0
        pair = volumes[identity]
        pair["volume_mm3"] += volume
    return volumes


def verify_interferences(name, before, after):
    for identity, pair in after.items():
        previous = before.get(identity, {}).get("volume_mm3", 0.0)
        volume = pair["volume_mm3"]
        if volume > previous and not math.isclose(volume, previous, rel_tol=2e-6, abs_tol=0.001):
            labels = pair["components"]
            if paths := pair.get("component_paths"):
                labels = [f"{label} ({'/'.join(map(str, path))})" for label, path in zip(labels, paths, strict=True)]
            raise CadError(CHECKS_NOT_PASSED, f"{name} native interference increased between {' and '.join(labels)}",
                           hint=f"{previous:g} → {volume:g} mm³")
