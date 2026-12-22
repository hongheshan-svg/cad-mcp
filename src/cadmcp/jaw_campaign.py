"""Compare whole parallel-jaw sets on the same production schedule."""
import base64
from collections import Counter
from copy import deepcopy
from typing import Annotated

from pydantic import Field, StrictBool, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_grip_trial import JawTrialLoads, summarize_trials
from .jaw_release import CarrierRelease, review_release
from .jaw_transfer import TrialRoute, contact_trials, summarize_routes
from .selection_order import Priorities, shortlist
from .top_pickup import TopTrial

Count = Annotated[int, Field(strict=True, ge=0, le=10**9)]


class SetOffer(Strict):
    basis: Label = Field(description="整套方案的风险、制造安装难度、每副报价和换型工时依据，覆盖允许的凸台宽度范围")
    pair_cost_minor: dict[Label, Count | None] = Field(min_length=1, max_length=8,
        description="键为各副夹指零件图号，值为两只同件的总价。各方案币种和范围一致")
    residual_risk: Count
    change_minutes: Count | None
    manufacturing: Count | None
    installation: Count | None


class JawCampaign(Strict):
    basis: Label = Field(description="同一评估期、工位配置、成本范围与单位。各工位独立备齐所需夹指，不跨工位借用")
    batches: dict[Label, list[Label]] = Field(min_length=1, max_length=32,
        description="各工位按时间顺序列产品键，每项一个批次。首装计入每副价格，后续换指计停机")
    downtime_minor_per_minute: Count | None
    offers: dict[Label, SetOffer] = Field(min_length=1, max_length=256)
    export_step: StrictBool = False
    grip: JawTrialLoads | None = Field(None, description="仅对唯一优先试装组合生成带件 STEP 与验证目标，不生成作业或选型结论")

    routes: dict[Label, TrialRoute] | None = Field(None, min_length=1, max_length=8,
        description="产品键到带件固定姿态平移路径。仅检查登记的障碍和随动件，缺项列为未评估，不发作业")

    release: CarrierRelease | None = None
    top_pickup: dict[Label, TopTrial] | None = Field(None, min_length=1, max_length=4,
        description="沿气爪 +X 从上方吸取的替代试板。对照同次侧夹放件、载荷和失源工况，按产品键登记")

    @model_validator(mode="after")
    def distinct(self):
        if any(not 1 <= len(seq) <= 256 for seq in self.batches.values()):
            raise ValueError("expected 1 to 256 batches per station")
        if len({k.casefold() for k in self.batches}) != len(self.batches):
            raise ValueError("ambiguous station name")
        covers = {frozenset(v.pair_cost_minor) for v in self.offers.values()}
        if len(covers) != len(self.offers):
            raise ValueError("duplicate offer for the same group of drawings")
        return self

    def validate_scope(self, parts, products):
        if self.release:
            self.release.bind(self.routes, products)
        if self.grip:
            self.grip.bind(products)
        if self.top_pickup:
            if not self.release or not self.grip or not self.top_pickup.keys() <= products.keys():
                raise ValueError("require release and grip studies for each top pickup alternative")
            numbers = {k.casefold() for k in parts}
            for key, plate in self.top_pickup.items():
                if plate.part_no.casefold() in numbers:
                    raise ValueError("use distinct trial plate numbers")
                numbers.add(plate.part_no.casefold())
                if feed := plate.feed_turn:
                    route = self.routes[key]
                    receiver = route.obstacles.get(feed.receiver)
                    if (not route.destination or not receiver or receiver.bodies != 1
                            or feed.receiver == self.release.carrier or route.error_mm < plate.position_error_mm):
                        raise ValueError("require a registered feed, separate receiver and enough route error allowance")
                if self.grip.products[key].vertical_axis != "X" or plate.position_error_mm < products[key].error_mm:
                    raise ValueError("require a vertical X axis and cover product registration error")
        for key, route in (self.routes or {}).items():
            if key not in products or route.error_mm < products[key].error_mm:
                raise ValueError("route must cover the registered product and its pickup error")
        if set().union(*self.batches.values()) != set(products):
            raise ValueError("use all and only registered products in the schedule")
        for offer in self.offers.values():
            if not offer.pair_cost_minor.keys() <= parts.keys():
                raise ValueError("offer refers to an unknown jaw part number")
            covered = [key for no in offer.pair_cost_minor for key in parts[no]]
            if sorted(covered) != sorted(products):
                raise ValueError("each offer must cover each product exactly once")


def _cost(study, offer, groups):
    assignment = {product: no for no in offer.pair_cost_minor for product in groups[no]["products"]}
    counts, stations = Counter(), {}
    changes = 0
    for station, seq in study.batches.items():
        order = [assignment[k] for k in seq]
        kits = sorted(set(order))
        counts.update(kits)
        swaps = sum(a != b for a, b in zip(order, order[1:]))
        stations[station] = dict(parts=kits, changes=swaps)
        changes += swaps
    price = offer.pair_cost_minor
    purchase = None if None in price.values() else sum(n*price[k] for k, n in counts.items())
    minutes = 0 if not changes else (None if offer.change_minutes is None else changes*offer.change_minutes)
    rate = study.downtime_minor_per_minute
    downtime = 0 if minutes == 0 else (None if rate is None or minutes is None else minutes*rate)
    total = None if purchase is None or downtime is None else purchase+downtime
    return dict(stations=stations, pair_counts=dict(counts), changes=changes, change_minutes=minutes,
                pairs_cost_minor=purchase, downtime_minor=downtime, total_cost_minor=total)


def assess(study, groups, covers):
    available = {frozenset(c) for c in covers}
    scores, offers = {}, {}
    for name, offer in study.offers.items():
        key = frozenset(offer.pair_cost_minor)
        if key not in available:
            offers[name] = dict(status="geometry_held", blocked=sorted(
                k for k in key if groups[k]["status"] != "trial_candidate"))
            continue
        available.remove(key)
        cost = _cost(study, offer, groups)
        offers[name] = dict(status="costed" if cost["total_cost_minor"] is not None else "incomplete", **cost)
        scores[name] = Priorities(offer.residual_risk, cost["total_cost_minor"],
                                  offer.manufacturing, offer.installation)
    order = shortlist(scores, cost_field="total_cost_minor")
    missing = sorted(sorted(k) for k in available)
    if missing:
        order.update(preferred=[], status="unrated_partitions", comparisons=[])

    return dict(offers=offers, missing=missing, selection=order, jobs=[], proofs={},
                scope="trial_only", purchase_authorized=False, motion_authorized=False, production_release=False)


def _remount(spec, finger, solids, products):
    """Use the assembly placements and re-imported solid, not the sizing blank."""
    from .ir.assembly_resolve import matmul, rotate_xyz, translate
    from .jaw_fit import JawFit, _audit, _interface
    from .jaw_pickup import check_pickup, size_pickup
    from .learn.step_pair import _mounted

    req = JawFit.model_validate(spec["request"])
    trial = spec["trial"]
    components = trial["assembly"]["components"]
    if [c["id"] for c in components] != ["Drive", "Minus", "Plus"]:
        raise ValueError("expected the drive and both finger instances")
    fingers, matrices = [], {}
    for component in components:
        pose = component["place"]
        if pose["mode"] != "fixed" or pose["to"] != "ASM.CS_Origin" or pose["align"] != "CS_Origin":
            raise ValueError("expected fixed jaw placements in the drive frame")
        if component["id"] == "Drive":
            if any(pose["offset"]) or any(pose["rotate"]):
                raise ValueError("expected the gripper at the assembly origin")
            continue
        if component["source"] != "part:"+trial["part"]["name"]:
            raise ValueError("wrong part reference in the trial assembly")
        matrix = matmul(translate(*pose["offset"]), rotate_xyz(*pose["rotate"]))
        matrices[component["id"]] = matrix
        fingers.append(_mounted(finger, matrix[:3]))
    seats, tip = _interface(solids, req.mouth_mm)
    fit = _audit(req, solids, seats, fingers)
    if not fit["seated"]:
        raise ValueError("reopened finger does not fit the registered drive")
    items = {k: products[k] for k in req.pickup.products}
    measured = dict(parameters=trial["part"]["parameters"], issues=[], slider_tip_x_mm=tip,
                    pickup=size_pickup(req, tip, items, center=seats[0][2][0][2]))
    check_pickup(req, measured, solids, seats, fingers, items)
    if measured["issues"]:
        raise ValueError("reopened fingers failed travel or pickup checks")
    return dict(fit=fit, drive_from_finger_mm=matrices, pickup=measured["pickup"],
                native_verified=False, motion_authorized=False)


def prepare_trials(study, report, solids, products, *, load_scene=None, load_proxy=None):
    from .jaw_fit import _expected_finger
    from .learn.jaw_trial import export_jaw
    from .learn.step_pair import _read
    from .learn.step_sections import _compare_solid

    groups = {g["part_no"]: g for g in report["groups"]}
    out = assess(study, groups, report["partitions"])
    # Identical specifications are a reuse lead. They cannot prove that an
    # installed pair can be swapped or reused without process approval.
    matches = []
    for no, item in report["trials"].items():
        part = {k: v for k, v in item["trial"]["part"].items() if k != "part_no"}
        for ref, numbers in matches:
            if ref == part:
                numbers.append(no)
                break
        else:
            matches.append((part, [no]))
    out["same_part_specs"] = [numbers for _, numbers in matches if len(numbers) > 1]
    choices = out["selection"]["preferred"]
    if len(choices) != 1:
        return out
    counts = out["offers"][choices[0]]["pair_counts"]
    jobs, targets, transfers, heads = [], {}, {}, {}
    for i, no in enumerate(sorted(counts), 1):
        trial = report["trials"][no]["trial"]
        raw, proof = export_jaw(trial)
        saved = _read(raw)
        check = _compare_solid(_expected_finger(groups[no]["parameters"]), saved)
        if not proof["passed"] or not check["matched"]:
            raise ValueError("reopened jaw differs from the required contact geometry")
        proof.update(independent_layout=check, pair_count=counts[no], quantity=2*counts[no],
                     remount=_remount(report["trials"][no], saved, solids, products))
        if study.export_step:
            proof["step_base64"] = base64.b64encode(raw).decode("ascii")
        if study.grip or study.routes:
            loads, paths = contact_trials(study, report["trials"][no], saved, solids, products,
                                          proof["remount"], groups[no], load_scene, heads)
            targets.update(loads)
            transfers.update(paths)
            out["proofs"][no] = proof
            continue
        job = deepcopy({field: trial[field] for field in ("part", "drawing")})
        # Family trials all use StepJaw. Keep the original isolated assembly
        # references intact and issue distinct model names for the part queue.
        model = f"StepJaw_{i:02d}"
        job["part"]["name"] = job["drawing"]["model"] = model
        job["drawing"]["title_block"]["Quantity"] = str(proof["quantity"])
        out["proofs"][no] = dict(proof, model=model)
        jobs.append(job)
    if study.grip:
        out["grip"] = summarize_trials(study, targets)
    if study.routes:
        out["transfer"] = summarize_routes(study, transfers)
    if study.release:
        out["release"] = review_release(study, heads, load_scene, load_proxy=load_proxy)
    if study.grip or study.routes:
        out["trial_offer"] = choices[0]
        status = "route_review_required" if study.routes else "load_review_required"
        out["selection"].update(status=status, preferred=[])
    out["jobs"] = jobs
    return out
