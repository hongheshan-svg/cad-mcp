"""One horizontal receiver axis beneath each nest in an independent cell."""
import math
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from pydantic import Field, StrictInt, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .learn.tripod import Distance
from .learn.step_pair import _volume_center
from .receiver_bridge import ReceiverBridge, bridge_layout
from .row_payload import MovingSolid, _contribution
from .row_lift import ActionTime, Millis
from .slot_layout import Allowance, Length


class ReceiverBank(Strict):
    basis: Label = Field(description="同高平行 Y 轴，每站独占一轴，同一单元内按顺序移载。说明独立供料、数量和时间依据")
    resources: Literal["independent"]
    cells: StrictInt = Field(ge=2, le=6)
    reserve_ms: Millis
    receiver_budget_ms: ActionTime = Field(description="预留给承接机构的新增串行时间，试装时按实际循环复核")
    width_mm: Distance = Field(description="同高相邻轴横向最大占用全宽，含运动件和附件")
    gap_mm: Distance
    gap_loss_mm: Allowance

    def index_limit(self, pitch):
        limit = pitch*self.cells-self.reserve_ms-self.receiver_budget_ms
        if limit <= 0:
            raise ValueError("no time for indexing within the receiver cell")
        return limit


class ReceiverRating(Strict):
    basis: Label = Field(description="选定行程、水平安装方向、控制器、工作点组合及降额依据，不用系列最大载荷")
    external_force_n: Allowance | None = Field(None, description="沿 Y 加减速及制停全程可用的双向外载力下界，已扣内部消耗。附加阻力非零时必填")
    min_speed_mm_s: Allowance
    speed_mm_s: Length = Field(description="可覆盖全段的工作速度上限，已按实际行程和控制器限速")
    acceleration_mm_s2: Length
    payload_kg: Distance = Field(description="同时满足该速度与加速度范围的保守外载下界")

    @model_validator(mode="after")
    def ordered(self):
        if self.min_speed_mm_s > self.speed_mm_s:
            raise ValueError("inverted receiver speed interval")
        return self


class ReceiverCatalog(Strict):
    bridge: ReceiverBridge | None = Field(None, description="整体升降下置轴、绕板边立板、回伸接料臂和滑台底板的单站试装")
    source: Label = Field(description="厂家、目录版本、页码和安装假设。同一外廓、行程及安装方向下的不同规格")
    document: Label = Field(description="可读目录 PDF。校验文件摘要，工作点和图示尺寸仍须独立核实")
    document_sha256: Digest
    stroke_mm: Distance
    width_mm: Distance
    height_mm: Distance
    carriage_top_mm: Distance = Field(description="底座安装面到滑台顶面高度，用于估算直接装在上下承托之间时的高度差")
    length_mm: Distance = Field(description="含电机的全长，不含另留的线缆空间")
    nose_mm: Distance = Field(description="非电机端外缘至该端有效行程极限处滑台中心距离")
    cable_mm: Allowance
    motor_side: Literal["+y", "-y"]
    below_mm: Distance = Field(description="轴包络顶面距下板底面的垂直隔离距离，轴中心与承接件沿 X 对正")
    receiver: MovingSolid
    additional_upper_kg: Distance = Field(description="其余随动件质量上界，含升降、连接、紧固及线缆")
    ratings: dict[Label, ReceiverRating] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def profile(self):
        if self.carriage_top_mm > self.height_mm:
            raise ValueError("slider exceeds housing envelope")
        if self.nose_mm + self.stroke_mm >= self.length_mm:
            raise ValueError("receiver travel cannot fit its housing")
        return self


def screen_ratings(catalog, cycle, distance, mass):
    """Outward bounds for a symmetric empty move. Loaded acceleration can only decrease."""
    a, speed, span = (Fraction(str(v)) for v in (cycle.acceleration_mm_s2, cycle.speed_mm_s, abs(distance)))
    peak2 = min(speed*speed, span*a)
    # Do not round an irrational peak down across the catalogue boundary.
    delay_gain = Fraction(str(cycle.stop.forward_acceleration_mm_s2))*cycle.stop.delay_ms/1000
    results = {}
    for name, rating in catalog.ratings.items():
        issues = []
        top = Fraction(str(rating.speed_mm_s))
        if speed < Fraction(str(rating.min_speed_mm_s)):
            issues.append("minimum_command_speed")
        if speed > top:
            issues.append("command_speed")
        if peak2 > top*top:
            issues.append("speed_replan")
        elif delay_gain > top or peak2 > (top-delay_gain)**2:
            issues.append("delay_speed")
        if max(cycle.acceleration_mm_s2, cycle.stop_acceleration_mm_s2) > rating.acceleration_mm_s2:
            issues.append("acceleration")
        if mass > Decimal(str(rating.payload_kg)):
            issues.append("payload")
        margin = None
        bridge = getattr(catalog, "bridge", None)
        if bridge and (study := bridge.moments) and study.drag_n:
            # Payload ratings do not establish capacity against a cable or process force.
            a = max(cycle.acceleration_mm_s2, cycle.stop_acceleration_mm_s2)
            required = (mass*Decimal(str(a))/1000+Decimal(str(study.drag_n)))*Decimal(str(study.factor))
            if rating.external_force_n is None:
                issues.append("external_force_unverified")
            else:
                margin = float(Decimal(str(rating.external_force_n))-required)
                if margin < 0:
                    issues.append("external_force")
        results[name] = dict(issues=issues, external_force_margin_n=margin, payload_margin_kg=float(Decimal(str(rating.payload_kg))-mass))
    return dict(peak_mm_s=math.sqrt(peak2), delayed_peak_upper_mm_s=math.sqrt(peak2)+float(delay_gain),
                candidates=results, eligible=[k for k, row in results.items() if not row["issues"]])


def bank_envelope(request, trial, report, base, load, rows, option, bounds):
    """Reserve centered stroke and explicit cable clearance beneath the lowest plate."""
    cfg, cycle, bank = trial.parallel.catalog, trial.pick.cycle, request.board.receiver_bank
    travel = option["park_offset_y_mm"]
    drive = report["drive"]
    handoff = drive["traverse"]["transfer"]["handoff"]
    rest = base["sources"]["Rest"]
    from .learn.step_pair import _bounds

    tray_body = load(rest)
    volume, _ = _volume_center(tray_body)
    low, high = _bounds(tray_body)
    # Both rests use the same solid, upright and vertically aligned. The
    # unloaded insertion is lower than the support pose by the undertravel.
    opening = min(row["pick_path"]["drop_mm"]-row["pick_path"]["undertravel_mm"]
                  for row in rows) - (high[2]-low[2])
    direct = dict(opening_mm=opening, height_margin_mm=opening-cfg.carriage_top_mm,
                  interference_verified=False, installation_verified=False)
    tray = _contribution(cfg.receiver, rest["step_sha256"], volume)
    products = drive["payload"]["products"]
    masses = {}
    for i, key in enumerate(trial.occupancy, 1):
        item = products[key]
        observed = rows[i-1]["pick_sweep"].get("pressure", {}).get("upper", {}).get("inputs", {}).get("source")
        if observed and observed["sha256"] != item["sha256"]:
            raise ValueError("receiver workpiece differs from the pressure study")
        masses[key] = max(item["upper_kg"], observed["upper_kg"] if observed else 0.)
    mass = sum(Decimal(str(v)) for v in (max(masses.values()), tray["upper_kg"], cfg.additional_upper_kg))
    checks = screen_ratings(cfg, cycle, travel, mass)
    issues = []
    for name, candidate in checks["candidates"].items():
        limits = cfg.ratings[name]
        if not set(candidate["issues"]) & {"speed_replan", "command_speed", "delay_speed"}:
            continue
        # Counterfactual only. The lower-speed profile needs its own path,
        # drive, stroke, duty and native checks before it can be used.
        from .receiver_cycle import screen_cycle

        guard = Fraction(str(cycle.stop.forward_acceleration_mm_s2))*cycle.stop.delay_ms/1000
        cap = math.floor(Fraction(str(limits.speed_mm_s))-guard)
        if cap <= 0 or cap < limits.min_speed_mm_s:
            continue
        slower = cycle.model_copy(update={"speed_mm_s": cap})
        times = [screen_cycle(slower, row["pick_path"]["schedule"], row["pick_sweep"]["stability"],
                              travel, trial.pick.serial_allowance_ms) for row in rows]
        extra = max(t["extra_ms"] for t in times)
        conflicts = {issue for t in times for issue in t["issues"]}
        conflicts.update(set(candidate["issues"]) & {"external_force", "external_force_unverified"})
        if extra > bank.receiver_budget_ms:
            conflicts.add("receiver_allocation")
        candidate["retiming"] = dict(speed_mm_s=cap, extra_ms=extra, slack_ms=min(t["slack_ms"] for t in times),
                                      issues=sorted(conflicts), requires_replan=True)
    if not checks["eligible"]:
        issues.append("no_receiver_rating")
    if cfg.width_mm > bank.width_mm:
        issues.append("receiver_width")
    times = [row["pick_sweep"]["candidates"][0]["cycle"] for row in rows]
    if max(t["extra_ms"] for t in times) > bank.receiver_budget_ms:
        issues.append("receiver_allocation")
    room = (Decimal(str(cfg.stroke_mm))-Decimal(str(abs(travel))))/2 - Decimal(str(cycle.end_allowance_mm))
    slack = {}
    for leg in ("insert", "withdraw"):
        available = room - max(Decimal(str(t["stop"][leg]["overrun_mm"])) for t in times)
        if available < 0:
            issues.append(leg+"_end")
        slack[leg] = float(available)
    # Local +Y goes from the free end towards the motor. Offset the axis so
    # the commanded endpoints are symmetric about the centre of its stroke.
    direction = 1 if cfg.motor_side == "+y" else -1
    bridge = None
    if cfg.bridge:
        bridge = bridge_layout(cfg, bank, report, rows, travel, high[2]-low[2], times)
        issues.extend(bridge["issues"])
    shift = bridge.get("slide_offset_y_mm", 0.) if bridge else 0.
    nose = travel/2+shift-direction*(cfg.nose_mm+cfg.stroke_mm/2)
    far = nose+direction*(cfg.length_mm+cfg.cable_mm)
    xs = handoff["station_x_mm"]
    drop = bridge.get("applied_below_mm", cfg.below_mm) if bridge else cfg.below_mm
    top = handoff["stack_base_z_mm"]-drop
    lower = [min(xs)-bank.width_mm/2, min(nose, far), top-cfg.height_mm]
    upper = [max(xs)+bank.width_mm/2, max(nose, far), top]
    if bridge:
        lower[2] -= trial.pick.undertravel_mm
        if not bridge["issues"]:
            from .receiver_bridge import bridge_sweep

            bridge_sweep(cfg.bridge, bridge, rows, load, travel, lower, upper)
            if cfg.bridge.moments:
                from .receiver_moments import screen_receiver_moments

                moments = screen_receiver_moments(cfg, bridge, trial, rows, load, masses, tray,
                                                  request.board.drive.moments.gravity_m_s2)
                bridge["moments"] = moments
                bridge["issues"].extend(moments["issues"])
                rejected = list(moments["issues"])
                if cfg.bridge.post_screws and cfg.bridge.post_screws.preload:
                    from .post_preload import joint_envelopes
                    from .post_screws import select_post_screws

                    envelope = joint_envelopes(cfg.bridge, bridge, cycle, request.board.drive.moments.gravity_m_s2)
                    bridge["post_loads"] = envelope
                    pair = select_post_screws(cfg.bridge, bridge, len(rows)*bank.cells, envelope=envelope)
                    if cfg.bridge.tray_mount and pair["selected"]:
                        from .tray_mount import plan_mount

                        tray_part, = [j["part"] for j in report["jobs"] if j["part"]["name"] == "StationRest"]
                        mount, combined = plan_mount(cfg.bridge, bridge, tray_part, len(rows)*bank.cells, envelope)
                        bridge["tray_mount"] = mount
                        if combined:
                            pair = combined
                        else:
                            pair["selected"] = None
                            pair["issues"].extend(mount["issues"])
                    bridge["post_screws"] = pair
                    bridge["issues"].extend(pair["issues"])
                    rejected.extend(pair["issues"])
                if cfg.bridge.flexure:
                    from .arm_flexure import screen_arm

                    flex = screen_arm(cfg.bridge, bridge, request.board.product_row.rest.passage_mm, cycle,
                                      request.board.drive.moments.gravity_m_s2)
                    bridge["flexure"] = flex
                    bridge["issues"].extend(flex["issues"])
                    rejected.extend(flex["issues"])
                if rejected:
                    for candidate in checks["candidates"].values():
                        candidate["issues"].extend(rejected)
                        if "retiming" in candidate:
                            candidate["retiming"]["issues"].extend(rejected)
                    checks["eligible"] = []
            issues.extend(bridge["issues"])
        if bridge.get("post_screws", {}).get("issues"):
            checks["eligible"] = []
    if top > bounds[0][2]-rows[0]["pick_path"]["gap_mm"]:
        issues.append("underframe_clearance")
    option["receiver_bank"] = dict(**checks, issues=issues, tray=tray, product_upper_kg=masses,
        direct_mount=direct,
        external_upper_kg=float(mass), centered_end_slack_mm=slack, bounds_mm=[lower, upper],
        verified_installation=False, moments_verified=False, purchase_authorized=False)
    if bridge:
        option["receiver_bank"]["bridge"] = bridge
    return ([min(a,b) for a,b in zip(lower,bounds[0],strict=True)],
            [max(a,b) for a,b in zip(upper,bounds[1],strict=True)])
