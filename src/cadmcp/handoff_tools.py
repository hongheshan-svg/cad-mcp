"""Screen paired space gauges at stationary maintenance poses of a re-based handoff."""
import math

from pydantic import Field, model_validator

from .counterhold import screen_pair
from .drawing_delivery import Label
from .ir.assembly_resolve import invert_rigid, matmul, translate
from .ir.common import Strict
from .learn.group_withdrawal import GroupWithdrawal
from .learn.step_pair import _bounds, _mounted
from .locknut_access import EPS, LocknutAccess, PairedTrial, _pose, screen_access
from .nut_turn import turn_envelope
from .slot_layout import Position


class MountTrial(Strict):
    basis: Label
    carry_paths: list[Label] = Field(default_factory=list, max_length=12,
                                      description="除气缸和接头外，需整件随组移动的周边实例路径")
    offsets_mm: list[tuple[Position, Position, Position]] = Field(
        min_length=1, max_length=8, description="接头局部坐标下从安装位直抽的独立候选位移，非连续步骤")

    @model_validator(mode="after")
    def check(self):
        if len(self.carry_paths) != len(set(self.carry_paths)):
            raise ValueError("duplicate additional member")
        if len(set(self.offsets_mm)) != len(self.offsets_mm) or any(math.hypot(*d) <= EPS for d in self.offsets_mm):
            raise ValueError("require distinct, nonzero withdrawal vectors")
        return self


class BenchPose(Strict):
    group: Label | None = Field(default=None, description="留空为气缸与接头，指定 withdrawals 组名则加入该组全部随件")
    rod_deg: float = Field(ge=0, lt=360)
    nut_deg: float = Field(ge=0, lt=360)
    loose: bool = False


class HandoffTools(Strict):
    gauges: LocknutAccess
    stage_ends: list[Label] = Field(default_factory=list, max_length=4,
                                    description="始终复核取料起点。可追加指定阶段终点，不代表随动操作")
    compare_preassembly: bool = Field(default=False, description="另试完整气缸和浮动接头在台外预装，不能代替整机复核")
    withdrawals: dict[Label, MountTrial] = Field(default_factory=dict, max_length=4)
    export_pose: BenchPose | None = Field(default=None, description="可选。回读一份台外双检具试装 STEP 并返回 Base64")

    @model_validator(mode="after")
    def check(self):
        q, h = self.gauges, self.gauges.counterhold
        if not h or any(a.saved or a.low or a.high for a in (q, h)):
            raise ValueError("supply two nominal gauges without saved files or unrelated readbacks")
        if h.turn and h.turn.backoff_deg > q.swing_deg:
            raise ValueError("backoff exceeds screened swing")
        if self.withdrawals and not self.compare_preassembly:
            raise ValueError("withdrawal variants require preassembly comparison")
        if pose := self.export_pose:
            if not self.compare_preassembly or (pose.group is not None and pose.group not in self.withdrawals):
                raise ValueError("select a declared bench group")
            if pose.loose and not h.turn:
                raise ValueError("a loose pose requires a backoff hypothesis")
        if len(set(self.stage_ends)) != len(self.stage_ends):
            raise ValueError("duplicate stage end")
        return self


def _backoff(request, setting):
    """During loosening the locknut moves towards the cylinder, leaving joint engagement fixed."""
    pitch = setting["geometry"]["pitch_mm"]
    travel = pitch*request.backoff_deg/360
    cases = {}
    for name, row in setting["cases"].items():
        nut = row["interfaces"]["nut"]
        a, b = nut["interval_mm"]
        tip, root = row["external_from_tip_mm"]
        # Overlap clipped at zero has its minimum at an extreme relative translation.
        spans = [max(0., min(b, x+travel-tip)-max(a, x+travel-root)) for x in row["projection_range_mm"]]
        lower = min(nut["lower_mm"], *spans)
        cases[name] = dict(nut_lower_mm=lower, nut_margin_mm=lower-nut["minimum_mm"],
                           loose_endpoint_lengths_mm=spans, seated_case_met=row["current_meets_case"])
    return dict(basis=request.basis, hand=request.hand, starts=1, pitch_mm=pitch, axial_backoff_mm=travel,
                delta_angle_deg=(-1 if request.hand == "right" else 1)*request.backoff_deg, cases=cases,
                engagement_margin=bool(cases) and all(r["seated_case_met"] and r["nut_margin_mm"] > EPS
                                                      for r in cases.values()))


def _grip_gap(separation, angle, reach, radius, other, opening):
    """Signed sphere clearance to the three rectangular portions of a seated U gauge."""
    x = reach*math.cos(math.radians(angle))
    y = abs(reach*math.sin(math.radians(angle)))
    z_gap = max(0., separation-other.thickness_mm/2)
    # Symmetry allows dropping the jaw farther from the grip.
    side = max(0., y-other.width_mm/2)
    jaw = math.hypot(max(0., -other.nose_mm-x, x-other.throat_mm), max(side, opening/2-y), z_gap)
    handle = math.hypot(max(0., other.throat_mm-x, x+other.nose_mm-other.length_mm), side, z_gap)
    return min(jaw, handle)-radius


def _check_pose(q, scene, nut, diameter, backoff, assembly):
    access = screen_access(q, nut, (0., 0.), scene)
    counter = screen_pair(q, access, nut, scene, diameter)
    candidates = []
    holder = q.counterhold
    separation = abs(access["axis_mm"][0]-counter["axis_mm"][0])
    for row in counter["pairs"]:
        angle = row["rod_deg"]-row["nut_deg"]
        row["seated_sphere_gaps_mm"] = dict(
            rod_grip_to_nut_tool=_grip_gap(separation, angle, holder.rod_grip_mm, holder.grip_radius_mm,
                                           q, access["opening_mm"]),
            nut_grip_to_rod_tool=_grip_gap(separation, angle, holder.nut_grip_mm, holder.grip_radius_mm,
                                           holder, counter["opening_mm"]))
        if not row["clearance_proven"]:
            continue
        pose = PairedTrial(rod_deg=row["rod_deg"], nut_deg=row["nut_deg"])
        if backoff:
            turn = turn_envelope(q, access, counter, pose, scene, nut, backoff)
            row["turn"] = turn
            if not turn["clearance_proven"]:
                continue
        candidates.append(dict(rod_deg=pose.rod_deg, nut_deg=pose.nut_deg,
                               rod_pose_mm=matmul(assembly, _pose(q.counterhold, counter["axis_mm"], pose.rod_deg)),
                               nut_pose_mm=matmul(assembly, _pose(q, access["axis_mm"], pose.nut_deg))))
    return dict(assembly_from_seat_mm=assembly, nut=access, rod=counter, spatial_candidates=candidates)


def _withdrawals(requests, bodies, inventory, outside, base):
    scene = GroupWithdrawal(bodies, inventory)
    by_path = {}
    n = len(bodies)-len(outside)
    for key, row in inventory.items():
        if row["index"] >= n and key not in base:
            path = outside[row["index"]-n][0]["path"]
            by_path.setdefault(path, []).append(key)
    variants = {}
    for name, trial in requests.items():
        if not set(trial.carry_paths) <= by_path.keys():
            raise ValueError("carry only additional surrounding instances")
        members = base+[k for path in trial.carry_paths for k in by_path[path]]
        variants[name] = dict(basis=trial.basis, members=members, carry_paths=trial.carry_paths,
                              legs=[scene.screen(members, d) for d in trial.offsets_mm],
                              internal_connections_verified=False, mounting_route_verified=False)
    return variants


def screen_handoff_tools(cfg, coupling, solids, outside, path, housing, setup):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    tools = cfg.tool_access
    if not set(tools.stage_ends) <= path.keys():
        raise ValueError("unknown tool access stage")
    binding = coupling["binding"]
    setting = coupling["midpoint"] or coupling
    g = setting["geometry"]
    q = tools.gauges
    backoff = _backoff(q.counterhold.turn, setting) if q.counterhold.turn else None
    frame = binding["assembly_from_seat_mm"]
    local = invert_rigid(frame)
    n = len(solids)-len(outside)
    keys = {(r["path"], r["body_index"]): n+i for i, (r, _) in enumerate(outside)}
    cylinder = cfg.coupling.cylinder_path
    labels = {keys[cylinder, binding["rod_body_index"]]: "Rod",
              keys[cylinder, binding["nut_body_index"]]: "Nut", keys[cfg.coupling.joint_path, 0]: "Bridge"}
    inventory = {}
    bodies = []
    for i, shape in enumerate(solids):
        key = labels.get(i, f"member{i}")
        proxy = shape is None
        if proxy:
            if i < n or i in labels:
                raise ValueError("require real rod, nut, joint and local solids")
            lo, hi = outside[i-n][1]
            if any(b-a <= EPS for a, b in zip(lo, hi)):
                raise ValueError("degenerate tool obstacle bounds")
            shape = BRepPrimAPI_MakeBox(gp_Pnt(*lo), gp_Pnt(*hi)).Shape()
        inventory[key] = dict(index=i, proxy=proxy)
        bodies.append((key, shape))
    poses = []
    bench = None
    common = None
    issues = []
    if any(r["proxy"] for r in inventory.values()):
        issues.append("tool_obstacle_proxies")
    if backoff and not backoff["engagement_margin"]:
        issues.append("backoff_engagement_unverified")
    for stage in [None, *tools.stage_ends]:
        offsets = path[stage] if stage is not None else [(0., 0., 0.)]*n
        head = offsets[housing]
        moves = [*offsets, *((0., 0., 0.) if r["role"] == "frame" else head for r, _ in outside)]
        scene = {}
        for (key, shape), move in zip(bodies, moves, strict=True):
            delta = translate(*(a-b for a, b in zip(move, head)))
            scene[key] = _mounted(shape, matmul(local, delta)[:3], copy=False)
        nut = scene.pop("Nut")
        if max(abs(_bounds(nut)[1][0]), abs(_bounds(scene["Bridge"])[0][0]),
               abs(_bounds(scene["Rod"])[1][0]-g["projection_mm"])) > EPS:
            raise ValueError("tool scene differs from the measured coupling")
        world = matmul(translate(*setup), matmul(translate(*head), frame))
        report = _check_pose(q, scene, nut, g["rod_diameter_mm"], backoff, world)
        poses.append(dict(stage_end=stage, **report))
        if stage is None and tools.compare_preassembly:
            members = [bodies[i+n][0] for i, (r, _) in enumerate(outside)
                       if r["path"] in (cylinder, cfg.coupling.joint_path)]
            if any(inventory[k]["proxy"] for k in members):
                raise ValueError("the entire preassembly requires verified solids")
            subset = {k: scene[k] for k in members if k != "Nut"}
            bench = dict(scope="isolated_cylinder_and_joint_at_pickup_extension", members=members,
                         fixture_verified=False, mounting_route_verified=False, production_release=False,
                         **_check_pose(q, subset, nut, g["rod_diameter_mm"], backoff, world))
            if tools.withdrawals:
                bench["withdrawals"] = _withdrawals(tools.withdrawals, dict(scene, Nut=nut), inventory,
                                                    outside, members)
                for trial in bench["withdrawals"].values():
                    if not trial["carry_paths"]:
                        trial["tool_check"] = "same_as_preassembly"
                        continue
                    if any(inventory[k]["proxy"] for k in trial["members"]):
                        trial["tool_check"] = "needs_exports"
                        continue
                    # A trapped mounting plate may already need to be in place
                    # when the nut is locked. Recheck with every carried body.
                    carried = {k: scene[k] for k in trial["members"] if k != "Nut"}
                    trial["tool_check"] = "with_carried_members"
                    trial["bench_tools"] = _check_pose(q, carried, nut, g["rod_diameter_mm"], backoff, world)
                issues.append("preassembly_mounting_route_unverified")
            if pose := tools.export_pose:
                from .learn.bench_export import export_bench

                chosen, members_for_step = bench, members
                if pose.group is not None:
                    trial = bench["withdrawals"][pose.group]
                    if trial["tool_check"] == "needs_exports":
                        raise ValueError("bench STEP requires real solids for every carried member")
                    chosen = trial.get("bench_tools", bench)
                    members_for_step = trial["members"]
                shapes = {k: nut if k == "Nut" else scene[k] for k in members_for_step}
                bench["export"] = export_bench(q, pose, chosen, shapes, backoff)
        pairs = {(r["rod_deg"], r["nut_deg"]) for r in report["spatial_candidates"]}
        common = pairs if common is None else common & pairs
    if not common:
        issues.append("no_common_tool_direction")
    return dict(status="hold", scope="stationary_poses_only", issues=issues, inventory=inventory, poses=poses,
                gauges=q.model_dump(mode="json"), backoff=backoff, preassembly=bench,
                common_spatial_pairs=[dict(rod_deg=a, nut_deg=b) for a, b in sorted(common)],
                actual_wrench_profile_verified=False, thread_verified=False, human_access_verified=False,
                torque_verified=False, motion_authorized=False, purchase_authorized=False, production_release=False)
