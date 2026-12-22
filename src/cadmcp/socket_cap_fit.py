"""Connect a measured socket to straight installation and removal on both outside faces."""
from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .learn.step_scene import Occurrence
from .learn.tripod import Distance
from .slot_layout import Allowance, _d
from .socket_access import SocketAccess, SocketInputs, _sections, plan_socket_access


class Approach(Strict):
    height_mm: Distance  # From the outside of the plate to the nearest obstruction.
    diameter_mm: Distance  # Common unobstructed corridor at every station on this side.


class ToolNeighbor(Occurrence):
    id: Label
    file: Label


class ToolScene(Strict):
    basis: Label = Field(description="双侧邻件覆盖范围、版次、未建模项及定位依据")
    position_error_mm: Allowance = Field(description="邻件相对名义孔肩的最大位置偏差，含转角引起的位移")
    neighbors: list[ToolNeighbor] = Field(min_length=1, max_length=128,
        description="仅外部邻件，单实体毫米 STEP，pose 为局部到总装的 3×4 刚体变换")

    @model_validator(mode="after")
    def unique_instances(self):
        if len({part.id.casefold() for part in self.neighbors}) != len(self.neighbors):
            raise ValueError("duplicate tool scene occurrence")
        return self


class CapTools(SocketInputs):
    lower: Approach | None = None
    upper: Approach | None = None
    scene: ToolScene | None = None
    overall_max_mm: Distance
    head_diameter_max_mm: Distance
    follow_mm: Distance
    seat_loss_mm: Allowance

    @model_validator(mode="after")
    def coverage(self):
        if (self.lower is None) != (self.upper is None) or (self.lower is None and self.scene is None):
            raise ValueError("provide both approach corridors or a registered STEP scene")
        return self


class CapSample(Strict):
    basis: Label
    code: Label
    file: Label
    sha256: Digest
    tools: CapTools | None = None


def check_cap(fit, measured, screen, sites, *, neighbors=None, rest=None):
    sample, screws = fit.sample, fit.screws
    chosen = screen["options"][screen["selected"]]
    result = dict(geometry=measured, code=sample.code, issues=[], production_release=False,
                  purchase_authorized=False, physical_root_verified=False, access_verified=False)
    issues = result["issues"]
    if (sample.code != chosen["code"] or measured["length_mm"] != chosen["length_mm"]
            or measured["shank_mm"] != screws.major_mm or measured["head_height_mm"] != screws.head_height_mm
            or measured["head_diameter_mm"] != screws.head_diameter_mm):
        issues.append("sample_identity")
        return result
    option = next(o for o in screws.options if o.code == sample.code)
    if measured["tip_chamfer_mm"] > option.tip_loss_mm:
        issues.append("sample_tip_loss")
    tools = sample.tools
    if not tools or issues:
        return result
    if (tools.socket_flats_min_mm > measured["socket_flats_mm"]
            or tools.straight_start_mm < measured["straight_start_mm"]
            or tools.straight_end_mm > measured["straight_end_mm"]):
        issues.append("socket_limits")
    if (tools.head_diameter_max_mm < screws.head_diameter_mm or
            _d(tools.overall_max_mm) < _d(screws.head_height_mm)+_d(option.length_mm)+_d(option.length_error_mm)):
        issues.append("removal_envelope")
    seat = sites[0]
    depth = _d(seat.seat_depth_mm)-_d(screws.head_height_mm)+_d(screws.recess_allowance_mm)
    bore = _d(seat.seat_diameter_mm)-_d(tools.seat_loss_mm)
    if depth <= 0 or bore <= 0:
        issues.append("seat_limits")
    if issues:
        return result

    # The stationary seat and the moving screw both use the same worst-case
    # offset. Do not grant a passage on one side based on space on the other.
    offset = _d(screws.radial_allowance_mm)+_d(tools.centering_mm)
    request = SocketAccess(
        **tools.model_dump(include=set(SocketInputs.model_fields)),
        layers=[dict(owner="Seat", span_mm=[0, float(depth)], bore_min_mm=float(bore),
                     offset_max_mm=float(offset))], preassembly_excludes=[],
        removal=dict(seat_layer=0, overall_max_mm=tools.overall_max_mm,
                     head_diameter_max_mm=tools.head_diameter_max_mm, follow_mm=tools.follow_mm))
    path = plan_socket_access(request)
    result.update(seat_only=path, external_checks=[], common_drivers=[], quantity=len(sites))
    for driver, row in zip(tools.drivers, path["candidates"], strict=True):
        sections = list(_sections(driver))
        radius = max(_d(tools.head_diameter_max_mm), *(section[2] for section in sections))/2
        # Farthest tool end after joint withdrawal, then disengagement.
        extent = (sections[-1][1]+_d(tools.follow_mm)+_d(tools.withdrawal_mm)
                  -_d(tools.insertion_mm)+_d(tools.depth_error_mm)-_d(chosen["head_cover_mm"]))
        feasible = row["installed"]["feasible"]
        if rest:
            gap = _d(rest.passage_mm)/2 - _d(rest.clearance_loss_mm) - radius - offset
            clear = gap > 0 and gap >= _d(tools.passage_gap_mm)
            result.setdefault("rest_passage_checks", []).append(
                dict(code=driver.code, radial_gap_mm=float(gap), clear=clear))
            feasible &= clear
        for side in (("lower", "upper") if tools.lower else ()):
            space = getattr(tools, side)
            axial = _d(space.height_mm)-extent
            radial = _d(space.diameter_mm)/2-radius-offset
            gap = min(axial, radial)
            clear = gap > 0 and gap >= _d(tools.passage_gap_mm)
            feasible &= clear
            result["external_checks"].append(dict(code=driver.code, side=side, axial_gap_mm=float(axial),
                                                  radial_gap_mm=float(radial), clear=clear))
        if feasible:
            result["common_drivers"].append(driver.code)
    if tools.scene:
        from .learn.tool_neighbors import screen_neighbors

        scene = screen_neighbors(tools.scene, neighbors, request, screws, sites, result["common_drivers"])
        result["scene_check"] = scene
        result["common_drivers"] = [item["code"] for item in scene["trials"] if item["clear"]]
    costs = {d.code: d.cost for d in tools.drivers}
    result["lowest_input_cost_driver"] = min(result["common_drivers"], key=costs.__getitem__, default=None)
    if not result["common_drivers"]:
        issues.append("tool_access")
    return result
