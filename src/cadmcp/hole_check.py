"""Compare explicitly requested hole callouts with the active part's feature definitions."""
from __future__ import annotations

import math
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .hole_walls import WallSite, check_walls
from .tap_layout import TapLayout, check_layout

Length = Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]


class HoleCallout(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"\S", description="当前构型的原生特征全名")
    type: Literal["countersink", "counterbore", "tapped", "simple", "counterbore_slot"]
    size: str = Field(pattern=r"\S", description="孔向导规格原文，如 M5、Ø8.5。孔径另填 diameter_mm")
    standard: str = Field(pattern=r"\S", description="孔定义的标准，如 ISO")
    thread_depth_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True,
                                          description="如需核对，填写模型螺纹深度参数，单位 mm")
    diameter_mm: Length | None = Field(default=None, description="普通圆孔必填，指定孔径")
    slot_width_mm: Length | None = Field(default=None, description="长圆沉孔必填，窄槽宽")
    slot_length_mm: Length | None = Field(default=None, description="长圆沉孔必填，窄槽含两端圆弧的总长")
    counterbore_width_mm: Length | None = Field(default=None, description="长圆沉孔必填，沉槽宽")
    counterbore_depth_mm: Length | None = Field(default=None, description="长圆沉孔必填，沉槽深")
    wall_sites: list[WallSite] | None = Field(default=None, min_length=1,
                                             description="按零件局部坐标指定全部成品孔壁，复核实际几何及数量")
    tap_layout: TapLayout | None = Field(default=None, description="螺纹孔整组直孔壁与定位草图建模起面")

    @model_validator(mode="after")
    def check_dimensions(self):
        if self.type != "tapped" and self.tap_layout is not None:
            raise ValueError("只有螺纹孔可核对螺纹孔建模起面")
        if self.type != "tapped" and self.thread_depth_mm is not None:
            raise ValueError("只有螺纹孔可指定螺纹深度")
        if (self.type == "simple") != (self.diameter_mm is not None):
            raise ValueError("普通圆孔必须且仅可用 diameter_mm 指定孔径")
        slot = (self.slot_width_mm, self.slot_length_mm, self.counterbore_width_mm, self.counterbore_depth_mm)
        if self.type == "counterbore_slot":
            if any(v is None for v in slot):
                raise ValueError("长圆沉孔需指定窄槽宽、总长、沉槽宽和沉槽深")
            if self.slot_width_mm >= min(self.slot_length_mm, self.counterbore_width_mm):
                raise ValueError("窄槽总长和沉槽宽都必须大于窄槽宽")
        elif any(v is not None for v in slot):
            raise ValueError("仅长圆沉孔可指定槽尺寸")
        if self.wall_sites:
            if self.type not in ("simple", "counterbore_slot"):
                raise ValueError("成品孔壁核对仅支持普通圆孔和长圆沉孔")
            for site in self.wall_sites:
                site.validate_shape(self.slot_width_mm, self.slot_length_mm, self.counterbore_depth_mm)
        return self


class HoleCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    configuration: str = Field(pattern=r"\S", description="应当处于活动状态的零件构型")
    holes: list[HoleCallout] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_features(self):
        if len({row.name for row in self.holes}) != len(self.holes):
            raise ValueError("同一特征只能核对一次")
        return self


def _compare(part, configuration, expected):
    if part.get("kind") != "part":
        return {"status": "not_part"}
    if part.get("configuration") != configuration:
        return {"status": "wrong_configuration"}
    features = [f for f in part["features"] if f["name"] == expected.name]
    if len(features) != 1:
        return {"status": "ambiguous" if features else "missing"}
    feature = features[0]
    if feature.get("suppressed"):
        return {"status": "suppressed"}
    actual = feature.get("hole_definition")
    if not actual or actual.get("status") != "read":
        return {"status": "unverified", "reason": actual.get("status") if actual else "no_definition"}
    differences = []
    missing = []
    for key, target in expected.model_dump(exclude={"name", "wall_sites", "tap_layout"}, exclude_none=True).items():
        value = actual.get(key)
        if value is None:
            missing.append(key)
        elif key.endswith("_mm"):
            if not math.isclose(value, target, rel_tol=0, abs_tol=1e-6):
                differences.append(key)
        elif value != target:
            differences.append(key)
    status = "mismatch" if differences else "unverified" if missing else "matched"
    result = {"status": status, "actual": actual, "different_fields": differences, "missing_fields": missing}
    if actual.get("type") == "simple" and actual.get("diameter_mm") is not None:
        label = re.fullmatch(r"[ØøΦφ⌀]\s*(\d+(?:[.,]\d+)?)", actual.get("size", ""))
        if label:
            nominal = float(label[1].replace(",", "."))
            if not math.isfinite(nominal):
                result.update(status="unverified", reason="invalid_catalog_diameter")
            elif not math.isclose(nominal, actual["diameter_mm"], rel_tol=0, abs_tol=1e-6):
                result.update(status="catalog_conflict", catalog_diameter_mm=nominal)
        if result["status"] == "matched":
            result["dimension_text"] = f"Φ{actual['diameter_mm']:.12g}"
    if status == "matched" and expected.type == "counterbore_slot":
        pitch = round(actual["slot_length_mm"] - actual["slot_width_mm"], 6)
        if pitch <= 0 or actual["counterbore_width_mm"] <= actual["slot_width_mm"]:
            return {**result, "status": "unverified", "reason": "invalid_slot_dimensions"}
        result["slot_center_distance_mm"] = pitch
        result["counterbore_length_mm"] = round(pitch + actual["counterbore_width_mm"], 6)
        result["dimension_text"] = (f"长圆孔 {actual['slot_width_mm']:.12g}×{actual['slot_length_mm']:.12g}，"
                                    f"沉槽 {actual['counterbore_width_mm']:.12g}×{result['counterbore_length_mm']:.12g}，"
                                    f"深 {actual['counterbore_depth_mm']:.12g}")
    if expected.wall_sites or expected.tap_layout:
        geometry = (check_layout(feature.get("tap_layout"), expected.tap_layout) if expected.tap_layout
                    else check_walls(feature.get("hole_faces"), expected))
        result["geometry"] = geometry
        if not geometry["ok"]:
            result.pop("dimension_text", None)
            if result["status"] == "matched":
                result["status"] = "geometry_unverified" if geometry["status"] != "mismatch" else "geometry_mismatch"
    return result


def check_hole_callouts(part: dict, request: HoleCheck) -> dict:
    """Compare named fields only. Depth is a model parameter, never effective engagement."""
    rows = [{"expected": h.model_dump(exclude_none=True), **_compare(part, request.configuration, h)}
            for h in request.holes]
    return {"ok": all(row["status"] == "matched" for row in rows),
            "expected_configuration": request.configuration, "active_configuration": part.get("configuration"),
            "holes": rows}
