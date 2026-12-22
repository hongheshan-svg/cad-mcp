"""Repeat an observed receiver module at the selected stations, in nominal park."""
from collections import Counter
from itertools import combinations
import math
from pathlib import Path

from .ir import AssemblySpec, DrawingSpec


def plan_array(config, report, planned, bank, capture):
    study = planned["parallel_cells"]
    if study["status"] != "screened" or not planned["bridge_check"]["matched"]:
        raise ValueError("unscreened receiver array")
    option = study["options"][study["selected"]]
    layout = option["receiver_bank"]["bridge"]
    xs = report["drive"]["traverse"]["transfer"]["handoff"]["station_x_mm"]
    trial = planned["bridge_trial"]
    unit = trial["assembly"]
    members = unit["components"]
    counts = Counter(c["source"].removeprefix("part:") for c in members)
    parts = [j["part"] for j in trial["jobs"]] + trial["standard_parts"]
    codes = {p["name"]: p["part_no"] for p in parts}
    numbers = [config.part_no, unit["part_no"], planned["poses"]["parallel"]["part_no"], *codes.values()]
    if len({s.strip().casefold() for s in numbers}) != len(numbers) or counts.keys() != codes.keys():
        raise ValueError("ambiguous array drawing number or module contents")
    count = len(xs)*study["cells"]
    if (study["cells"] != bank.cells or len(xs) != len(planned["occupancy"])
            or count != layout["post_screws"]["selected"]["set_count"]
            or 2*count != layout["tray_mount"]["selected"]["supply"]["required"]):
        raise ValueError("receiver array and fastener lot disagree")
    lo, hi = planned["bridge_check"]["measured_bounds_mm"]
    z = layout["slide_z_mm"]
    y = option["park_offset_y_mm"]
    pitch = option["pitch_x_mm"]
    tol = 1e-5
    if (max(abs(lo[0]), abs(hi[0]))*2 > bank.width_mm+tol or abs(lo[2]) > tol
            or abs(hi[2]+z) > tol):
        raise ValueError("mounted bridge does not fit axis width or support elevation")
    sites, components = [], []
    for cell in range(study["cells"]):
        for n, x in enumerate(xs):
            key = f"Cell{cell+1}_Station{n+1}"
            offset = [x+cell*pitch, y, z]
            sites.append(dict(id=key, cell=cell+1, station=n+1, product=planned["occupancy"][n], offset_mm=offset))
            components.append(dict(id=key, source="file:"+unit["name"]+".SLDASM",
                                   place=dict(mode="fixed", offset=offset)))
    gaps = []
    for a, b in combinations(sites, 2):
        gap = abs(a["offset_mm"][0]-b["offset_mm"][0])-(hi[0]-lo[0])
        required = (bank.gap_mm+bank.gap_loss_mm if a["cell"] == b["cell"] else study["assumptions"]["gap_mm"])
        if not math.isfinite(gap) or gap < required+2*tol:
            raise ValueError("insufficient cross-station lateral gap")
        gaps.append(dict(first=a["id"], second=b["id"], gap_mm=gap, required_mm=required))
    asm = AssemblySpec(name="BridgeBank", title="接料连接整排试装", part_no=config.part_no, components=components)
    sheet = trial["assembly_drawing"].copy()
    sheet.update(model=asm.name, sheet="A1", title_block=dict(trial["assembly_drawing"]["title_block"],
                 revision=config.revision, designer="AI"), notes=[
                     "整排名义退出试装，禁止投产。",
                     f"{study['cells']}个单元，每单元{len(xs)}站，共{count}套。",
                     f"单元沿X间距{pitch:g} mm。",
                     f"各站承托中心退出至Y {y:g} mm。",
                     "仅核连接件，未含驱动及防护。",
                     "同步运动与实际安装空间待验。"])
    return dict(assembly=asm.model_dump(mode="json"), drawing=DrawingSpec(**sheet).for_ai().planning_payload(),
                module_sha256=capture.assembly_sha256, module_no=unit["part_no"], sites=sites, gaps=gaps,
                quantity=count, leaf_count=count*len(members),
                bounds_mm=[[op(s["offset_mm"][axis] for s in sites)+bound[axis] for axis in range(3)]
                           for op, bound in ((min, lo), (max, hi))],
                parts=[dict(name=k, part_no=codes[k], per_module=v, total=v*count) for k, v in counts.items()],
                position="nominal_park", motion_verified=False, production_release=False, purchase_authorized=False)


def verify_array(array, capture, snapshot, build, module_capture, module_snapshot):
    """Bind every path to one parent, then compare each child in its parent's frame."""
    from .ir.assembly_resolve import invert_rigid, matmul, same_frame, translate
    from .learn.screw_routes import flat_parts
    from .stepped_joint import _rigid_matrix

    module, children = flat_parts(module_snapshot, module_capture.configuration, module_capture.assembly_sha256)
    if (snapshot.get("ok") is not True or snapshot.get("suppressed") != []
            or snapshot.get("configuration") != capture.configuration):
        raise ValueError("expected an unsuppressed array with the requested configuration")
    digests = snapshot["native_sha256"]
    total = array["quantity"]+array["leaf_count"]
    if len(snapshot["locations"]) != total or len(snapshot["native"]) != total+1:
        raise ValueError("array occurrence count differs from station plan")

    def address(row):
        keys = row["path"]
        if (not isinstance(keys, list) or len(keys) > 2
                or any(not isinstance(k, str) or not k.strip() for k in keys)):
            raise ValueError("invalid array occurrence path")
        return tuple(keys)

    def identity(definition, name, configuration, digest):
        file, cfg = definition.rsplit("|", 1)
        if (Path(file).name != name or cfg != configuration or digests[file] != digest
                or used.setdefault(name, file) != file):
            raise ValueError("array source, configuration or digest mismatch")

    used = {}
    records = {address(r): r["definition"] for r in snapshot["native"]}
    root_name = array["assembly"]["name"]+".SLDASM"
    identity(records.pop(()), root_name, capture.configuration, capture.assembly_sha256)
    summary = build["summary"]
    bom, = build["bom"]
    detail = build["measured"]["saved_workspace_occurrences"]
    ids = sorted(s["id"] for s in array["sites"])
    if (build["ok"] is not True or build["rules"]["passed"] is not True or build["regen"]["status"] != "ok"
            or build["file"] != used[root_name] or summary["part_no"] != array["assembly"]["part_no"]
            or summary["instances"] != array["quantity"] or detail["nested_members"] != array["leaf_count"]
            or bom["part_no"] != array["module_no"] or bom["kind"] != "assembly"
            or bom["qty"] != array["quantity"] or sorted(bom["instances"]) != ids
            or sorted(detail["occurrences"]) != ids):
        raise ValueError("receiver array build, module number or BOM mismatch")
    expected_bounds = [x for pair in zip(*array["bounds_mm"], strict=True) for x in pair]
    bounds = build["measured"]["bbox_bounds_mm"]
    if len(bounds) != 6 or any(type(x) not in (int, float) or not math.isfinite(x) or abs(x-y) > 1e-5
                               for x, y in zip(bounds, expected_bounds, strict=True)):
        raise ValueError("receiver array extents disagree with unit solids and station positions")
    poses = {}
    for row in snapshot["locations"]:
        path = address(row)
        if not path or path in poses or records.get(path) != row["definition"]:
            raise ValueError("duplicate or mismatched array location")
        poses[path] = _rigid_matrix(row["matrix_mm"])
    if poses.keys() != records.keys():
        raise ValueError("array tree and locations disagree")
    parents = {k[0]: frame for k, frame in poses.items() if len(k) == 1}
    if len(parents) != array["quantity"]:
        raise ValueError("incorrect number of module instances")
    matched = []
    for site in array["sites"]:
        expected = translate(*site["offset_mm"])
        hits = [name for name, frame in parents.items() if same_frame(frame, expected, tol=1e-5)]
        if len(hits) != 1:
            raise ValueError("missing, duplicated or displaced module at "+site["id"])
        key = hits[0]
        if detail["occurrences"][site["id"]] != key:
            raise ValueError("receiver module mapped to wrong station")
        parent = parents.pop(key)
        identity(records[(key,)], Path(module).name, module_capture.configuration, capture.module_sha256)
        inverse = invert_rigid(parent)
        for child, (part, config, local) in children.items():
            path = (key, child)
            if path not in records:
                raise ValueError("missing module member at "+site["id"])
            identity(records[path], Path(part).name, config, module_snapshot["native_sha256"][part])
            if not same_frame(matmul(inverse, poses[path]), local, tol=1e-5):
                raise ValueError("module member moved at "+site["id"]+"/"+child)
        matched.append(dict(site=site["id"], path=[key], leaves=len(children)))
    if parents or set(used.values()) != set(digests) or len(matched)*len(children) != array["leaf_count"]:
        raise ValueError("extra array sources or occurrences")
    return dict(matched=True, sites=matched, leaf_count=array["leaf_count"], module_sha256=capture.module_sha256,
                module_no=bom["part_no"], quantity=bom["qty"], measured_bounds_mm=bounds,
                assembly_sha256=capture.assembly_sha256, configuration=capture.configuration,
                motion_verified=False, production_release=False)
