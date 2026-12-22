"""Creo full shaft sections and parameter-linked diameter callouts."""
from __future__ import annotations

import math
import re
from itertools import accumulate
from unicodedata import normalize

from ...detailing import dim_text_pos, text_width
from ...standards import fmt_deviation, limit_deviations
from ..native import NativeOp
from .shaft import BORE, SECTION, controlled_shaft

VIEW = "V_FRONT"
MARKER = "CADMCP_SHAFT_DRAWING"
FIT_PREFIX = "CADMCP_SD_FIT_"
AXIAL_PREFIX = "CADMCP_SD_LEN_"
OVERALL = AXIAL_PREFIX + "TOTAL"
DIAMETER = re.compile(r"step(\d+)_dia\Z")
LENGTH = re.compile(r"step(\d+)_len\Z")
FIT_CODE = re.compile(r"[A-Za-z]{1,2}[1-9]\d?\Z")
PARAMETER_TOKEN = re.compile(r"&(CADMCP_(?:SHAFT_D[1-9]\d*|BORE_D1)):att_mdl\b", re.I)
VALUE_TOKEN = re.compile(r"^[ΦφØø⌀∅]\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?\d+)?)\s+mm")


def _fits(plan):
    return {d.ref: (d.extra or {}).get("fit") for d in plan.dims if d.kind == "diameter"}


def _fit_parameter(control):
    return FIT_PREFIX + ("BORE" if control == BORE else control.removeprefix("CADMCP_SHAFT_D"))


def _fit_suffix(fit, diameter):
    if not fit:
        return ""
    code = fit["code"]
    if not FIT_CODE.fullmatch(code):
        raise ValueError(f"Creo shaft drawing requires a valid fit code, received {code!r}")
    if not fit["show_deviations"]:
        return f" {code}"
    limits = limit_deviations(diameter, code)
    if limits is None:
        raise ValueError(f"No verified fit deviations for {diameter:g} mm {code}")
    upper, lower = map(fmt_deviation, limits)
    return f" {code}({upper}/{lower})"


def _note_text(control, diameter, fit):
    return f"Φ&{control}:att_mdl mm{_fit_suffix(fit, diameter)}"


def _dimensions(steps, bore):
    """Return current rim locations and nominal drawing dimensions from verified model controls."""
    running = 0.0
    diameters, lengths = {}, {}
    for index, (length, diameter) in enumerate(steps, 1):
        diameters[f"CADMCP_SHAFT_D{index}"] = (running, diameter)
        if len(steps) > 1:
            lengths[AXIAL_PREFIX + str(index)] = length
        running += length
    diameters[BORE] = (running, bore)
    lengths[OVERALL] = running
    return diameters, lengths


def _param(name, value):
    return NativeOp("creoson.parameter_set", {"name": name, "value": value, "file_": "$drawing", "type_": "STRING"})


def compile_shaft_drawing(plan, part, model_name):
    if (plan.layout != "shaft" or not controlled_shaft(part) or not part.shaft_bores
            or [view.type for view in plan.views] != ["front"] or not plan.views[0].full_section
            or plan.views[0].breaks or plan.views[0].local_sections or plan.sections
            or not any(dim.ref == "bore0_dia" for dim in plan.dims)
            or any(math.isclose(a[1], b[1], rel_tol=0, abs_tol=0.0002)
                   for a, b in zip(part.shaft_steps, part.shaft_steps[1:]))
            or any(d.view != "front" or not (d.ref in {"overall_z", "bore0_dia"} or
                   DIAMETER.fullmatch(d.ref) or LENGTH.fullmatch(d.ref)) for d in plan.dims)):
        return None
    view = plan.views[0]
    steps, bore = part.shaft_steps, part.shaft_bores[0]["d"]
    diameters, lengths = _dimensions(steps, bore)
    fits = _fits(plan)
    ops = [_param(MARKER, "1"), NativeOp("tk.drw.shaft_view", {
        "drawing": "$drawing", "view": VIEW, "model": model_name, "section": SECTION,
        "at": list(view.origin_on_sheet), "scale": view.scale,
    })]
    top = view.origin_on_sheet[1] + view.size_mm[1] / 2
    ends = [0.0, *accumulate(length for length, _ in steps)]
    annotations = {}
    occupied = []
    for dim in plan.dims:
        ref = dim.ref
        extra = dim.extra
        if dim.kind == "diameter":
            control = BORE if ref == "bore0_dia" else f"CADMCP_SHAFT_D{int(DIAMETER.fullmatch(ref)[1]) + 1}"
            axial, diameter = diameters[control]
            fit = fits[ref]
            annotations[control] = fit
            ops.append(_param(_fit_parameter(control), f"{fit['code']}:{int(fit['show_deviations'])}" if fit else "-"))
            label = f"Φ{diameter:g} mm{_fit_suffix(fit, diameter)}"
            width = text_width(label, 3.5)
            left = min(max(dim_text_pos(extra)[0] - width / 2, 10), plan.sheet_size[0] - 10 - width)
            y = top + 6
            while any(abs(y - row) < 5 and left < end + 3 and left + width > start - 3 for start, end, row in occupied):
                y += 6
            if y + 4 > plan.sheet_size[1] - 10:
                raise ValueError("Creo shaft diameter annotations exceed the drawable sheet area")
            occupied.append((left, left + width, y))
            ops.append(NativeOp("tk.drw.note", {
                "drawing": "$drawing", "view": VIEW, "text": _note_text(control, diameter, fit),
                "at": [round(left, 2), round(y, 2)], "shaft_rim": [axial, diameter],
            }, ref=ref))
            continue
        index = int(match[1]) if (match := LENGTH.fullmatch(ref)) else None
        boundary = (0, len(steps)) if index is None else (index, index + 1)
        rims = [[ends[j], steps[min(j, len(steps) - 1)][1]] for j in boundary]
        symbol = OVERALL if index is None else AXIAL_PREFIX + str(index + 1)
        p1, p2 = extra["sheet_pts"]
        ops.append(NativeOp("tk.drw.dim", {
            "drawing": "$drawing", "view": VIEW, "kind": "linear", "orient": "h",
            "p1": list(p1), "p2": list(p2), "at": list(dim_text_pos(extra)), "shaft_rims": rims,
            "symbol": symbol, **({"text": "(@D)"} if extra.get("reference") else {}),
        }, ref=ref))
    if annotations.keys() != diameters.keys():
        raise ValueError("Creo shaft drawing plan is missing a diameter callout")
    return ops, (diameters, lengths, annotations)


def drawing_metadata(creo, name):
    values = {row["name"].upper(): row["value"] for row in creo.parameter_list(file_=name) or ()}
    if MARKER not in values:
        if any(key.startswith(FIT_PREFIX) for key in values):
            raise ValueError("Creo shaft drawing lost its control marker")
        return None
    if values[MARKER] != "1":
        raise ValueError("Invalid Creo shaft drawing marker")
    return {name: value for name, value in values.items() if name.startswith(FIT_PREFIX)}


def requirements_from_model(model, metadata):
    control_values = model["parameters_mm"]
    count = len(control_values) // 2
    steps = [(control_values[f"CADMCP_SHAFT_L{i}"], control_values[f"CADMCP_SHAFT_D{i}"])
             for i in range(1, count + 1)]
    diameters, lengths = _dimensions(steps, control_values[BORE])
    fits = {}
    if metadata.keys() != {_fit_parameter(control) for control in diameters}:
        raise ValueError("Creo shaft drawing fit requirements are incomplete")
    for control in diameters:
        stored = metadata[_fit_parameter(control)]
        if stored == "-":
            fits[control] = None
            continue
        code, separator, mode = str(stored).partition(":")
        if not separator or not FIT_CODE.fullmatch(code) or mode not in {"0", "1"}:
            raise ValueError(f"Invalid Creo shaft fit requirement for {control}: {stored!r}")
        fits[control] = {"code": code, "show_deviations": mode == "1"}
    return diameters, lengths, fits


def _near(value, expected):
    return type(value) in (int, float) and math.isclose(value, expected, abs_tol=1e-4, rel_tol=5e-6)


def verify_shaft_drawing(readback, requirement, *, refresh=False):
    diameters, lengths, fits = requirement
    section = readback.get("shaft_section", {})
    if (str(section.get("name", "")).upper() != SECTION or section.get("view") != VIEW
            or any(section.get(key) is not True for key in ("full", "planar", "axis_right", "view_normal"))
            or any(section.get(key) != 1 for key in ("count", "cut_bodies", "hatched_bodies"))):
        raise ValueError(f"Creo shaft drawing has no full, hatched longitudinal section: {section}")
    axial = {}
    for row in readback["dimensions"]:
        name = row.get("name", "").upper()
        if not name.startswith(AXIAL_PREFIX):
            continue
        if (name not in lengths or name in axial or row.get("view") != VIEW or row.get("kind") != "linear"
                or row.get("associative") is not True or row.get("nominal") is not True
                or not _near(row.get("value_mm"), lengths[name])):
            raise ValueError(f"Creo shaft drawing has a stale or invalid axial dimension: {row}")
        axial[name] = row
    if axial.keys() != lengths.keys():
        raise ValueError("Creo shaft drawing is missing its native axial dimensions")
    updates, radial = {}, {}
    for note in readback["note_details"]:
        symbolic = normalize("NFKC", note.get("symbolic_text", "")).strip()
        ref = PARAMETER_TOKEN.search(symbolic)
        if not ref:
            continue
        control = ref[1].upper()
        if control not in diameters or control in radial or type(note.get("id")) is not int:
            raise ValueError(f"Invalid or duplicate Creo shaft diameter callout: {note}")
        z, diameter = diameters[control]
        rims = note.get("circular_leaders") or []
        if (len(rims) != 1 or rims[0].get("view") != VIEW or not _near(rims[0].get("diameter_mm"), diameter)
                or not _near(rims[0].get("axial_mm"), z)):
            raise ValueError(f"Creo shaft diameter callout {control} has lost its circular rim")
        evaluated = normalize("NFKC", note.get("text", "")).strip()
        value = VALUE_TOKEN.match(evaluated)
        if not value or not _near(float(value[1]), diameter):
            raise ValueError(f"Creo shaft diameter callout {control} has a stale nominal value")
        expected = _note_text(control, diameter, fits[control])
        shown_suffix = evaluated[value.end():].strip()
        suffix = _fit_suffix(fits[control], diameter).strip()
        if symbolic != expected or shown_suffix != suffix:
            prefix = f"Φ&{control}:att_mdl mm"
            if not refresh or not symbolic.startswith(prefix) or shown_suffix != symbolic[len(prefix):].strip():
                raise ValueError(f"Creo shaft diameter callout {control} has a stale fit or changed reference")
            updates[note["id"]] = expected
        radial[control] = {"id": note["id"], "diameter_mm": diameter, "rim_z_mm": z,
                           "fit_text": suffix, "symbolic_text": symbolic, "text": evaluated}
    if radial.keys() != diameters.keys():
        raise ValueError("Creo shaft drawing is missing its linked diameter callouts")
    return {"section": section, "axial": axial, "diameters": radial}, updates
