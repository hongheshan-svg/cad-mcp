"""Build an independent cad_doc_export request from a plate's LibreDWG JSON.

Single axis-aligned principal view, one datum per axis and one vertical
thickness dimension in a separate view. Paper coordinates are millimetres.
"""
import argparse
import json
import math
from pathlib import Path

from cadmcp.view_dimensions import ViewDimensionCheck


def _number(value):
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("expected a finite numeric DWG coordinate")
    return value


def _region(row, vertical):
    x, y = map(_number, row["text_midpt"])
    # Include the font baseline as well as the full numeral. Separate adjacent
    # labels on jogged leaders, where text and witness coordinates differ.
    if vertical:
        return [x - 2, y - 6, x + 2.5, y + 6]
    return [x - 7, y - 2.5, x + 4, y + 2]


def plan(data, *, file, model, configuration, sheet, front, side, scale):
    if _number(scale) <= 0:
        raise ValueError("scale is paper length divided by model length")
    ordinates, thickness = [], []
    for row in data["OBJECTS"]:
        kind = row.get("entity")
        if kind not in ("DIMENSION_ORDINATE", "DIMENSION_LINEAR"):
            continue
        if (row["entmode"] != 2 or row.get("invisible", 0) or row.get("user_text") not in ("", "<>")
                or row["extrusion"] != [0, 0, 1] or row.get("text_rotation", 0) or row.get("horiz_dir", 0)):
            raise ValueError("unsupported DWG dimension space, visibility, text or orientation")
        if kind == "DIMENSION_LINEAR":
            a, b = row["xline1_pt"], row["xline2_pt"]
            if (abs(_number(a[0]) - _number(b[0])) > 1e-6
                    or abs(_number(row["dim_rotation"]) - math.pi / 2) > 1e-6):
                raise ValueError("expected a vertical thickness dimension")
            span = abs(_number(a[1]) - _number(b[1]))
            if not span:
                raise ValueError("zero thickness")
            # Linear text is placed beside the dimension line, unlike the
            # ordinate text straddling a witness extension.
            x, y = map(_number, row["text_midpt"])
            thickness.append(dict(value_mm=round(span / scale, 6), region_mm=[x - 5, y - 6, x + 5, y + 6]))
            continue
        if row["flag2"] not in (0, 1) or bool(row["flag"] & 128) != bool(row["flag2"]):
            raise ValueError("ambiguous ordinate axis")
        axis = 0 if row["flag2"] else 1
        origin = round(_number(row["def_pt"][axis]), 7)
        point = round(_number(row["feature_location_pt"][axis]), 7)
        ordinates.append(dict(value_mm=round(abs(point - origin) / scale, 6),
                              ordinate=dict(axis="xy"[axis], datum_mm=origin, witness_mm=point),
                              region_mm=_region(row, axis == 0)))
    if len(thickness) != 1 or {r["ordinate"]["axis"] for r in ordinates} != {"x", "y"}:
        raise ValueError("expected two ordinate axes and one thickness dimension")
    common = dict(sheet=sheet, model=model, configuration=configuration)
    check = ViewDimensionCheck(views=[dict(**common, view=front, scope="ordinates", dimensions=ordinates),
                                      dict(**common, view=side, dimensions=thickness)])
    return {"file": file, "format": "pdf", "view_dimensions": check.model_dump(exclude_none=True)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dwg_json", type=Path)
    for name in ("file", "model", "configuration", "sheet", "front", "side"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--scale", type=float, required=True)
    params = vars(parser.parse_args())
    data = json.loads(params.pop("dwg_json").read_text(encoding="utf-8-sig"))
    print(json.dumps(plan(data, **params), ensure_ascii=False, indent=2))
