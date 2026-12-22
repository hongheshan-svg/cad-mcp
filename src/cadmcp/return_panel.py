"""Offline review of the development of a four-sided return panel."""
from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import RingFile
from .slot_layout import Allowance, Length


class PanelCutList(Strict):
    basis: Label
    stock_mm: tuple[Length, Length]
    thickness_mm: Length
    inner_radius_mm: Length
    k_factor: float = Field(strict=True, ge=0, le=1)
    net_area_mm2: float = Field(strict=True, gt=0, allow_inf_nan=False)
    outer_cut_mm: Length
    inner_cut_mm: Allowance
    bends: int = Field(strict=True, ge=0)
    openings: int = Field(strict=True, ge=0)


class ReturnPanel(Strict):
    source: RingFile
    basis: Label = Field(description="成形件构型、局部坐标和折弯系数的来源")
    k_factor: float = Field(strict=True, ge=0, le=1)
    reference: PanelCutList | None = None


def compare_cutlist(metrics, reference):
    """Compare values at 0.01 reporting resolution. These are not shop tolerances."""
    if reference is None:
        return dict(issues=["missing_cutlist"], differences={}, cutlist_agrees=False)
    expected = reference.model_dump(exclude={"basis"})
    actual = metrics.copy()
    for values in (expected, actual):
        values["short_mm"], values["long_mm"] = sorted(values.pop("stock_mm"))
    differences = {key: actual[key] - value for key, value in expected.items()}
    issues = [key for key, delta in differences.items()
              if abs(delta) > (1e-8 if key in ("k_factor", "bends", "openings") else .005001)]
    return dict(issues=issues, differences=differences, cutlist_agrees=not issues,
                reference_basis=reference.basis)
