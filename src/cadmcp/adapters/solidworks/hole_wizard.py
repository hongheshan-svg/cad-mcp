"""Translate SolidWorks Hole Wizard definitions into part inspection evidence."""
from __future__ import annotations

import math

# Match only known native enums. A slot's counterbore is not a circular recess.
_KINDS = {
    "simple": ("swHoleThru",),
    "counterbore_slot": ("swCounterBoreSlotThru",),
    "counterbore": (
        "swCounterBoreBlind", "swCounterBoreBlindCounterSinkMiddle", "swCounterBoreBlindCounterSinkTop",
        "swCounterBoreBlindCounterSinkTopmiddle", "swCounterBoreThru", "swCounterBoreThruCounterSinkBottom",
        "swCounterBoreThruCounterSinkMiddle", "swCounterBoreThruCounterSinkMiddleBottom",
        "swCounterBoreThruCounterSinkTop", "swCounterBoreThruCounterSinkTopBottom",
        "swCounterBoreThruCounterSinkTopMiddle", "swCounterBoreThruCounterSinkTopMiddleBottom",
    ),
    "countersink": (
        "swCounterSinkBlind", "swCounterSinkThru", "swCounterSinkThruCounterSinkBottom",
        "swCounterSinkBlindWithoutHeadClearance", "swCounterSinkThruWithoutHeadClearance",
        "swCounterSinkThruCounterSinkBottomWithoutHeadClearance",
    ),
    "tapped": (
        "swTapBlind", "swTapBlindCounterSinkTop", "swTapThru", "swTapThruCounterSinkBottom",
        "swTapThruCounterSinkTop", "swTapThruCounterSinkTopBottom", "swTapBlindCosmeticThread",
        "swTapBlindCosmeticThreadCounterSinkTop", "swTapThruCosmeticThread",
        "swTapThruCosmeticThreadCounterSinkTop", "swTapThruCosmeticThreadCounterSinkBottom",
        "swTapThruCosmeticThreadCounterSinkTopBottom", "swTapThruThreadThru",
        "swTapThruThreadThruCounterSinkTop", "swTapThruThreadThruCounterSinkBottom",
        "swTapThruThreadThruCountersinkTopBottom", "swTapBlindRemoveThread",
    ),
}


def _mm(value):
    if type(value) not in (float, int) or not math.isfinite(value * 1000):
        return None
    mm = round(value * 1000, 6)
    return mm if mm > 0 else None


def definition(ex, feature) -> dict:
    """Read only the active definition. Never open selections or change configuration."""
    result = {}
    try:
        data = ex._qi(feature.GetDefinition(), "WizardHoleFeatureData2")
        code = data.Type
        if type(code) is not int:
            return {"status": "unreadable"}
        result["native_type"] = code
        kind = next((k for k, names in _KINDS.items()
                     if any(getattr(ex.c, name, None) == code for name in names)), None)
        if kind is None:
            return {**result, "status": "unsupported"}
        result["type"] = kind
        for key, raw in (("standard", data.Standard), ("size", data.FastenerSize)):
            if not isinstance(raw, str) or not raw.strip():
                return {**result, "status": "incomplete"}
            result[key] = raw.strip()
        if kind == "simple":
            result["diameter_mm"] = _mm(data.ThruHoleDiameter)
            if result["diameter_mm"] is None:
                return {**result, "status": "incomplete"}
        elif kind == "counterbore_slot":
            # Length is the full length at the narrow width, including both radii.
            dimensions = {"slot_width_mm": _mm(data.ThruHoleDiameter), "slot_length_mm": _mm(data.Length),
                          "counterbore_width_mm": _mm(data.CounterBoreDiameter),
                          "counterbore_depth_mm": _mm(data.CounterBoreDepth)}
            result.update(dimensions)
            if None in dimensions.values():
                return {**result, "status": "incomplete"}
        elif kind == "tapped":
            if (depth := _mm(data.ThreadDepth)) is not None:
                result["thread_depth_mm"] = depth
    except Exception as exc:  # noqa: BLE001 — one unsupported COM definition must not hide the remaining tree
        return {**result, "status": "unreadable", "error_type": type(exc).__name__}
    return {**result, "status": "read"}
