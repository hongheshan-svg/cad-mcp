"""Average bearing pressure on a level three-point receiver, one rigid part at a time."""
import math

from pydantic import Field

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .learn.tripod import Distance
from .row_payload import _contribution
from .slot_layout import Allowance


class BearingLimit(Strict):
    sha256: Digest
    basis: Label = Field(description="工件与承托接触材料、表面及有效面积下界和允许平均压强的依据")
    mean_limit_mpa: float = Field(strict=True, ge=1e-8, le=1e6, allow_inf_nan=False)
    usable_area_fraction: float = Field(strict=True, ge=1e-6, le=1, allow_inf_nan=False,
                                        description="每个支点保证的有效接触面积占名义圆面积比例，含加工及接触损失")


class PadPressure(Strict):
    pad_material: Label
    basis: Label = Field(description="单一均质工件、三点竖向反力作用位置和载荷上界依据，限水平运动")
    normal_factor: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False,
                                 description="竖向反力计算放大系数，不改变重心投影的惯性偏移")
    products: dict[Label, BearingLimit] = Field(min_length=1, max_length=16)
    edge_reserve_mm: Allowance = Field(0, description="在放置及支点误差之外，另保留的工件接触边缘距离")
    alternative_diameters_mm: list[Distance] = Field(default_factory=list, max_length=8,
        description="相同工况下重新排布并比较的凸台直径，mm。只提案，不自动替换已回读零件")


def pressure_inputs(rest, drive, measured):
    study = rest.pressure
    payload = drive.payload_from_steps
    if not payload or not measured or payload.products.keys() != study.products.keys() or (
            {v["name"] for v in measured} != study.products.keys() or any(v["shared"] for v in measured)):
        raise ValueError("pad pressure requires one material and pressure basis per individual product")
    result = {}
    for item in measured:
        name = item["name"]
        limit = study.products[name]
        if limit.sha256 != item["sha256"]:
            raise ValueError("pad pressure evidence belongs to a different product revision")
        source = _contribution(payload.products[name], limit.sha256, item["volume_mm3"])
        result[name] = dict(product=name, source=source, pad_material=study.pad_material, basis=study.basis,
                            limit=limit.model_dump(mode="json"), normal_factor=study.normal_factor,
                            nominal_area_mm2=math.pi*(rest.pad_diameter_mm/2)**2)
    return result


def screen_pressure(inputs, spec, context, pads, support, *, areas=None, seated=False):
    """Bound each reaction independently, including all horizontal pad errors.

    For the affine barycentric weight f_i of pad i, the actual share is
    f_i(q - sum_j share_j * pad_error_j). After the stability check all
    shares are nonnegative and sum to one, so the displacement from all
    three pad errors is bounded by one error radius. The norm of grad f_i
    is the reciprocal of the nominal altitude. Bounds cannot be summed.
    """
    if support["issues"]:
        return dict(status="unresolved", issues=["support_unresolved"], production_release=False)
    nominal = inputs["nominal_area_mm2"]
    if areas is None:
        areas = [nominal]*3
    if len(areas) != 3 or not all(math.isfinite(a) and a > 0 for a in areas):
        raise ValueError("invalid bearing areas")
    limit = inputs["limit"]
    x, y, _ = support["centroid_mm"]
    g = context["gravity_m_s2"]
    force = inputs["source"]["upper_kg"]*g*inputs["normal_factor"]
    cases = {"gravity": 0.}
    if not seated:
        cases.update(loaded=support["loaded_acceleration_mm_s2"], stop=spec.stop_acceleration_mm_s2)
    rows = []
    for i, (u, v) in enumerate(pads):
        a, b = pads[i-1], pads[i-2]
        dx, dy = b[0]-a[0], b[1]-a[1]
        det = dx*(v-a[1])-dy*(u-a[0])
        share = (dx*(y-a[1])-dy*(x-a[0]))/det
        effective = min(nominal, areas[i])*limit["usable_area_fraction"]
        error = (context["pad_error_mm"]+spec.center_error_mm)*math.hypot(dx, dy)/abs(det)
        states = {}
        for name, accel in cases.items():
            shift = spec.factor*accel*support["height_bound_mm"]/(1000*g)
            radius = error+abs(dx/det)*shift
            upper = min(1., share+radius)
            pressure = force*upper/effective
            states[name] = dict(share_lower=max(0., share-radius), share_upper=upper, force_upper_n=force*upper,
                                mean_upper_mpa=pressure, margin_mpa=limit["mean_limit_mpa"]-pressure)
        governing = max(states, key=lambda name: states[name]["mean_upper_mpa"])
        diameter = 2*math.sqrt(states[governing]["force_upper_n"] /
                               (math.pi*limit["usable_area_fraction"]*limit["mean_limit_mpa"]))
        rows.append(dict(center_mm=list(pads[i]), gravity_share=share, effective_area_mm2=effective,
                         cases=states, governing=governing, required_diameter_mm=diameter))
    peak = max(s["mean_upper_mpa"] for r in rows for s in r["cases"].values())
    failed = peak > limit["mean_limit_mpa"]
    return dict(status="over_limit" if failed else "screened", issues=["pad_mean_pressure"] if failed else [],
                inputs=inputs, pads=rows, normal_bound_n=force, peak_mean_upper_mpa=peak,
                required_diameter_mm=max(r["required_diameter_mm"] for r in rows),
                stress_verified=False, production_release=False)
