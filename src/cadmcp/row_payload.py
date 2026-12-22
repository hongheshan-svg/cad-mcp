"""Horizontal transfer mass budget for mutually exclusive products sharing one tool."""
import math
from decimal import Decimal, ROUND_CEILING, localcontext

from pydantic import Field, StrictBool, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .materials import MATERIALS
from .slot_layout import Allowance, Length


class MovingSolid(Strict):
    sha256: Digest
    material: Label
    density_upper_kg_m3: Length
    volume_allowance_percent: Allowance = Field(description="体积上浮百分数，含制造、简化和量测余量")
    basis: Label = Field(description="该实体在随动构型下的材料、密度上界和体积余量依据")


class RowPayload(Strict):
    basis: Label = Field(description="随行清单、一拍一件、共用件与未建模质量的依据")
    single_product: StrictBool = Field(description="仅限同时携带一款产品一件，另计全部共用件")
    products: dict[Label, MovingSolid] = Field(
        min_length=1, max_length=16, description="按 product_row 中的名称绑定所有 variants 和 shared，不按顺序推断")
    tool: MovingSolid
    additional_upper_kg: Allowance = Field(description="其余随行件总质量上界，含未建模夹具、附件、紧固件和线缆")
    adapter_density_upper_kg_m3: Length
    adapter_volume_allowance_percent: Allowance

    @model_validator(mode="after")
    def one_at_a_time(self):
        if not self.single_product:
            raise ValueError("payload calculation requires one product per transfer")
        return self


def _mass(volume, density, percent):
    if not math.isfinite(volume) or volume <= 0:
        raise ValueError("invalid payload volume")
    # Convert mm³ and kg/m³ to kg. Round each contribution upwards to a milligram.
    with localcontext() as context:
        context.prec = 80
        context.rounding = ROUND_CEILING
        kg = Decimal(str(volume))*Decimal(str(density))*(1+Decimal(str(percent))/100)*Decimal("1e-9")
        return kg.quantize(Decimal("0.000001"))


def _check_density(material, upper):
    grade = next((v for k, v in MATERIALS.items() if k.casefold() == material.strip().casefold()), None)
    if grade and upper < grade["density"]:
        raise ValueError(f"density upper bound below library value for {material}, reconcile sources")


def _contribution(source, digest, volume):
    if digest != source.sha256:
        raise ValueError("payload evidence belongs to another STEP revision")
    _check_density(source.material, source.density_upper_kg_m3)
    mass = _mass(volume, source.density_upper_kg_m3, source.volume_allowance_percent)
    return dict(**source.model_dump(), volume_mm3=volume, upper_kg=float(mass))


def row_payload(drive, report):
    """Use the same registered geometry and interface as the layout and adapter."""
    req = drive.payload_from_steps
    row = report.get("product_row")
    if not row:
        raise ValueError("STEP payload requires product_row")
    measured = row["measured"]
    if {v["name"] for v in measured} != req.products.keys():
        raise ValueError("bind exactly all moving variants and shared parts")
    if row["overlaps"]:
        raise ValueError("resolve shared product overlaps before deriving payload")
    _check_density(drive.adapter.material, req.adapter_density_upper_kg_m3)
    tool = report["drive_interfaces"]["tool"]
    tool_mass = _contribution(req.tool, tool["face"]["sha256"], tool["volume_mm3"])
    fixed = Decimal(str(tool_mass["upper_kg"])) + Decimal(str(req.additional_upper_kg))
    products = {}
    for item in measured:
        name = item["name"]
        part = _contribution(req.products[name], item["sha256"], item["volume_mm3"])
        products[name] = dict(part, shared=item["shared"])
        if item["shared"]:
            fixed += Decimal(str(part["upper_kg"]))
    cases = {name: fixed + Decimal(str(p["upper_kg"])) for name, p in products.items() if not p["shared"]}
    largest = max(cases.values())
    applied = max(largest, Decimal(str(drive.payload_kg or 0)))
    return dict(basis=req.basis, products=products, tool=tool_mass, additional_upper_kg=req.additional_upper_kg,
                common_upper_kg=float(fixed), by_variant_kg={k: float(v) for k, v in cases.items()},
                governing_variants=[k for k, v in cases.items() if v == largest],
                declared_kg=drive.payload_kg, computed_kg=float(largest), applied_kg=float(applied),
                excludes_adapter=True, scope="one_product_per_move", production_release=False)


def with_adapter(drive, payload, plate):
    req = drive.payload_from_steps
    length, width = plate["size_mm"]
    volume = Decimal(str(length))*Decimal(str(width))*Decimal(str(drive.adapter.thickness_mm))
    blank = _mass(volume, req.adapter_density_upper_kg_m3, req.adapter_volume_allowance_percent)
    plate.update(blank_upper_kg=float(blank), blank_volume_mm3=float(volume),
                 density_upper_kg_m3=req.adapter_density_upper_kg_m3,
                 volume_allowance_percent=req.adapter_volume_allowance_percent)
    return float(Decimal(str(payload["applied_kg"])) + blank)
