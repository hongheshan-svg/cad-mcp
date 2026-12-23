"""Material library (density in kg/m^3). Names follow common Chinese shop-floor grades."""
from __future__ import annotations

import math

from .errors import SPEC_INVALID, CadError

MATERIALS: dict[str, dict] = {
    "Q235": {"density": 7850, "desc": "碳素结构钢"},
    "45#": {"density": 7850, "desc": "优质碳素钢 (C45)"},
    "S45C": {"density": 7850, "desc": "JIS G 4051 机械结构用碳钢"},
    "SUS304": {"density": 7930, "desc": "不锈钢 304"},
    "AL6061": {"density": 2700, "desc": "铝合金 6061"},
    "AL6061-T6": {"density": 2700, "desc": "铝合金 6061-T6"},
    "AL6063-T5": {"density": 2700, "desc": "铝型材 6063-T5"},
    "AL7075-T6": {"density": 2810, "desc": "铝合金 7075-T6"},
    "POM": {"density": 1410, "desc": "聚甲醛"},
    "HDPE": {"density": 950, "desc": "高密度聚乙烯"},
    "透明PVC": {"density": 1300, "desc": "透明 PVC（封板材料）"},
    "SPCC": {"density": 7850, "desc": "冷轧钣金"},
    "40Cr": {"density": 7850, "desc": "合金结构钢"},
    # 密度取等效牌号公开值（CDA C90700 8.77、EN CC481K 8.77 g/cm³）
    "ZCuSn10P1": {"density": 8770, "desc": "铸造锡青铜（导套）"},
    # 铸造材料：cast_min_wall = 砂型铸造最小壁厚（mm，中小件经验值）
    "HT200": {"density": 7200, "desc": "灰铸铁 HT200", "cast_min_wall": 6},
    "HT250": {"density": 7250, "desc": "灰铸铁 HT250", "cast_min_wall": 8},
    "QT450-10": {"density": 7100, "desc": "球墨铸铁 QT450-10", "cast_min_wall": 6},
    "ZG270-500": {"density": 7850, "desc": "铸钢 ZG270-500", "cast_min_wall": 10},
    "ZL102": {"density": 2650, "desc": "铸造铝合金 ZAlSi12", "cast_min_wall": 4},
    "ZL104": {"density": 2630, "desc": "铸造铝合金 ZAlSi9Mg", "cast_min_wall": 4},
}


# 力学性能（假设值，取自本仓库已有模板/校核的同一取值，使用时在结果里标“库内假设值”须人确认）：
# 钢 E=206000；45# 屈服保守 300（strap-clamp）；6061-T6 E=69000（夹持校核）。Q235 屈服按厚度分档，见 yield_strength。
MECHANICAL: dict[str, dict] = {
    "Q235": {"E_MPa": 206000.0},
    "45#": {"E_MPa": 206000.0, "yield_MPa": 300.0},
    "AL6061-T6": {"E_MPa": 69000.0},
}


# GB/T 700 Q235 屈服强度下限按厚度（或直径）分档：(上限 mm, MPa)。超过 100 mm 不在此取值。
_Q235_YIELD = ((16, 235.0), (40, 225.0), (100, 215.0))


def yield_strength(name: str | None, thickness_mm: float | None) -> tuple[float, str] | None:
    """(屈服强度 MPa, 来源说明)；库内没有返回 None。"""
    if name == "Q235":
        if thickness_mm is None:
            return 215.0, "GB/T 700 Q235，零件厚度未能确定，取 215"
        found = next((v for limit, v in _Q235_YIELD if thickness_mm <= limit), None)
        return None if found is None else (found, f"GB/T 700 Q235，厚度 {thickness_mm:g} mm 档")
    value = MECHANICAL.get(name, {}).get("yield_MPa")
    return None if value is None else (value, f"{name} 库内假设值")


# 热处理经验硬度（中小截面；TODO(核对手册)）：process → 硬度；local_induction = 表面高频淬火 (硬度, 淬硬层深)
HEAT_TREATMENT = {
    "45#": {"quench_temper": "220~250HBW", "normalize": "170~217HBW", "local_induction": ("40~45HRC", "1~1.5")},
    "40Cr": {"quench_temper": "241~286HBW", "normalize": "179~229HBW", "local_induction": ("48~53HRC", "1~1.5")},
}
HEAT_PROCESS = {"quench_temper": "调质处理", "normalize": "正火处理"}

# 车/铣成形但材料为铸件（未给 casting 毛坯设计）时的铸件技术要求（按材料大类）
CAST_PART_NOTES = {
    "HT": ["铸件不得有砂眼、气孔、缩松、裂纹等铸造缺陷。", "铸件经人工时效处理，消除内应力。"],
    "QT": ["铸件不得有砂眼、气孔、缩松、裂纹等铸造缺陷。", "铸件经退火处理，消除内应力。"],
    "ZG": ["铸件不得有砂眼、气孔、缩孔、裂纹等铸造缺陷。", "铸钢件经正火处理。"],
    "ZL": ["铸件不得有气孔、缩松、裂纹等铸造缺陷。"],
}


def cast_part_notes(material: str) -> list[str]:
    if "cast_min_wall" not in MATERIALS.get(material, {}):
        return []
    return next((v for k, v in CAST_PART_NOTES.items() if material.startswith(k)), [])


def density(name: str) -> float:
    if name not in MATERIALS:
        raise CadError(SPEC_INVALID, f"unknown material {name!r}", hint=f"available: {sorted(MATERIALS)}")
    return MATERIALS[name]["density"]


def model_density(name: str, specified: float | None) -> float:
    """Retain archive labels that cannot identify a unique library grade."""
    if name in ("A3", "优力胶", "201", "Q235A", "45", "不锈钢"):
        if specified is None:
            raise CadError(SPEC_INVALID, f"archived {name} requires explicit material_density_kg_m3")
        return specified
    reference = density(name)
    return reference if specified is None else specified


def density_review(info: dict) -> dict | None:
    """Compare one native part's mass/volume ratio with its exact library grade.

    This compares model data, including potential mass overrides and multiple
    bodies. It neither identifies a material nor sets a manufacturing tolerance.
    """
    grade = info.get("material")
    observed = info.get("effective_density_kg_m3")
    volume = info.get("volume_mm3")
    if (info.get("kind") != "part" or not isinstance(grade, str) or grade not in MATERIALS
            or not all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in (observed, volume))):
        return None
    reference = density(grade)
    return {"material": grade, "library_density_kg_m3": reference,
            "effective_density_kg_m3": observed, "library_mass_kg": reference * volume * 1e-9,
            "model_minus_library_kg": (observed - reference) * volume * 1e-9,
            "status": "match" if math.isclose(observed, reference, rel_tol=1e-9) else "review"}


def cad_mass_comparison(grade: str, specified: float, measured: dict) -> dict | None:
    """Compare mass for the same CAD geometry at library density only with matched native readback."""
    mass = measured.get("mass_kg")
    observed = measured.get("density_kg_m3")
    if (measured.get("source") != "cad" or measured.get("material") != grade
            or measured.get("override_mass", False) is not False
            or not all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in (mass, observed))
            or not math.isclose(observed, specified, rel_tol=1e-8)):
        return None
    comparison = density_review(dict(kind="part", material=grade, effective_density_kg_m3=observed,
                                     volume_mm3=mass / observed * 1e9))
    if comparison and comparison["status"] == "review":
        return dict(comparison, cad_mass_kg=mass)
    return None


def mass_balance(part, measured: dict) -> dict | None:
    """Separate volume and effective-density effects using one unrounded CAD mass/volume pair."""
    if measured.get("source") != "cad" or "volume_mm3" not in measured:
        return None
    if measured.get("override_mass") is not False:
        return dict(status="unverified", reason="mass_override" if measured.get("override_mass") is True
                    else "override_unknown")
    grade = measured.get("mapped_grade", measured.get("material"))
    native = measured.get("material")
    mass, volume = measured.get("mass_kg"), measured.get("volume_mm3")
    observed = measured.get("density_kg_m3")
    if (grade != part.material or not isinstance(native, str) or not native.strip()
            or not all(type(x) in (int, float) and math.isfinite(x) and x > 0
                       for x in (mass, volume, observed, part.volume_mm3, part.density))
            or not math.isclose(mass, volume * 1e-9 * observed, rel_tol=1e-9)):
        return dict(status="unverified", reason="inconsistent_mass_properties")
    reference = volume * 1e-9 * part.density
    estimate = part.volume_mm3 * 1e-9 * part.density
    if not all(math.isfinite(v) and v > 0 for v in (reference, estimate)):
        return dict(status="unverified", reason="invalid_reference_mass")
    return dict(status="review" if not math.isclose(observed, part.density, rel_tol=1e-8) else "density_match",
                grade=grade, native_material=native, database=measured.get("material_database"),
                spec_density_kg_m3=part.density, effective_density_kg_m3=observed,
                spec_volume_mm3=part.volume_mm3, cad_volume_mm3=volume,
                spec_mass_kg=estimate, cad_mass_kg=mass, same_volume_spec_mass_kg=reference,
                volume_effect_kg=reference-estimate, density_effect_kg=mass-reference,
                net_difference_kg=mass-estimate)
