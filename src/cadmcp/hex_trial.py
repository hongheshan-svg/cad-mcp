"""Turn verified external hex placements into a distinct trial assembly, retaining the plate jobs."""
from .ir import AssemblySpec, DrawingSpec
from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, same_frame, translate


def hex_trial(request, result):
    fit = result.get("sample_fit")
    if ("trial" not in result or not fit or fit["missing"] or fit["interferences"]
            or result.get("issues") or not result.get("selected")):
        raise ValueError("a unique trial with both measured hex components and no non-thread clashes is required")
    base = result["trial"]
    offer = result["catalog"]["offers"][result["selected"]]
    placements = fit["placements"]
    components = []
    sources = {}
    for role, title, number in (("bolt", "法兰螺栓试件", request.bolt_no), ("nut", "六角螺母试件", request.nut_no)):
        key = offer[role]
        record = result["catalog"]["records"][key]
        if record["step"]["sha256"] != request.step_models[key].sha256 or record["step"]["role"] != role:
            raise ValueError("selected STEP record changed")
        sources[role] = dict(key=key, name="TrialHex"+role.title(), part_no=number+"-H", title=title)
        if need := request.flat_requirements.get(role):
            sources[role]["flat_requirement"] = need.model_dump()
    for component in base["assembly"]["components"]:
        key = component["id"]
        if key in ("Source", "Mate"):
            components.append(component)
            continue
        role = {"part:BoltGauge": "bolt", "part:NutGauge": "nut"}[component["source"]]
        source = sources[role]
        pose = placements[key]
        matrix = pose["matrix"]
        angles = euler_xyz(matrix)
        offset = [r[3] for r in matrix]
        if pose["source"] != source["key"] or not same_frame(matrix, matmul(translate(*offset), rotate_xyz(*angles))):
            raise ValueError("cannot reconstruct STEP mounting pose")
        components.append(dict(id=key, source="file:"+source["name"]+".SLDPRT",
                               place=dict(mode="fixed", offset=offset, rotate=angles)))
    if len(placements) != len(components)-2:
        raise ValueError("unexpected STEP placements")
    assembly = AssemblySpec(name="HexTrial", title="外六角紧固试装", part_no=request.assembly_no+"-H",
                            components=components)
    numbers = [assembly.part_no, request.pair.part_no, request.pair.ring.part_no, *(s["part_no"] for s in sources.values())]
    if len({n.casefold() for n in numbers}) != len(numbers):
        raise ValueError("nonunique trial part number")
    drawing = DrawingSpec(**dict(base["assembly_drawing"], model=assembly.name, name="HexTrial_DRW",
                                 notes=["紧固件为外六角简化试件。", "逐孔核查螺纹区重叠及支承。", "承载未确认，禁止投产及采购。"]))
    return dict(sources=sources, jobs=base["jobs"][:2], assembly=assembly.model_dump(mode="json"),
                assembly_drawing=drawing.for_ai().planning_payload(), sample_fit=fit,
                production_release=False, purchase_authorized=False, thread_verified=False, load_verified=False)


def compare_import(source, reopened):
    """Reject order-dependent intersections, including coincident faces with incompatible trims."""
    from .learn.step_pair import _common, _volume
    from .learn.step_sections import _compare_solid

    try:
        forward = _compare_solid(source, reopened)
        reverse = _compare_solid(reopened, source)
    except ValueError as exc:
        return dict(matched=False, reason=str(exc), source_mm3=_volume(source), rebuilt_mm3=_volume(reopened),
                    common_mm3=_common(source, reopened), reverse_common_mm3=_common(reopened, source))
    delta = abs(forward["common_mm3"]-reverse["common_mm3"])
    if delta > forward["numerical_epsilon_mm3"] or forward["matched"] != reverse["matched"]:
        forward.update(matched=False, reason="inconsistent reverse STEP comparison")
    elif not forward["matched"]:
        forward.update(reason="solid difference exceeds numerical tolerance")
    return dict(forward, reverse_common_mm3=reverse["common_mm3"])


def review_hex_import(source, reopened, requirement=None):
    """Do not use matching flat dimensions or small residuals to override a solid mismatch."""
    from .learn.fastener_step import _features
    from .learn.step_trims import sample_trims

    report = compare_import(source, reopened)
    if not report["matched"]:
        report["trim_samples"] = {}
        for key, body in (("source", source), ("reopened", reopened)):
            try:
                report["trim_samples"][key] = sample_trims(body)
            except (ValueError, RuntimeError, ArithmeticError) as exc:
                report["trim_samples"][key] = dict(unavailable=str(exc))
    if requirement or not report["matched"]:
        try:
            bands = _features(reopened)[-1]
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            report.update(matched=False, flat_bands_unavailable=str(exc))
        else:
            report["reopened_flat_bands"] = bands
            if requirement:
                margin = bands["longest_mm"]-requirement["minimum_mm"]
                report["flat_screen"] = dict(**requirement, margin_mm=margin, tool_fit_verified=False)
                if margin < 0:
                    report.update(matched=False, flat_short=True)
    return report


def compare_trial(plan, refs, observed, clash, expected):
    """Match each pose, native definition and solid before comparing the two interference lists."""
    import math
    from pathlib import Path

    parts, solids = observed
    remaining = parts.copy()
    occurrences, issues = {}, []
    geometry = {}
    for role, model in expected.items():
        if role in plan["sources"]:
            need = plan["sources"][role].get("flat_requirement")
            geometry[role] = review_hex_import(model, solids[role], need)
        else:
            geometry[role] = compare_import(model, solids[role])
    issues.extend(role+"_geometry" for role, value in geometry.items() if not value["matched"])
    roles = {"part:RingPlate": "ring", "part:MatePlate": "plate",
             "file:TrialHexBolt.SLDPRT": "bolt", "file:TrialHexNut.SLDPRT": "nut"}
    for item in plan["assembly"]["components"]:
        ref = getattr(refs, roles[item["source"]])
        place = item["place"]
        pose = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        matches = [key for key, (file, config, actual) in remaining.items()
                   if (file, config) == (ref.native, ref.configuration) and same_frame(actual, pose)]
        if len(matches) != 1:
            issues.append(item["id"]+"_pose")
            continue
        name, = matches
        occurrences[item["id"]] = name
        remaining.pop(name)
    if remaining:
        issues.append("unexpected_instances")
    if (clash.get("ok") is not True or clash.get("method") != "exact" or clash.get("unconfirmed_interferences") != []
            or not isinstance(clash.get("interferences"), list) or clash["count"] != len(clash["interferences"])
            or {Path(f) for f in clash["references"]} != {Path(ref[0]) for ref in parts.values()}):
        raise ValueError("expected exact interference report for the same native components")
    by_pair = {}
    for hit in clash["interferences"]:
        names = frozenset(hit["components"])
        if (len(names) != 2 or len(hit["components"]) != 2 or names in by_pair
                or not math.isfinite(hit["volume_mm3"]) or hit["volume_mm3"] <= 0):
            raise ValueError("invalid or duplicate interference pair")
        by_pair[names] = hit["volume_mm3"]
    rows = []
    for pair in plan["sample_fit"]["unresolved_thread_overlaps"]:
        a, b = pair["first"], pair["second"]
        volume = by_pair.pop(frozenset((occurrences.get(a), occurrences.get(b))), None)
        if volume is None or not math.isclose(volume, pair["volume_mm3"], rel_tol=1e-5, abs_tol=1e-6):
            issues.append(a+"_"+b+"_volume")
        rows.append(dict(**pair, native_mm3=volume))
    if by_pair:
        issues.append("unexpected_interference")
    return dict(matched=not issues, issues=issues, occurrences=occurrences, geometry=geometry,
                unresolved_thread_overlaps=rows, unexpected=[dict(components=sorted(k), volume_mm3=v)
                                                            for k, v in by_pair.items()],
                status="hold", production_release=False, thread_verified=False, load_verified=False,
                purchase_authorized=False)
