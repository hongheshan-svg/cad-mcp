"""Tie queued CAD work to the calculations that explicitly reference its models."""
import hashlib
import json
import math
from types import SimpleNamespace

from .. import calc
from ..errors import CHECKS_NOT_PASSED, CadError
from .bound_calculations import _read, _value


def project_calculations(work, names):
    """Return report digests and per-model checks. Never read paths from a resume journal."""
    directory = work / "calcs"
    if directory.resolve() != directory or (directory.exists() and not directory.is_dir()):
        raise CadError(CHECKS_NOT_PASSED, "invalid project calculation directory")
    digests, checks = {}, {}
    for path in sorted(directory.glob("*.json")):
        kind = calc.saved_calculation_kind(path.stem)
        if not kind:
            continue
        try:
            raw = _read(path)
            report = json.loads(raw)
            bindings = {key: calc.CalculationParameterBinding.model_validate(ref)
                        for key, ref in report.get("parameter_bindings", {}).items()}
            if not any(ref.model in names for ref in bindings.values()):
                continue
            verified = calc.verify_calculation(report, kind)
            if failed := calc.unmet_requirements(verified):
                raise ValueError(f"unmet requirements: {', '.join(failed)}")
            values = calc.bound_inputs(verified["inputs"], bindings, kind=kind)
            for key, ref in bindings.items():
                checks.setdefault(ref.model, []).append((path.stem, key, ref, values[key]))
            digests[path.stem] = hashlib.sha256(raw).hexdigest()
        except (AttributeError, KeyError, ValueError, TypeError, ArithmeticError, OSError, CadError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"invalid project calculation {path.name}: {exc}") from exc
    return digests, checks


def check_inputs(models, checks):
    for report, key, ref, expected in checks:
        try:
            actual = _value(models, ref)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"unavailable project input {report}.{key}: {exc}") from exc
        if not math.isclose(actual, expected, rel_tol=0, abs_tol=1e-7):
            raise CadError(CHECKS_NOT_PASSED, f"stale project calculation {report}.{key}",
                           details=dict(model=ref.model, parameter=ref.parameter, calculated=expected, current=actual))


def check_planned_inputs(part, drawing, drawing_name, checks):
    # Use exactly the same dimension and tolerance lookup as review and release.
    def planned(kind, resolved):
        return SimpleNamespace(kind=kind, resolved=resolved, needs_rebuild=False, edited_outside_spec=False)

    check_inputs({part.name: planned("part", part), drawing_name: planned("drawing", drawing)}, checks)


def _native_value(native, parameter):
    ref, field = parameter.removeprefix("@dim:").rsplit(":", 1)
    groove = ref.endswith(".width")
    source = native.get("groove_width_dimensions" if groove else "dimensions", ())
    dimension, = [d for d in source if d["ref"] == ref]
    if groove:
        if not dimension.get("associative") or not dimension.get("id") or not dimension.get("witness_points_mm"):
            raise ValueError("missing groove attachment")
        identity, nominal = dimension["id"], dimension["value_mm"]
    else:
        if not dimension.get("native_binding") or not dimension.get("native_id"):
            raise ValueError("missing overall dimension attachment")
        identity, nominal = dimension["native_id"], dimension["measured_mm"]
    lower, upper = dimension["deviations_mm"]
    return identity, {"nominal": nominal, "lower": lower, "upper": upper}[field]


def verify_project_review(digests, evidence, bindings, *, solidworks):
    rows = {row["name"]: row for row in evidence.get("calculations", ())}
    for name, digest in digests.items():
        row = rows.get(name, {})
        if (row.get("status") != "verified" or row.get("sha256") != digest or not row.get("parameter_checks")
                or any(item["status"] != "matched" for item in row["parameter_checks"])):
            raise CadError(CHECKS_NOT_PASSED, f"project calculation not verified: {name}")
    verified = []
    if solidworks and bindings:
        drawings = {row["name"]: row["native"] for row in evidence["drawings"]}
        for name, checks in bindings.items():
            for report, key, ref, expected in checks:
                if not ref.parameter.startswith("@dim:"):
                    continue
                try:
                    native = drawings[name]
                    if native["status"] != "verified" or native.get("dangling"):
                        raise ValueError("unverified drawing")
                    identity, value = _native_value(native, ref.parameter)
                    if not math.isclose(value, expected, rel_tol=0, abs_tol=1e-7):
                        raise ValueError(f"expected {expected}, read {value}")
                except (KeyError, ValueError, TypeError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"native calculation mismatch {report}.{key}: {exc}",
                                   details=dict(model=name, parameter=ref.parameter)) from exc
                verified.append(dict(report=report, input=key, drawing=name, native_id=identity,
                                     calculated_mm=expected, measured_mm=value))
    return verified
