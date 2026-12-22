"""Compile NX shaft fit annotations, using the shared GB/T limit table."""
from __future__ import annotations

import re
from math import isclose
from xml.etree import ElementTree as ET

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from ...standards import limit_deviations


_FIT_CODE = re.compile(r"[a-z]{1,2}\d{1,2}\Z")
_BORE_FIT_CODE = re.compile(r"[A-Z]{1,2}\d{1,2}\Z")
_DEVIATION_TOLERANCE_MM = 0.000001


def shaft_fit(code, show_deviations, diameter, *, bore=False):
    code = code.strip()
    if not (_BORE_FIT_CODE if bore else _FIT_CODE).fullmatch(code):
        kind = "hole" if bore else "shaft"
        raise CadError(CAPABILITY_UNSUPPORTED, f"NX requires a {kind} fit code for diameter {diameter:g} mm: {code!r}")
    if not show_deviations:
        return {"mode": "code", "code": code}
    values = limit_deviations(diameter, code)
    if values is None:
        raise CadError(CAPABILITY_UNSUPPORTED, f"The shared GB/T fit table has no verified limits for {diameter:g}{code}",
                       hint="检查公称直径及公差带，或明确指定 fit_deviations=false 只标代号")
    upper, lower = values
    decimals = 4 if any(not isclose(value * 1000, round(value * 1000), rel_tol=0, abs_tol=1e-8) for value in values) else 3
    return {"mode": "deviations", "code": code, "upper_mm": upper, "lower_mm": lower, "decimals": decimals}


def shaft_fit_requirements(result, steps, bore_diameter=None):
    """Reconstitute fit requirements from the drawing contract and the current model readback."""
    by_ref = {f"step{step['index'] - 1}_dia": step["diameter_mm"] for step in steps}
    if bore_diameter is not None:
        by_ref["bore0_dia"] = bore_diameter
    requirements = {}
    for key in result.get("shaft_fits", "").split():
        ref, sep, code_mode = key.partition("=")
        code, colon, mode = code_mode.partition(":")
        if not sep or not colon or mode not in {"code", "deviations"} or ref not in by_ref or ref in requirements:
            raise CadError(NATIVE_ERROR, f"Invalid NX shaft fit requirement {key!r}")
        diameter = by_ref[ref]
        requirements[ref] = (diameter, shaft_fit(code, mode == "deviations", diameter, bore=ref == "bore0_dia"))
    return requirements


def native_fit_matches(expected, actual):
    if actual is None or expected.keys() != actual.keys():
        return False
    return all(isclose(value, actual[key], rel_tol=0, abs_tol=_DEVIATION_TOLERANCE_MM)
               if key in {"upper_mm", "lower_mm"} else value == actual[key] for key, value in expected.items())


def native_fit(annotation):
    tolerance = annotation.find("fit")
    if tolerance is None:
        return None
    data = {"mode": tolerance.get("mode", ""), "code": annotation.get("suffix", "")}
    if data["mode"] == "deviations":
        try:
            data.update(upper_mm=float(tolerance.attrib["upper_mm"]), lower_mm=float(tolerance.attrib["lower_mm"]),
                        decimals=int(tolerance.attrib["decimals"]))
        except (KeyError, ValueError) as exc:
            raise CadError(NATIVE_ERROR, "NX returned invalid native fit deviations") from exc
    return data


def fit_xml(parent, tag, requirement, **attrs):
    return ET.SubElement(parent, tag, **attrs, **{name: str(value) for name, value in requirement.items()})
