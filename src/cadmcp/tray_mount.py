"""Trial connection of a removable three-pad rest to a receiver arm."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir import PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .materials import density
from .mount_play import MountFit, MountPlay, screen_play
from .post_screws import PostScrews, _d, screw_group, select_post_screws
from .row_payload import _mass
from .rules import check_part, summarize
from .slot_layout import Allowance, Length
from .catalogs.socket import SocketDemand
from .standards import clearance, counterbore, ext_thread


class PlaneClearance(Strict):
    basis: Label = Field(description="工件下表面相对支承平面的最不利位置、头部和沉孔偏差依据")
    required_mm: Length = Field(description="螺钉头到工件的最小法向净距，严格大于此值")
    loss_mm: Allowance = Field(description="支点高度偏差、工件下凸、变形等额外损失，不含 recess_allowance_mm")


def head_window(req, plane, pad_height, base_thickness):
    """Upper head height and recess window before thread and supply checks."""
    pad = _d(pad_height)
    head = _d(req.head_height_mm)
    error = _d(req.recess_allowance_mm)
    gap = _d(plane.required_mm) + _d(plane.loss_mm)
    web = _d(base_thickness) - _d(req.min_web_mm) - _d(req.grip_error_mm)
    reach = head + _d(req.driver_reach_mm) - error
    return dict(cover_depth_min_mm=float(head + error + _d(req.min_head_cover_mm)),
                plane_depth_exclusive_mm=float(head + error + gap - pad),
                depth_max_mm=float(min(web, reach)),
                head_height_exclusive_by_web_mm=float(web + pad - error - gap),
                required_mm=plane.required_mm, loss_mm=plane.loss_mm,
                recess_allowance_mm=req.recess_allowance_mm, basis=plane.basis)


class TrayMount(Strict):
    catalog: SocketDemand | None = Field(None, description="按本地全牙内六角螺钉系列核查全部试算备选及建模参数")
    plane_clearance: PlaneClearance | None = Field(None, description="按承托面到工件的净距反求沉孔和头高限制，复验实际零件")
    basis: Label = Field(description="同一接合面、上方装拆、通牙及公差依据。仅试装，不证明定位或承载")
    tray_no: Label = Field(description="加工新沉孔后的承托独立图号")
    screws: PostScrews
    fit: MountFit | None = Field(None, description='可选，两处圆孔同时约束三处承托中心，缺失时不检验平面偏移')
    pitch_step_mm: Length = Field(ge=.001)
    land_mm: Length = Field(description="孔间及边缘名义余量，已包含加工与位置误差")
    min_pitch_mm: Length = Field(description="独立给定的两孔最小中心距，须包含定位和装配限制")
    max_tap_ratio: float = Field(strict=True, gt=0, le=20, description="工艺允许的最大通牙长度与公称直径比")

    @model_validator(mode="after")
    def family(self):
        if (not self.screws.solid or self.screws.preload or self.screws.thread not in ("M3", "M4", "M5", "M6")
                or not self.screws.min_head_cover_mm):
            raise ValueError("tray trial requires a recessed solid metric screw without post preload assumptions")
        if self.fit:
            bore = clearance(self.screws.thread)
            major = ext_thread(self.screws.thread)[0]
            if not (self.fit.hole_mm[0] <= bore <= self.fit.hole_mm[1]
                    and self.fit.body_mm[0] <= major <= self.fit.body_mm[1]):
                raise ValueError("mount fit must include modelled through hole and shaft diameters")
            if any(not p.hole_mm[0] <= bore <= p.hole_mm[1] for p in self.fit.processes or ()):
                raise ValueError("hole process must include modelled through diameter")
        return self


def plan_mount(spec, h, tray, sets, envelope):
    """Keep the two passage holes, original support geometry and all outer envelopes."""
    cfg = spec.tray_mount
    req = cfg.screws
    dims = tray["parameters"]
    features = tray["features"]
    if ([f["name"] for f in features] != ["Pad1", "Pad2", "Pad3", "Passages"]
            or cfg.tray_no.casefold() == tray["part_no"].casefold()):
        raise ValueError("mount requires a new number and a plain three-pad rest with two passage holes")
    issues = []
    report = dict(issues=issues, selected=None, seats=[], production_release=False,
                  strength_verified=False, location_verified=False, purchase_authorized=False)
    width, _, thick = h["arm_size_mm"]
    cap = counterbore(req.thread)[0]
    major = ext_thread(req.thread)[0]
    step = _d(cfg.pitch_step_mm)
    span = _d(min(width, dims["Length"]))-_d(cap)-2*_d(cfg.land_mm)
    pitch = float((span//step)*step)
    positions = [[-pitch/2, 0.], [pitch/2, 0.]]
    report.update(pitch_mm=pitch, sites_xy_mm=positions, thread=req.thread, seat_diameter_mm=cap,
                  passage_diameter_mm=dims["PassD"], tray_base_mm=dims["BaseT"])
    if (pitch < max(cfg.min_pitch_mm, cap+cfg.land_mm, major+spec.flexure.bore_growth_mm)
            or pitch+major+spec.flexure.bore_growth_mm >= width-spec.flexure.width_loss_mm):
        issues.append("tray_mount_pitch")
    if thick+max(req.pilot_depth_error_mm, req.thread_depth_error_mm) > cfg.max_tap_ratio*major:
        issues.append("tray_tap_ratio")
    # Treat separate Y sections independently only if even enlarged bores cannot meet.
    if (h["tray_pitch_mm"] < dims["PassD"]+major+2*spec.flexure.bore_growth_mm
            or h["tray_pitch_mm"] < dims["PassD"]+cap+2*cfg.land_mm):
        issues.append("tray_passage_land")
    for pad in features[:3]:
        if any(math.dist(xy, pad["profile"]["center"]) < (cap+dims["PadD"])/2+cfg.land_mm for xy in positions):
            issues.append("tray_pad_land")
            break
    if issues:
        return report, None
    if cfg.fit:
        pads = [pad["profile"]["center"] for pad in features[:3]]
        play = screen_play(MountPlay(fit=cfg.fit, quantity=sets, sites_xy_mm=positions, points_xy_mm=pads))
        report.update(play=play, pad_diameter_mm=dims["PadD"], pad_height_mm=dims["PadH"])
        if play["issues"]:
            issues.extend(play["issues"])
            return report, None
    # A different recess changes grip, not screw mass. Reuse the same
    # residual hardware budget across recesses of one SKU.
    process = report.get("play", {}).get("selected_process")
    extra_cost = _d(process["total_cost"]) if process else _d(0)
    if plane := cfg.plane_clearance:
        report["head_window"] = head_window(req, plane, dims["PadH"], dims["BaseT"])
    by_mass = {}
    best = pair = None
    for seat in req.seats:
        depth = _d(seat.depth_mm)
        group = screw_group(req, _d(dims["BaseT"])-depth, depth, thick, thick, through=True)
        if plane:
            clearance_min = (_d(dims["PadH"]) + depth - _d(req.head_height_mm)
                             - _d(req.recess_allowance_mm) - _d(plane.loss_mm))
            for candidate in group["options"]:
                candidate["plane_gap_lower_mm"] = float(clearance_min)
                if clearance_min <= _d(plane.required_mm) + _d(1e-5):
                    candidate["issues"].append("tray_head_clearance")
        report["seats"].append(dict(depth_mm=seat.depth_mm, **group))
        for sku, row in zip(req.options, group["options"], strict=True):
            if row["issues"]:
                continue
            needed = sets*2
            packs = (needed+sku.pack_size-1)//sku.pack_size
            if sku.available_packs is not None and packs > sku.available_packs:
                row["issues"].append("tray_supply")
                continue
            volume = math.pi/4*(req.head_diameter_mm**2*req.head_height_mm
                                + major**2*(sku.length_mm+sku.length_error_mm))
            mass = 2*_mass(volume, density(req.solid.material), 0)
            remaining = _d(spec.hardware_upper_kg)-mass
            if remaining <= 0:
                row["issues"].append("tray_mass")
                continue
            if remaining not in by_mass:
                candidate = spec.model_copy(update={"hardware_upper_kg": float(remaining)})
                by_mass[remaining] = select_post_screws(candidate, h, sets, envelope=envelope)
            other = by_mass[remaining]
            if not other["selected"]:
                row["issues"].append("no_combined_post_pair")
                continue
            quantity = packs*sku.pack_size
            material = _d(sku.unit_cost)*quantity
            machining = _d(seat.pair_cost)*sets
            total = material+machining+extra_cost+_d(other["selected"]["total_variable_cost"])
            rank = (total, depth, sku.length_mm)
            if best is None or rank < best:
                best, pair = rank, other
                report["selected"] = dict(**row, depth_mm=seat.depth_mm, grip_mm=group["grip_mm"],
                    nominal_blank_kg=float(mass), machining_cost=float(machining), combined_cost=float(total),
                    supply=dict(code=sku.code, length_mm=sku.length_mm, required=needed, quantity=quantity, packs=packs,
                                surplus=quantity-needed, supply_known=sku.available_packs is not None, cost=float(material)))
                if process:
                    report["selected"].update(hole_process=process["code"], hole_process_cost=float(extra_cost))
    if not pair:
        issues.append("no_tray_screw")
    return report, pair


def drill_tray(job, mount, h):
    item = h["tray_mount"]
    selected = item["selected"]
    p = job["part"]
    p["part_no"] = mount.tray_no
    p["parameters"].update(SeatD=item["seat_diameter_mm"],
                           Recess=selected["depth_mm"])
    p["features"].append(dict(feature="hole", name="ArmFix", face="top", type="counterbore", size=clearance(item["thread"]),
                              depth="through", positions=item["sites_xy_mm"],
                              counterbore=dict(diameter="SeatD", depth="Recess")))
    planned = PartSpec(**p)
    checks = summarize(check_part(resolve_part(planned)))
    if not checks["passed"]:
        raise ValueError(f"tray mount failed checks: {checks['findings']}")
    job["part"] = planned.model_dump(mode="json")
    job["drawing"]["notes"][1] = "中间纵排两孔仅避让，横排沉孔固定。"
    job["drawing"]["notes"].append("空载自上装入，头部不得高出板面。")
    if plane := mount.plane_clearance:
        job["drawing"]["notes"].append(
            f"试配头高{mount.screws.head_height_mm:g}，头顶至工件净距须大于{plane.required_mm:g}。")
    if process := item.get("play", {}).get("selected_process"):
        lo, hi = process["hole_mm"]
        job["drawing"]["notes"].extend([
            f"横排通孔直径 {lo}～{hi} mm。",
            f"按图示原点核孔心径向偏差≤{process['hole_center_mm']} mm。",
        ])


def tray_hardware(mount, h):
    from .post_trial import socket_part

    item = h["tray_mount"]
    row = item["selected"]
    part = socket_part(mount.screws, "TrayScrew", row)
    top = sum(h[k+"_size_mm"][2] for k in ("shoe", "post", "arm"))
    z = top+row["grip_mm"]+mount.screws.head_height_mm
    screws = [dict(id=f"TrayBolt{i}", source="part:TrayScrew",
                   place=dict(mode="fixed", offset=[x, y, z], rotate=[180, 0, 0]))
              for i, (x, y) in enumerate(item["sites_xy_mm"], 1)]
    return part, screws


def tray_reference(original, item):
    """Cut the planned pair out of the verified unmodified transport witness."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from .learn.step_access import _cylinder

    body = original
    row = item["selected"]
    for xy in item["sites_xy_mm"]:
        for start, diameter in ((-1., clearance(item["thread"])), (row["grip_mm"], item["seat_diameter_mm"])):
            tool = _cylinder((*xy, 0.), (0., 0., 1.), diameter/2, start, item["tray_base_mm"]+1)
            cut = BRepAlgoAPI_Cut(body, tool)
            if not cut.IsDone() or cut.Shape().IsNull():
                raise ValueError("failed to reconstruct tray counterbores")
            body = cut.Shape()
    return body


def inspect_tray(raw, frames, placed, fasteners, spec, item):
    """Trace upward from each actual arm tap, checking the seat and empty-station tool path."""
    from .ir.assembly_resolve import apply
    from .learn.step_pair import _bounds
    from .learn.step_scene import _local_geometry
    from .post_screws import _wall_end, _tool_path
    from .standards import tap_drill

    req = spec.tray_mount.screws
    selected = item["selected"]
    tol = 1e-5
    rings = {}
    for key in ("StationRest", "BridgeArm"):
        rims, walls = _local_geometry(raw[key])
        rings[key] = [(apply(frames[key], p), 2*r, wall) for (p, _, r), wall in zip(rims, walls, strict=True)]
    bottom, top = _bounds(placed["BridgeArm"])
    pilot = tap_drill(req.thread)
    entries = [p for p, size, _ in rings["BridgeArm"] if abs(p[2]-top[2]) < tol and abs(size-pilot) < tol]
    sites = []
    if len(entries) != 2:
        raise ValueError("expected exactly two tapped holes for the rest")
    for entry in entries:
        _, through = _wall_end(rings, "BridgeArm", entry, pilot, -1)
        seat, grip = _wall_end(rings, "StationRest", entry, clearance(req.thread), 1)
        rim, depth = _wall_end(rings, "StationRest", seat, counterbore(req.thread)[0], 1)
        if (abs(through-(top[2]-bottom[2])) > tol or abs(grip-selected["grip_mm"]) > tol
                or abs(depth-selected["depth_mm"]) > tol or abs(grip+depth-item["tray_base_mm"]) > tol
                or depth-req.head_height_mm < req.min_head_cover_mm-tol):
            raise ValueError("incorrect tray grip, seat or arm tap length")
        withdrawal, blocked = _tool_path(req, selected, frames, placed, fasteners, seat, grip, depth, 1)
        sites.append(dict(end="tray", entry_mm=entry, seat_mm=seat, grip_mm=grip, depth_mm=depth,
                          straight_pilot_mm=through, code=selected["code"], rim_mm=rim,
                          head_below_mm=depth-req.head_height_mm, withdrawal_mm=withdrawal, blocked=blocked))
    pitch = math.dist(*entries)
    extra = {}
    if plane := spec.tray_mount.plane_clearance:
        level = _bounds(placed["StationRest"])[1][2]
        measured = []
        for site in sites:
            bolts = [name for name in fasteners if fasteners[name]["name"] == "TrayScrew"
                     and math.dist([frames[name][i][3] for i in (0, 1)], site["seat_mm"][:2]) < tol]
            bolt, = bolts
            gap = level - _bounds(placed[bolt])[1][2]
            lower = gap - req.recess_allowance_mm - plane.loss_mm
            if (not math.isfinite(lower) or lower <= plane.required_mm + tol
                    or abs(lower-selected["plane_gap_lower_mm"]) > tol):
                raise ValueError("tray head clearance differs from selected bounds")
            measured.append(dict(id=bolt, nominal_mm=gap, lower_mm=lower, required_mm=plane.required_mm))
        if len({m["id"] for m in measured}) != 2:
            raise ValueError("expected two distinct tray screws")
        extra["head_clearance"] = measured
    if fit := spec.tray_mount.fit:
        height = top[2]+item["tray_base_mm"]+item["pad_height_mm"]
        pads = [p[:2] for p, size, _ in rings["StationRest"]
                if abs(p[2]-height) < tol and abs(size-item["pad_diameter_mm"]) < tol]
        expected = [row["xy_mm"] for row in item["play"]["points"]]
        if len(pads) != 3 or any(sum(math.dist(a, b) <= tol for b in pads) != 1 for a in expected):
            raise ValueError("expected three distinct support centers on measured upper rims")
        study = MountPlay(fit=fit, quantity=item["play"].get("quantity", 1),
                          sites_xy_mm=sorted(p[:2] for p in entries), points_xy_mm=sorted(pads))
        extra["play"] = screen_play(study)
        if fit.processes:
            actual = extra["play"]["selected_process"]
            extra["process_matched"] = bool(actual and actual["code"] == selected["hole_process"]
                                            and actual["total_cost"] == selected["hole_process_cost"])
    return dict(**extra, matched=abs(pitch-item["pitch_mm"]) <= tol and all(not s["blocked"] for s in sites)
                and not extra.get("play", {}).get("issues") and extra.get("process_matched", True),
                sites=sites, pitch_mm=pitch, empty_station_only=True,
                thread_verified=False, retention_verified=False, production_release=False)
