"""Select a priced set of bridge blanks, with a centred four-hole joint."""
from decimal import Decimal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Distance
from .slot_layout import Length
from .standards import counterbore


class BridgeOffer(Strict):
    code: Label
    basis: Label = Field(description="本组合毛坯和工艺报价、等效刚度及适用工况的依据")
    post_width_mm: Distance
    post_thickness_mm: Distance
    arm_width_mm: Distance
    arm_thickness_mm: Distance
    joint_stiffness_nm_rad: float = Field(strict=True, ge=1e-6, le=1e12, allow_inf_nan=False)
    processes: list[Label] = Field(min_length=2, max_length=48, description="本组合允许的上下端预紧工艺名称")
    set_cost: Length = Field(description="一套其余全部差异费用，不重复计螺钉整包、沉孔及紧固工艺")
    setups: int = Field(strict=True, gt=0, le=10000)
    installation_steps: int = Field(strict=True, gt=0, le=10000)


class BridgeStock(Strict):
    basis: Label = Field(description="同批量报价、孔距网格与净边界依据。仅适用对称等刚度矩形连接")
    pitch_step_mm: Distance = Field(ge=.001)
    edge_web_mm: Distance = Field(description="最大沉孔投影至立板边界的保留量，已含制造及定位误差")
    between_web_mm: Distance = Field(description="相邻沉孔间保留量，已含制造及定位误差")
    offers: list[BridgeOffer] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def unique(self):
        if len({r.code.strip().casefold() for r in self.offers}) != len(self.offers):
            raise ValueError("duplicate bridge offer code")
        return self

    def validate_for(self, bridge):
        study = bridge.flexure
        preload = bridge.post_screws and bridge.post_screws.preload
        if not study or not preload or study.alternatives_mm or study.joint_stiffness_nm_rad is not None:
            raise ValueError("stock search requires preload and flexure with sections and stiffness only in offers")
        ends = {p.name: p.end for p in preload.processes}
        for row in self.offers:
            names = set(row.processes)
            if (len(names) != len(row.processes) or not names <= ends.keys()
                    or {ends[k] for k in names} != {"bottom", "top"}):
                raise ValueError("bind distinct known tightening processes at both ends of every offer")


def _d(value):
    return Decimal(str(value))


def resolve_offer(bridge, index):
    """Largest pitches on the supplied grid within a centred rectangular footprint."""
    search = bridge.stock_search
    offer = search.offers[index]
    diameter = _d(counterbore(bridge.post_thread)[0])
    step = _d(search.pitch_step_mm)
    reserve = diameter + 2*_d(search.edge_web_mm)
    dx, dy = [((_d(side)-reserve)//step)*step for side in (offer.post_width_mm, offer.post_thickness_mm)]
    if min(dx, dy) < diameter + _d(search.between_web_mm):
        return None
    screws = bridge.post_screws
    processes = [p for p in screws.preload.processes if p.name in offer.processes]
    preload = screws.preload.model_copy(update={"processes": processes})
    study = bridge.flexure.model_copy(update={"joint_stiffness_nm_rad": offer.joint_stiffness_nm_rad})
    return bridge.model_copy(update=dict(stock_search=None, post_pitch_mm=float(dx), post_row_pitch_mm=float(dy),
        post_width_mm=offer.post_width_mm, post_thickness_mm=offer.post_thickness_mm, flexure=study,
        arm_width_mm=offer.arm_width_mm, arm_thickness_mm=offer.arm_thickness_mm,
        post_screws=screws.model_copy(update={"preload": preload})))


def selected_bridge(bridge, option):
    if bridge and bridge.stock_search:
        pick = option["selected_stock"]
        if pick is None or (candidate := resolve_offer(bridge, pick)) is None:
            raise ValueError("no selected bridge stock")
        return candidate
    return bridge


def compare_stock(bridge, option, evaluate):
    """Check every quoted combination on the same route; retain only the best full report."""
    trials = option["stock_trials"] = []
    best = chosen = first = None
    for index, offer in enumerate(bridge.stock_search.offers):
        row = dict(code=offer.code, issues=[], post_mm=[offer.post_width_mm, offer.post_thickness_mm],
                   arm_mm=[offer.arm_width_mm, offer.arm_thickness_mm], setups=offer.setups,
                   installation_steps=offer.installation_steps, stiffness_nm_rad=offer.joint_stiffness_nm_rad)
        trials.append(row)
        candidate = resolve_offer(bridge, index)
        if candidate is None:
            row["issues"].append("post_pitch_grid")
            continue
        attempt = evaluate(candidate)
        if first is None:
            first = attempt
        detail = attempt["receiver_bank"]["bridge"]
        flexure = detail.get("flexure", {})
        row.update(issues=attempt["issues"][:], pitch_mm=[candidate.post_pitch_mm, candidate.post_row_pitch_mm],
                   blank_upper_kg=detail.get("blank_upper_kg"), max_tip_mm=flexure.get("max_tip_mm"),
                   min_joint_stiffness_nm_rad=flexure.get("min_joint_stiffness_nm_rad"))
        if window := detail.get("tray_mount", {}).get("head_window"):
            row["head_window"] = window
            row["seat_limits"] = [
                dict(depth_mm=seat["depth_mm"], min_web_mm=seat["min_web_mm"],
                     plane_gap_lower_mm=seat["options"][0]["plane_gap_lower_mm"],
                     common_issues=sorted(set.intersection(*(set(v["issues"]) for v in seat["options"]))))
                for seat in detail["tray_mount"]["seats"]]
        if play := detail.get("tray_mount", {}).get("play"):
            row.update(tray_pitch_mm=detail["tray_mount"]["pitch_mm"], mount_play=play)
        if row["issues"]:
            continue
        pair = detail["post_screws"]["selected"]
        other = _d(offer.set_cost)*pair["set_count"]
        fastening = pair["total_variable_cost"]
        if "tray_mount" in detail:
            mount = detail["tray_mount"]
            fastening = mount["selected"]["combined_cost"]
            row.update(tray_pitch_mm=mount["pitch_mm"], tray_screw=mount["selected"]["code"])
        total = other + _d(fastening)
        row.update(other_cost=float(other), fastening_cost=fastening, total_cost=float(total),
                   processes=[pair[end]["process"]["name"] for end in ("bottom", "top")])
        if process := row.get("mount_play", {}).get("selected_process"):
            row.update(hole_process=process["code"], hole_process_cost=process["total_cost"],
                       setups=offer.setups+process["setups"])
        rank = (total, row["setups"], offer.installation_steps, index)
        if best is None or rank < best:
            best, chosen = rank, attempt
    option["selected_stock"] = best[-1] if best else None
    if chosen is not None:
        option.update(chosen)
    else:
        if first is not None:
            option.update(first)
            bank = option["receiver_bank"]
            bank["eligible"] = []
            for key in ("post_screws", "tray_mount"):
                if joint := bank["bridge"].get(key):
                    joint["selected"] = None
        option.setdefault("issues", []).append("no_bridge_stock")


def audit_stock(spec, search, sites, post_bounds):
    """Independent of grid synthesis. Inspect only measured pilot entries of this one post."""
    from itertools import combinations, product
    from math import dist, isfinite

    lo, hi = post_bounds
    diameter = counterbore(spec.post_thread)[0]
    tol = 1e-5
    ends = {}
    for end, plane in (("bottom", lo[2]), ("top", hi[2])):
        points = [s["entry_mm"] for s in sites if s["end"] == end]
        if (len(points) != 4 or any(len(p) != 3 or not all(map(isfinite, p)) for p in points)
                or not all(map(isfinite, (*lo, *hi)))):
            raise ValueError("expected four finite pilot entries at each post end")
        axes = [[min(p[i] for p in points), max(p[i] for p in points)] for i in (0, 1)]
        pitch = [b-a for a, b in axes]
        web = min(dist(a[:2], b[:2]) for a, b in combinations(points, 2))-diameter
        edge = min(min(p[i]-lo[i], hi[i]-p[i]) for i in (0, 1) for p in points)-diameter/2
        complete = all(sum(dist(p, (x, y, plane)) <= tol for p in points) == 1 for x, y in product(*axes))
        centered = all(abs(a+b-lo[i]-hi[i]) <= 2*tol for i, (a, b) in enumerate(axes))
        on_grid = all(abs(v-round(v/search.pitch_step_mm)*search.pitch_step_mm) <= tol for v in pitch)
        match = (complete and centered and on_grid and web+tol >= search.between_web_mm
                 and edge+tol >= search.edge_web_mm
                 and dist(pitch, [spec.post_pitch_mm, spec.post_row_pitch_mm]) <= tol)
        ends[end] = dict(pitch_mm=pitch, projected_edge_mm=edge, between_mm=web, matched=match)
    return dict(ends=ends, matched=len(sites) == 8 and all(v["matched"] for v in ends.values()),
                production_release=False)
