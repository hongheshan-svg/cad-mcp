"""Equal-height receiver on two side webs. Preliminary checks, not release."""
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .selection_order import screening_only
from .slide_support import SlideSupport, check_slide_support
from .slot_layout import Allowance, Length

_G = 9.80665
_Size = Annotated[float, Field(strict=True, ge=.1, le=1e5)]


class LandingDuty(Strict):
    basis: Label
    gross_kg: Length = Field(description="含箱、装入物与随附件的总质量上界或试算值")
    vertical_factor: float = Field(strict=True, ge=1, le=100)
    horizontal_N: Allowance = Field(description="传给接架的水平合力上界，含冲击系数，按最短底边复核")
    force_height_mm: Allowance = Field(description="水平力作用线距地面高度上界")
    friction_min: float = Field(strict=True, ge=0, le=2)
    strip_mm: _Size = Field(description="有效受弯条带宽度假设，沿抽出方向。必须另核实际扩散宽度")
    deflection_limit_mm: Length
    level_error_mm: Allowance = Field(description="空载两台面相对标高误差上界，含地面、接缝与制造误差")
    step_limit_mm: Allowance = Field(description="允许交接高差，计入弯曲挠度")
    overhead_gap_mm: Allowance = Field(description="门等障碍物相对理想承接面的名义净高")
    overhead_reserve_mm: Allowance


class LandingStand(Strict):
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,46}$")
    slide: SlideSupport
    seat: Label = Field(description="唯一对应接架整块顶面的固定接触矩形")
    height_mm: _Size = Field(description="从承接面到实际地面的高度，装配局部 +Z 向下")
    base_mm: _Size
    web_mm: _Size
    decks_mm: list[_Size] = Field(min_length=1, max_length=12)
    material: Label
    density_kg_m3: _Size
    modulus_MPa: Length
    allowable_MPa: Length
    duties: dict[Label, LandingDuty] = Field(min_length=1, max_length=8)

    def size(self):
        rect = self.slide.seats[self.seat]
        axis = "XY".index(self.slide.direction[1])
        return tuple(rect.high_mm[i]-rect.low_mm[i] for i in (axis, 1-axis))

    @model_validator(mode="after")
    def dimensions(self):
        if self.seat not in self.slide.seats or self.duties.keys() != self.slide.loads.keys():
            raise ValueError("bind a registered seat and one duty to each gravity case")
        if len(set(self.decks_mm)) != len(self.decks_mm):
            raise ValueError("duplicate deck thickness")
        length, width = self.size()
        if width <= 2*self.web_mm or min(length, width) < .1:
            raise ValueError("insufficient space for the side webs")
        if self.base_mm+max(self.decks_mm)+.1 > self.height_mm:
            raise ValueError("no web height remains")
        if any(d.strip_mm > length or d.horizontal_N and d.force_height_mm == 0 for d in self.duties.values()):
            raise ValueError("check strip width and horizontal load height")
        return self


def _assembly(request, index, deck):
    length, width = request.size()
    base, wall, height = request.base_mm, request.web_mm, request.height_mm
    rise = height-deck-base
    name = f"{request.name}-{index:02}"
    steps, components, bom = [], [], {}
    volume = 0.

    def plate(key, title, size, offset, rotation=0):
        nonlocal volume
        x, y, t = size
        qty = x*y*t
        volume += qty
        if size not in bom:
            model = f"{name}-{key}"
            part = dict(kind="part", name=model, title=title, part_no=model, material=request.material,
                        material_density_kg_m3=request.density_kg_m3,
                        parameters=dict(Length=x, Width=y, Thickness=t),
                        base=dict(type="extrude", thickness="Thickness",
                                  profile=dict(shape="rect", width="Length", height="Width")))
            steps.append(dict(spec=part, expect=dict(bbox_mm=[x, y, t], bbox_tol_mm=.001,
                                                     volume_mm3=qty, volume_tol_mm3=.01)))
            bom[size] = dict(name=model, size_mm=list(size), quantity=0)
        row = bom[size]
        row["quantity"] += 1
        components.append(dict(id=key, source="part:"+row["name"],
                               place=dict(align="CS_Origin", to="ASM.CS_Origin",
                                          offset=offset, rotate=[rotation, 0, 0])))

    plate("Deck", "承接平板", (length, width, deck), [0, 0, 0])
    plate("Base", "接架底板", (length, width, base), [0, 0, height-base])
    for key, y in (("SideA", width/2), ("SideB", -width/2+wall)):
        plate(key, "纵向立板", (length, rise, wall), [0, y, deck+rise/2], 90)
    assembly = dict(kind="assembly", name=name, title="等高接架试装", part_no=name, components=components)
    steps.append(dict(spec=assembly, expect=dict(bbox_mm=[length, width, height], bbox_tol_mm=.001)))
    for model in [r["name"] for r in bom.values()]+[name]:
        steps.append(dict(spec=dict(kind="drawing", model=model, title_block=dict(designer="AI", revision="TRIAL")),
                          expect=dict(pdf_pages=1)))
    return steps, list(bom.values()), volume*request.density_kg_m3/1e9


def _assess(request, load, deck, mass, projection, seat_only):
    length, span = request.size()
    width = load.strip_mm
    moment_inertia = width*deck**3/12
    point = load.gross_kg*_G*load.vertical_factor
    # Simple supports at the outside edges. Full vertical envelope applied
    # at midspan of one effective strip, plus that strip's own weight.
    distributed = span*width*deck*request.density_kg_m3*_G/1e9
    moment = span*(point/4+distributed/8)
    stress = moment*deck/(2*moment_inertia)
    sag = (point/48+5*distributed/384)*span**3/(request.modulus_MPa*moment_inertia)
    # During transfer the stand may still be unloaded. Do not rely on the
    # payload to increase the resisting moment or the friction budget.
    weight = mass*_G
    tip = weight*min(length, span)/2-load.horizontal_N*load.force_height_mm
    slip = weight*load.friction_min-load.horizontal_N
    gap = load.overhead_gap_mm-load.level_error_mm
    step = load.level_error_mm+sag
    on_seat = not any(v["to_mm"] >= request.slide.stroke_mm for v in seat_only["holds"])
    checks = dict(receiver_at_exit=on_seat, projection=projection["status"] == "projection_inside",
                  bending=stress <= request.allowable_MPa, deflection=sag <= load.deflection_limit_mm,
                  level=step <= load.step_limit_mm, overhead=gap > load.overhead_reserve_mm+1e-7,
                  sliding=slip > 1e-7, overturning=tip > 1e-7)
    return dict(basis=load.basis, design_point_N=point, strip_weight_N=distributed,
                moment_Nmm=moment, stress_MPa=stress, sag_mm=sag, step_bound_mm=step,
                overhead_lower_mm=gap, sliding_reserve_N=slip, overturning_reserve_Nmm=tip,
                floor_shear_shortfall_N=max(0., -slip), floor_moment_shortfall_Nmm=max(0., -tip),
                checks=checks, holds=[k for k, ok in checks.items() if not ok])


@screening_only
def plan_landing_stand(request: LandingStand):
    slide = check_slide_support(request.slide)
    # An adjacent table must not mask a receiver too short to accept the load.
    rect = request.slide.seats[request.seat]
    isolated = check_slide_support(request.slide.model_copy(update={"seats": {request.seat: rect}}))
    trials = []
    for i, deck in enumerate(request.decks_mm, 1):
        steps, bom, mass = _assembly(request, i, deck)
        results = {k: _assess(request, d, deck, mass, slide["loads"][k], isolated["loads"][k])
                   for k, d in request.duties.items()}
        trials.append(dict(deck_mm=deck, nominal_mass_kg=mass, duties=results, bom=bom,
                           status="hold" if any(v["holds"] for v in results.values()) else "screened",
                           trial_steps=steps))
    return dict(slide=slide, trials=trials, seat=request.seat, deck_center_mm=[
        (a+b)/2 for a, b in zip(rect.low_mm, rect.high_mm)], assembly_x=request.slide.direction,
        assembly_z="down", motion_authorized=False,
        unresolved=["接架与原支承的实际分载、地面平整及局部接触", "板的双向弯曲、立板稳定、连接与疲劳",
                    "满箱质量、重心、冲击、摩擦及人体操作力", "定位、防滑固定、防夹、门扫掠与通道"])
