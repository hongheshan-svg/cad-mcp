"""Recompute explicitly bound reports inside a project rebuild checkpoint."""
import json
import math
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import calc
from ..errors import CHECKS_NOT_PASSED, CadError
from ..calc import unmet_requirements


@dataclass
class Refresh:
    path: Path
    original: bytes
    markdown: bytes
    changes: dict
    updated: dict

    def summary(self):
        return dict(name=self.path.stem, changed_inputs=self.changes, unmet_requirements=unmet_requirements(self.updated),
                    **{k: self.updated[k] for k in ("kind", "result", "selection", "warnings")})


def _read(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"missing or redirected calculation file {path.name}")
    return path.read_bytes()


def _drawing_value(models, model, parameter):
    ref, field = parameter.removeprefix("@dim:").rsplit(":", 1)
    parent = models.get(model.resolved.model)
    if not parent or parent.kind != "part" or parent.needs_rebuild or parent.edited_outside_spec:
        raise ValueError("missing or stale drawing source")
    dim, = [d for d in model.resolved.dims if d.ref == ref and d.kind == "linear"]
    extra = dim.extra or {}
    if ref.endswith(".width") and not extra.get("groove_width_points"):
        raise ValueError("missing groove width witnesses")
    lower, upper = extra["deviations"]
    return {"nominal": dim.value, "lower": lower, "upper": upper}[field]


def _value(models, binding):
    model = models.get(binding.model)
    if model is None or model.needs_rebuild or model.edited_outside_spec:
        raise ValueError(f"unavailable binding {binding.model}.{binding.parameter}")
    if binding.parameter.startswith("@dim:") and model.kind == "drawing":
        value = _drawing_value(models, model, binding.parameter)
    elif model.kind in {"part", "assembly"} and not binding.parameter.startswith("@dim:"):
        value = model.resolved.parameters.get(binding.parameter)
    else:
        value = None
    if value is None:
        raise ValueError(f"unavailable binding {binding.model}.{binding.parameter}")
    if not math.isfinite(value):
        raise ValueError("non-finite bound parameter")
    return value


def _read_report(path, kind):
    original = _read(path)
    report = json.loads(original)
    bindings = {k: calc.CalculationParameterBinding.model_validate(v)
                for k, v in report.get("parameter_bindings", {}).items()}
    checked = calc.verify_calculation(report, kind)
    values = calc.bound_inputs(checked["inputs"], bindings, kind=kind)
    return original, bindings, checked, values


def _matching_markdown(path, checked):
    data = _read(path.with_suffix(".md"))
    if data.decode("utf-8").replace("\r\n", "\n") != calc.to_markdown(checked):
        raise ValueError("calculation notes differ from the verified report")
    return data


def verify_release_calculations(staged, models):
    """A matching document hash alone does not attest to current model parameters."""
    for path in sorted((staged / "calcs").glob("*.json")):
        kind = calc.saved_calculation_kind(path.stem)
        if not kind:
            continue
        try:
            _, bindings, checked, values = _read_report(path, kind)
            if path.with_suffix(".md").exists():
                _matching_markdown(path, checked)
            for key, ref in bindings.items():
                if not math.isclose(_value(models, ref), values[key], rel_tol=0, abs_tol=1e-7):
                    raise ValueError(f"stale calculation input {key}")
            if failed := unmet_requirements(checked):
                raise ValueError(f"unmet calculation requirements: {', '.join(failed)}")
        except (AttributeError, KeyError, ValueError, TypeError, ArithmeticError, OSError, CadError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"cannot publish {path.name}: {exc}") from exc


def plan_refresh(work, before, after, affected, compute):
    directory = work / "calcs"
    if directory.resolve() != directory:
        raise CadError(CHECKS_NOT_PASSED, "redirected calculation directory")
    result = []
    for path in sorted(directory.glob("*.json")):
        kind = calc.saved_calculation_kind(path.stem)
        if not kind:
            continue
        try:
            original, bindings, checked, values = _read_report(path, kind)
            if not any(ref.model in affected for ref in bindings.values()):
                continue
            inputs, changes = dict(checked["inputs"]), {}
            for key, ref in bindings.items():
                previous, current = _value(before, ref), _value(after, ref)
                if not math.isclose(previous, values[key], rel_tol=0, abs_tol=1e-7):
                    raise ValueError(f"stale calculation input {key}, review the baseline before changing it")
                if previous != current:
                    inputs[key] = current
                    changes[key] = dict(old=values[key], new=current, **ref.model_dump())
            if not changes:
                continue
            markdown = _matching_markdown(path, checked)
            updated = compute(kind, inputs, bindings)
            calc.verify_calculation(updated, kind)
            result.append(Refresh(path, original, markdown, changes, updated))
        except (AttributeError, KeyError, ValueError, TypeError, ArithmeticError, OSError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"cannot refresh {path.name}: {exc}") from exc
    return result


def write_refresh(refresh):
    """The enclosing project transaction restores both files on any failure."""
    for row in refresh:
        path = row.path
        note = path.with_suffix(".md")
        if _read(path) != row.original or _read(note) != row.markdown:
            raise CadError(CHECKS_NOT_PASSED, f"calculation changed during rebuild: {path.name}")
        with TemporaryDirectory(dir=path.parent) as tmp:
            for target, data in ((path, json.dumps(row.updated, ensure_ascii=False, indent=1, allow_nan=False)),
                                 (note, calc.to_markdown(row.updated))):
                staged = Path(tmp) / target.name
                staged.write_text(data, encoding="utf-8")
                staged.replace(target)
