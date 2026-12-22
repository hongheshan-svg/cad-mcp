"""Mill a bounded edge strip on one neighbor and independently re-register its STEP."""
import base64
import hashlib
import math

from ..ir.assembly_resolve import invert_rigid
from ..neighbor_relief import plan_pass
from .backing_layout import _placed, check_layout, prepare_layout
from .bench_export import _roundtrip
from .locator_walls import _items
from .step_pair import _bounds, _cross, _mounted, _require_solid, _volume
from .step_scene import EPS
from .stepped_flange import compare


def _mill(body, plan, radius):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    low, high = _bounds(body)
    x, y = plan["plane_mm"], plan["stop_mm"]
    z, height = low[2]-1, high[2]-low[2]+2
    tools = [BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), 2*radius, high[1]-y+1, height).Solid(),
             BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x+radius, y, z), gp_Dir(0,0,1)), radius, height).Solid()]
    for tool in tools:
        op = BRepAlgoAPI_Cut(body, tool)
        if not op.IsDone():
            raise ValueError("side milling boolean failed")
        solids = list(_items(op.Shape(), TopAbs_SOLID, "Solid"))
        if len(solids) != 1:
            raise ValueError("edge pass separates or removes the neighbor")
        body = _require_solid(solids[0])
    return body


def trial_relief(q, layout, seat, row, load):
    ref = q.backing_layout
    tool = ref.relief
    index, n = next((i, item) for i, item in enumerate(ref.neighbors) if item.instance == tool.instance)
    key = f"Neighbor{index+1}"
    result = dict(status="hold", request=tool.model_dump(mode="json"), source_sha256=n.sha256,
                  member=key, issues=[], production_release=False, motion_authorized=False,
                  tool_access_verified=False, strength_verified=False, drawing_ready=False)
    checks = {c["member"]: c for c in row["backing_layout"]["neighbors"]}
    if (row["failures"] != ["seat_neighbor_clearance"] or
            any(g["status"] != "clear" for k, c in checks.items() if k != key for g in c["seats"].values())):
        return dict(result, issues=["requires_isolated_clearance_failure"])
    x, y = tool.side, tool.entry
    frame = [[*v, 0.] for v in (x, y, _cross(x, y))]+[[0.,0.,0.,1.]]
    neighbor = layout["neighbors"][key]
    work = _mounted(neighbor, frame[:3])
    boxes = {k: _bounds(_mounted(body, frame[:3])) for k, body in _placed(layout, seat).items()
             if checks[key]["seats"][k]["status"] == "insufficient_gap"}
    if not boxes:
        return dict(result, issues=["missing_affected_seat"])
    plan = result["pass"] = plan_pass(tool, layout["mounts"][key], _bounds(work), boxes, n.min_seat_gap_mm)
    if plan["issues"]:
        return dict(result, issues=plan["issues"])
    revised = _mill(work, plan, tool.radius_mm)
    removed = _volume(work)-_volume(revised)
    if removed <= EPS:
        return dict(result, issues=["no_material_removed"])
    unplaced = _mounted(_mounted(revised, invert_rigid(frame)[:3]), invert_rigid(n.backing_from_part_mm)[:3])
    restored, data = _roundtrip({"Neighbor": unplaced})
    proof = result["readback"] = compare(unplaced, restored["Neighbor"])
    if not proof["matched"]:
        return dict(result, issues=["step_changed_geometry"])
    result["removed_mm3"] = removed
    sha = hashlib.sha256(data).hexdigest()
    replacement = n.model_copy(update=dict(sha256=sha))
    neighbors = list(ref.neighbors)
    neighbors[index] = replacement
    updated = ref.model_copy(update=dict(neighbors=neighbors, relief=None))
    request = q.model_copy(update=dict(backing_layout=updated))
    new = prepare_layout(request, load(ref), lambda obj: data if obj is replacement else load(obj))
    after = new["mounts"][key]["sites"]
    for old in layout["mounts"][key]["sites"]:
        if not any(math.dist(old["tap_entry_mm"], a["tap_entry_mm"]) < EPS and
                   abs(old["pilot_depth_mm"]-a["pilot_depth_mm"]) < EPS for a in after):
            return dict(result, issues=["pilot_changed"])
    report = check_layout(request, new, seat, row["straight_edge_limits"]["min_rear_mm"])
    item = next(c for c in report["neighbors"] if c["member"] == key)
    result.update(rechecked=item, original_gaps=checks[key]["seats"])
    if report["failures"]:
        return dict(result, issues=report["failures"])
    if any(s["gap_mm"]+EPS < plan["trial_gap_mm"] for k,s in item["seats"].items() if k in boxes):
        return dict(result, issues=["allowance_not_met"])
    return dict(result, step_base64=base64.b64encode(data).decode("ascii"), sha256=sha,
                requires_new_layout=True)
