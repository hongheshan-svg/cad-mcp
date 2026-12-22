"""Screen staggered starts on independent copies of a complete occupied row."""
from copy import deepcopy
import math

from .handoff_pick import evaluate_pick, pick_witness, release_frames, same_pick_route
from .handoff_sweep import _placed, closest_index
from .handoff_trial import plan_handoff
from .ir import AssemblySpec, DrawingSpec
from .learn.step_pair import _bounds


def _common_stops(stations):
    """Take the longest of the per-station compact exits on each side.

    Each local set already includes its shortest allowed grid point beyond
    the envelope, if shorter than a supplied offset. A longer common stop
    still needs its own collision, drive, stroke and timing checks.
    """
    for sign in (1, -1):
        choices = [[sign*c["park_offset_y_mm"] for c in s["candidates"]
                    if sign*c["park_offset_y_mm"] > 0 and "insufficient_exit" not in c["issues"]]
                   for s in stations]
        if choices and all(choices):
            yield sign*max(min(distances) for distances in choices)


def _common_routes(stations, limit, reserve):
    # Only these two time inequalities scale with the number of independent
    # cells. Stroke, stability, local time windows and geometry cannot change.
    delays = {"receiver_handler", "receiver_nest"}
    common = None
    for station in stations:
        offsets = {v["park_offset_y_mm"] for v in station["candidates"]
                   if "cycle" in v and not set(v["issues"])-delays}
        common = offsets if common is None else common & offsets
    options = []
    for offset in sorted(common or (), key=lambda v: (abs(v), v)):
        times = [next(c["cycle"] for c in s["candidates"] if c["park_offset_y_mm"] == offset)
                 for s in stations]
        required = max(t["pitch_required_ms"] for t in times)
        cells = (required+reserve+limit-1)//limit
        options.append(dict(park_offset_y_mm=offset, required_ms=required, minimum_cells=cells,
                            per_station_ms=[v["pitch_required_ms"] for v in times],
                            handler_bound_ms=max(v["handler_ms"] for v in times),
                            nest_bound_ms=max(v["nest_ms"] for v in times)))
    return sorted(options, key=lambda v: (v["minimum_cells"], v["required_ms"], abs(v["park_offset_y_mm"])))


def _stop_moves(row, leg):
    sweep = row["pick_sweep"]
    stages = sweep["candidates"][sweep["selected"]]["stages"]
    return stages.get(leg+"_stop", {}).get("travels_mm", {})


def _bounds_for_row(stations, load):
    # Fixed orientation on each straight leg. Extremes occur at endpoints.
    # Released covers open fingers at the raised level, including both
    # endpoints of each horizontal index (all stations are visited).
    lo, hi = [math.inf]*3, [-math.inf]*3

    def include(shape, dz=0., dy=0.):
        low, high = _bounds(shape)
        for i in range(3):
            delta = (0., dy, dz)[i]
            lo[i] = min(lo[i], low[i]+delta)
            hi[i] = max(hi[i], high[i]+delta)

    for row in stations:
        for phase in ("open", "landing", "raised", "released", "withdrawn"):
            head, base = _placed(row, phase, load)
            for shape in (*head.values(), *base.values()):
                include(shape)
            if "Receiver" in base:
                include(base["Receiver"], -row["pick_path"]["undertravel_mm"])
            if phase in ("released", "withdrawn"):
                inserted = phase == "released"
                for key, dy in _stop_moves(row, "insert" if inserted else "withdraw").items():
                    include(base[key], -row["pick_path"]["undertravel_mm"] if inserted else 0., dy)
    return lo, hi


def _layout(cfg, limits, cells, count, *, motion_gap_mm=0.):
    lo, hi = limits
    size = [b-a for a, b in zip(lo, hi, strict=True)]
    if not all(math.isfinite(x) and x > 0 for x in size):
        raise ValueError("invalid swept dimensions")
    # Keep a small allowance for two native placement comparisons at 1e-5 mm.
    step = cfg.pitch_step_mm
    required_gap = max(cfg.gap_mm, motion_gap_mm)
    if step < .001:
        raise ValueError("cell pitch step must be at least .001 mm")
    pitch = math.ceil((size[0]+required_gap+.001)/step)*step
    size[0] += (cells-1)*pitch
    issues = ["envelope_"+axis for axis, width, available in zip("xyz", size, cfg.envelope_mm, strict=True)
              if width+.001 > available]
    if cells > cfg.max_cells:
        issues.append("cell_limit")
    if cells*count > 128:
        issues.append("instance_limit")
    return dict(issues=issues, cell_bounds_mm=limits, pitch_x_mm=pitch, gap_mm=pitch-(hi[0]-lo[0]),
                required_xyz_mm=size, occurrences=cells*count)


def _fit_section(request, trial, report, base, load, rows, option, bounds, cells, count, gap):
    from .receiver_bank import bank_envelope

    cfg = trial.parallel
    if not request.board.receiver_bank:
        option.update(_layout(cfg, bounds, cells, count, motion_gap_mm=gap))
        return
    bridge = cfg.catalog.bridge
    study = bridge.flexure if bridge else None
    candidates = [bridge]
    if study:
        for width, thick in study.alternatives_mm:
            if (width, thick) != (bridge.arm_width_mm, bridge.arm_thickness_mm):
                candidates.append(bridge.model_copy(update={"arm_width_mm": width, "arm_thickness_mm": thick}))

    def evaluate(candidate):
        catalog = cfg.catalog.model_copy(update={"bridge": candidate})
        current = trial.model_copy(update={"parallel": cfg.model_copy(update={"catalog": catalog})})
        attempt = {"park_offset_y_mm": option["park_offset_y_mm"]}
        box = bank_envelope(request, current, report, base, load, rows, attempt, bounds)
        attempt.update(_layout(cfg, box, cells, count, motion_gap_mm=gap))
        bank = attempt["receiver_bank"]
        attempt["issues"].extend(bank["issues"])
        return attempt

    if bridge and bridge.stock_search:
        from .bridge_stock import compare_stock

        compare_stock(bridge, option, evaluate)
        return

    attempts = []
    for candidate in candidates:
        attempt = evaluate(candidate)
        bank = attempt["receiver_bank"]
        if study:
            detail = bank["bridge"]
            summary = dict(width_mm=candidate.arm_width_mm, thickness_mm=candidate.arm_thickness_mm,
                           issues=attempt["issues"][:], blank_upper_kg=detail.get("blank_upper_kg"),
                           post_size_mm=detail.get("post_size_mm"))
            summary.update({k: v for k, v in detail.get("flexure", {}).items() if k not in ("cases", "issues")})
            if "post_screws" in detail:
                summary["post_pair"] = detail["post_screws"]["selected"]
            attempts.append(summary)
        if candidate is bridge or not attempt["issues"]:
            option.update(attempt)
        if not attempt["issues"]:
            break
    if study:
        option["arm_trials"] = attempts
        option["selected_arm"] = None if option["issues"] else len(attempts)-1
        if option["issues"]:
            option["receiver_bank"]["eligible"] = []


def plan_cells(request, trial, report, base, load, *, selected_rows=None):
    cfg = trial.parallel
    if not trial.pick or not trial.pick.cycle:
        raise ValueError("parallel study requires pickup cycle inputs")
    stopping = cfg.witness_position == "withdraw_stop"
    if stopping and not trial.pick.cycle.stop:
        raise ValueError("withdraw_stop requires stop conditions")
    limit = report["service"]["pitch_limit_ms"]
    if limit <= 0:
        raise ValueError("positive start interval required")
    study = dict(status="unresolved", assumptions=cfg.model_dump(mode="json"), input_pitch_ms=limit,
                 stations=[], issues=[], timing_verified=False, shared_resources_verified=False,
                 production_release=False)
    result = dict(parallel_cells=study, poses={}, sources=base["sources"], basis=trial.basis,
                  occupancy=trial.occupancy, active=trial.station, motion_verified=False,
                  purchase_authorized=False, production_release=False)
    if cfg.resources != "independent":
        study["issues"].append("resource_schedule_required")
        return result
    bank = request.board.receiver_bank
    if bool(bank) != bool(cfg.catalog):
        raise ValueError("receiver bank and catalog must be supplied together")
    if bank:
        if cfg.reserve_ms != bank.reserve_ms or bank.cells > cfg.max_cells:
            raise ValueError("receiver bank cell budget differs from parallel study")
        if not trial.pick.cycle.stop or cfg.catalog.stroke_mm != trial.pick.cycle.usable_stroke_mm:
            raise ValueError("receiver catalog requires stop inputs and matching usable stroke")
        study["bank_budget"] = report["drive"]["cell_budget"]
    rows = []
    for number, product in enumerate(trial.occupancy, 1):
        current = trial.model_copy(update={"station": number, "trace_index": True, "parallel": None})
        row = plan_handoff(request, current, report)
        mid = row["crossing_x_mm"]
        interval = [x-mid for x in row["index_path"]["station_x_mm"]]
        row["index_sweep"] = closest_index(*_placed(row, "crossing", load), interval,
                                           row["index_path"]["gap_mm"], clearance_only=not trial.trace_index)
        pick_witness(row, load)
        rows.append(row)
        sweep = row["pick_sweep"]
        summary = dict(station=number, product=product, next_station=row["next_station"],
                       index=row["index_sweep"], single_status=sweep["status"],
                       reason=sweep.get("reason"), candidates=[{k: c[k] for k in ("park_offset_y_mm", "issues", "cycle")
                                                              if k in c} for c in sweep["candidates"]])
        study["stations"].append(summary)
        if row["index_sweep"]["status"] != "separated":
            study["issues"].append(f"station_{number}_index")
    if trial.pick.compact_step_mm and not study["issues"]:
        for offset in list(_common_stops(study["stations"])):
            for row, station in zip(rows, study["stations"], strict=True):
                if any(c["park_offset_y_mm"] == offset for c in station["candidates"]):
                    continue
                row["pick_path"].update(park_offsets_y_mm=[offset], compact_step_mm=None)
                pick_witness(row, load)
                for c in row["pick_sweep"]["candidates"]:
                    station["candidates"].append(dict(
                        common_trial=True, **{k: c[k] for k in ("park_offset_y_mm", "issues", "cycle") if k in c}))
    options = study["options"] = _common_routes(study["stations"], limit, cfg.reserve_ms)
    if not options:
        study["issues"].append("no_common_exit")
    if study["issues"]:
        return result
    # Select by minimum replicated sets, then time. No price is inferred.
    for option in options:
        cells = option["minimum_cells"]
        if bank:
            if cells > bank.cells:
                option["issues"] = ["receiver_cell_limit"]
                continue
            cells = bank.cells
            option["planned_cells"] = cells
        if cells > cfg.max_cells:
            option["issues"] = ["cell_limit"]
            continue
        budget = cells*limit-cfg.reserve_ms
        for row in rows:
            spec = row["pick_path"]
            spec.update(park_offsets_y_mm=[option["park_offset_y_mm"]], compact_step_mm=None)
            spec["schedule"]["pitch_limit_ms"] = budget
            pick_witness(row, load)
            if row["pick_sweep"]["status"] != "screened":
                raise ValueError("cell timing did not reproduce the selected route")
        active = rows[trial.station-1]
        pose = active["poses"]["withdrawn"]
        bounds = _bounds_for_row(rows, load)
        _fit_section(request, trial, report, base, load, rows, option, bounds, cells,
                     len(pose["components"]), active["pick_path"]["gap_mm"])
        if option["issues"]:
            continue
        if selected_rows is not None:
            selected_rows.extend(rows)
        for station, row in zip(study["stations"], rows, strict=True):
            chosen = row["pick_sweep"]["candidates"][0]
            station["cell_cycle"] = chosen["cycle"]
            station["stage_checks"] = sum(s["checks"] for s in chosen["stages"].values())
            station["pressure"] = row["pick_sweep"].get("pressure")
        study.update(status="screened", selected=options.index(option), cells=cells, cell_period_ms=cells*limit,
                     offsets_ms=[i*limit for i in range(cells)], available_ms=budget,
                     slack_ms=budget-option["required_ms"], order_start=trial.station)
        components = []
        shifts = _stop_moves(active, "withdraw") if stopping else {}
        if stopping and not shifts:
            raise ValueError("withdraw_stop requires a nonzero overrun")
        for i in range(cells):
            for part in deepcopy(pose["components"]):
                part["place"]["offset"][1] += shifts.get(part["id"], 0.)
                part["id"] = f"Cell{i+1}_"+part["id"]
                part["place"]["offset"][0] += i*option["pitch_x_mm"]
                components.append(part)
        title = "带件制停越程试装" if stopping else "独立单元占地试装"
        asm = AssemblySpec(name="CellBank", title=title, part_no=trial.assembly_no,
                           components=components)
        result["poses"]["parallel"] = asm.model_dump(mode="json")
        result["witness"] = {k: active[k] for k in ("pick_sweep", "pick_path", "active")}
        result["witness"]["poses"] = {k: active["poses"][k] for k in ("released", "withdrawn")}
        sheet = deepcopy(active["assembly_drawing"])
        sheet.update(model=asm.name, sheet="A1", balloon_view="auto", notes=[
            (f"退出越程 Y {shifts['Receiver']:+.3f} mm，禁止投产。" if stopping else "同站退出姿态核对，禁止投产。"),
            f"{cells}套独立单元，X向间距{option['pitch_x_mm']:g} mm。",
            "模拟件及材料，禁止采购。",
            "驱动、供料及防护另核。"])
        result["parallel_drawing"] = DrawingSpec(**sheet).for_ai().planning_payload()
        if bank and cfg.catalog.bridge:
            from .bridge_stock import selected_bridge
            from .receiver_bridge import bridge_jobs

            result["bridge_trial"] = bridge_jobs(request, report, selected_bridge(cfg.catalog.bridge, option),
                                                 option["receiver_bank"]["bridge"])
        return result
    study["issues"].append("no_fitting_layout")
    return result


def verify_cells(plan, snapshot, occurrences, load):
    """Replay each measured copy at its own origin after native occurrence matching."""
    study = plan["parallel_cells"]
    witness = dict(plan["witness"], sources=plan["sources"])
    positions = {v["path"][0]: v["matrix_mm"] for v in snapshot["locations"]}
    option = study["options"][study["selected"]]
    stopping = study["assumptions"].get("witness_position") == "withdraw_stop"
    shifts = _stop_moves(witness, "withdraw") if stopping else {}
    checks = []
    for i in range(study["cells"]):
        measured = {}
        for part in witness["poses"]["withdrawn"]["components"]:
            key = part["id"]
            frame = deepcopy(positions[occurrences[f"Cell{i+1}_{key}"]])
            frame[0][3] -= i*option["pitch_x_mm"]
            frame[1][3] -= shifts.get(key, 0.)
            measured[key] = frame
        replay = evaluate_pick(witness, load, release_frames(witness, measured))
        checks.append(dict(cell=i+1, matched=same_pick_route(witness["pick_sweep"], replay), sweep=replay))
    return dict(matched=all(c["matched"] for c in checks), copies=checks, station=plan["active"],
                timing_verified=False, production_release=False)
