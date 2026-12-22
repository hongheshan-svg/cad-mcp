"""Nominal screw reach from a measured flat shoulder to a co-located tapped part."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from .blind_screw import blind_screw
from .counterbore import _annuli
from .counterbore_joint import CounterboreJoint, _screen
from .drawing_delivery import Digest, Label
from .hole_walls import _EPS, _delta, _unit
from .ir.assembly_resolve import apply
from .ir.common import Strict
from .seat_trial import SeatTrial
from .side_locator import InstalledLocatorPair
from .stepped_joint import _rigid_matrix
from .tap_layout import _ends

Scalar = Annotated[float, Field(strict=True, ge=-1e9, le=1e9)]
Row = tuple[Scalar, Scalar, Scalar, Scalar]
Length = Annotated[float, Field(strict=True, gt=0, le=1e9)]


class SeatAssembly(Strict):
    """One saved pair shared by all screw lengths in a comparison."""

    file: Label
    sha256: Digest = Field(description="重绑引用后工作区的装配 SHA-256")
    configuration: Label
    tap_instance: Label = Field(max_length=256, description="内螺纹件完整实例路径，层级用 / 分隔")
    plate_instance: Label = Field(max_length=256, description="沉孔件完整实例路径，层级用 / 分隔")
    survey_shanks: bool = Field(False, strict=True, description="另测所有已启用零件的实体边界，排查过孔中截面可能存在的第三件")
    trial: SeatTrial | None = Field(None, description="指定候选生成独立量规试装规格。试装模式不推荐采购型号")

    def bind(self, structure, root, tap_path, plate_path, source):
        if structure["native_sha256"][str(root)] != self.sha256:
            raise ValueError("assembly digest mismatch")
        instances = InstalledLocatorPair(assembly_file=self.file, assembly_configuration=self.configuration,
                                         base_instance=self.plate_instance, mate_instance=self.tap_instance)
        pair = instances.bind(structure, [plate_path, tap_path])
        for part, expected in ((pair.mate, source), (pair.base, source.direct_seat)):
            if part.configuration != expected.configuration or part.sha256 != expected.sha256:
                raise ValueError("assembly component digest or configuration mismatch")
        return pair


def survey_shanks(pair, geometry, bounds):
    """A sphere encloses the bore's mid-disk in any orientation. Only exclusion is conclusive."""
    members = {pair.base.instance, pair.mate.instance}
    missing = sorted(members.difference(bounds) | {name for name, boxes in bounds.items() if not boxes})
    report = dict(scope="active_third_part_solids_at_clearance_midsection", sites=[],
                  unmeasured=missing, installed_screw_verified=False, part_count=len(bounds),
                  body_count=sum(map(len, bounds.values())), status="incomplete")
    if not geometry or not geometry.get("ok") or not geometry.get("seats"):
        return report
    for row in geometry["seats"]:
        mid = [(a+b)/2 for a, b in zip(row["shoulder_mm"], row["exit_mm"], strict=True)]
        center = apply(pair.base.pose, mid)
        radius = row["clearance_diameter_mm"]/2
        distances = {}
        for name, boxes in bounds.items():
            if name in members or not boxes:
                continue
            distances[name] = min(math.hypot(*(max(box[i]-v, v-box[i+3], 0.) for i, v in enumerate(center)))
                                  for box in boxes)
        possible = sorted(name for name, d in distances.items() if d <= radius + _EPS)
        nearest = min(distances, key=distances.get, default=None)
        report["sites"].append(dict(center_mm=center, radius_mm=radius, possible_instances=possible,
                                    nearest_instance=nearest, nearest_box_distance_mm=distances.get(nearest),
                                    excluded=not possible and not missing))
    if not missing:
        report["status"] = "screened"
    return report


class DirectSeat(Strict):
    """Direct seating only. No gap, washers, spacers, or countersunk heads."""

    file: Label
    sha256: Digest
    configuration: Label
    counterbore_feature: Label
    tap_feature: Label
    tap_from_plate_mm: tuple[Row, Row, Row, Row] | None = Field(
        default=None, description="手动试算时给沉孔件到内螺纹件坐标的刚体变换，平移单位 mm。指定 seat_assembly 时省略")
    pose_basis: Label | None = None
    length_mm: Length = Field(description="候选头下长，直接贴合且无垫片")
    length_basis: Label
    clearance_diameter_mm: Length
    recess_diameter_mm: Length
    recess_depth_mm: Length

    @model_validator(mode="after")
    def geometry(self):
        if (self.tap_from_plate_mm is None) != (self.pose_basis is None):
            raise ValueError("手动位姿与依据须同时提供")
        if self.tap_from_plate_mm is not None:
            _rigid_matrix(self.tap_from_plate_mm)
        if self.clearance_diameter_mm >= self.recess_diameter_mm:
            raise ValueError("沉孔直径必须大于过孔直径")
        return self


def _wall_end(face, ring, *, recess):
    """Find a complete cylindrical layer on the correct side of this shoulder."""
    if face["kind"] != "cylinder" or not face["reversed"] or face["lines"]:
        return None
    diameter = ring["outer_diameter_mm" if recess else "inner_diameter_mm"]
    if abs(face["diameter_mm"] - diameter) > _EPS or len(face["rims"]) != 2 or not all(face["rims"]):
        return None
    a, b, _ = _ends(face, diameter)
    center = ring["center_mm"]
    if math.dist(b, center) < math.dist(a, center):
        a, b = b, a
    direction = ring["normal"] if recess else [-x for x in ring["normal"]]
    if math.dist(a, center) <= _EPS and math.dist(_unit(_delta(b, a)), direction) <= 1e-7:
        return b
    return None


def measure_seats(evidence):
    """Preserve reliable grip measurements even if the recess mouth is interrupted."""
    if not evidence or evidence.get("status") != "read":
        return dict(ok=False, issues=["missing_seat_faces"], seats=[])
    faces = evidence["faces"]
    identity = [[int(i == j) for j in range(4)] for i in range(4)]
    claims, rows, issues = set(), [], []
    for i, face in enumerate(faces):
        if not face.get("ring"):
            continue
        ring, = _annuli(dict(annuli=[face["ring"]], transform_mm=identity))
        claims.add(i)
        if not math.isclose(ring["area_mm2"], face["area_mm2"], abs_tol=1e-6, rel_tol=1e-6):
            raise ValueError("inconsistent shoulder area")
        row = dict(shoulder_mm=ring["center_mm"], normal=ring["normal"],
                   clearance_diameter_mm=ring["inner_diameter_mm"], recess_diameter_mm=ring["outer_diameter_mm"])
        for recess, end, span in ((False, "exit_mm", "grip_mm"), (True, "mouth_mm", "recess_depth_mm")):
            hits = [(j, pt) for j, f in enumerate(faces) if (pt := _wall_end(f, ring, recess=recess)) is not None]
            if len(hits) != 1 or hits[0][0] in claims:
                issues.append("unverified_recess" if recess else "unverified_clearance")
                continue
            index, point = hits[0]
            claims.add(index)
            row[end] = point
            row[span] = round(math.dist(point, ring["center_mm"]), 7)
        rows.append(row)
    if not rows:
        issues.append("missing_shoulder")
    if len(claims) != len(faces):
        issues.append("unclaimed_faces")
    return dict(ok=not issues, issues=sorted(set(issues)), seats=rows, unclaimed_faces=len(faces)-len(claims))


def _group(part, name, kind):
    feature, = [f for f in part["features"] if f["type"] == "HoleWzd" and f["name"] == name]
    definition = feature["hole_definition"]
    if feature.get("suppressed") or definition["status"] != "read" or definition["type"] != kind:
        raise ValueError("inactive or wrong feature")
    return feature, definition


def _limits(screen, option, row, layout, site, depth, hole):
    if screen is None:
        return dict(failures=["missing_screw_limits"])
    if hole["size"] != f"M{screen.major_mm:g}":
        return dict(failures=["unverified_major_diameter"])
    if not layout.get("sites") or layout.get("verified_tip_count") != len(layout["sites"]):
        return dict(failures=["blind_tip_not_verified"])
    if option.root_mm is None:
        return dict(failures=["missing_head_fillet"])
    mount = dict(tap="Tap", plate="Plate", entry_mm=site["start_mm"],
                 inward=_unit(_delta(site["end_mm"], site["start_mm"])),
                 drill_diameter_mm=layout["bore_mm"], drill_depth_mm=depth, web_mm=row["grip_mm"],
                 clearance_diameter_mm=row["clearance_diameter_mm"], seat_diameter_mm=row["recess_diameter_mm"],
                 seat_depth_mm=row["recess_depth_mm"])
    request = CounterboreJoint(**screen.model_dump(exclude={"options"}), options=[option],
                               tap_type="blind", thread_depth_mm=hole["thread_depth_mm"], sites=[mount])
    return _screen(request, option)


def check_direct_seat(request, plate, tap, screen=None, option=None, *, pair=None):
    result = dict(ok=False, request=request.model_dump(mode="json"), production_release=False,
                  engagement_verified=False, pose_verified=False, scope="direct_seat_geometry")
    transform = request.tap_from_plate_mm
    if transform is None:
        if pair is None:
            return dict(result, issues=["missing_assembly_pose"])
        transform = pair.mate_from_base()
        result.update(pose_verified=True, tap_from_plate_mm=transform, installed_screw_verified=False)
    if not plate or plate.get("source_sha256") != request.sha256:
        return dict(result, issues=["missing_or_stale_plate"])
    if plate.get("kind") != "part" or plate.get("configuration") != request.configuration:
        return dict(result, issues=["wrong_plate_or_configuration"])
    try:
        seat, definition = _group(plate, request.counterbore_feature, "counterbore")
        thread, hole = _group(tap, request.tap_feature, "tapped")
        if definition["size"] != hole["size"]:
            return dict(result, issues=["different_size"])
        measured = measure_seats(seat.get("hole_faces"))
        issues = list(measured["issues"])
        layout = thread["tap_layout"]
        if layout["status"] != "located":
            issues.append(layout.get("reason", "unverified_tap"))
        # Partial evidence can explain the risk but never pass the comparison.
        remaining = list(layout.get("sites", layout.get("tip_checks", [])))
        rows = []
        for row in measured["seats"]:
            if any(abs(row[k] - getattr(request, k)) > _EPS for k in
                   ("clearance_diameter_mm", "recess_diameter_mm", "recess_depth_mm") if k in row):
                issues.append("counterbore_dimensions")
            if "exit_mm" not in row:
                continue
            exit_point = apply(transform, row["exit_mm"])
            base = apply(transform, row["shoulder_mm"])
            axis = _unit(_delta(exit_point, base))
            hits = [i for i, s in enumerate(remaining) if math.dist(exit_point, s["start_mm"]) <= _EPS
                    and math.dist(axis, _unit(_delta(s["end_mm"], s["start_mm"]))) <= 1e-7]
            if len(hits) != 1:
                issues.append("joint_plane_or_axis")
                continue
            site = remaining.pop(hits[0])
            depth = round(math.dist(site["start_mm"], site["end_mm"]), 7)
            fit = blind_screw(dict(length_mm=request.length_mm, grip_mm=row["grip_mm"],
                                   thread_depth_mm=hole["thread_depth_mm"], pilot_depth_mm=depth))
            issues.extend(fit["failures"])
            limits = (_limits(screen, option, row, layout, site, depth, hole) if "mouth_mm" in row
                      else dict(failures=["unverified_recess"]))
            issues.extend(limits["failures"])
            rows.append(dict(entry_mm=site["start_mm"], shoulder_in_tap_mm=base, grip_mm=row["grip_mm"],
                             straight_depth_mm=depth, thread_depth_mm=hole["thread_depth_mm"], reach=fit, limits=limits))
            if result["pose_verified"]:
                end = [x + request.length_mm*d for x, d in zip(base, axis, strict=True)]
                rows[-1].update(shoulder_in_assembly_mm=apply(pair.base.pose, row["shoulder_mm"]),
                                entry_in_assembly_mm=apply(pair.mate.pose, site["start_mm"]),
                                trial_end_in_assembly_mm=apply(pair.mate.pose, end))
        if remaining or not rows:
            issues.append("unpaired_taps")
        return dict(result, ok=not issues, issues=sorted(set(issues)), geometry=measured, sites=rows,
                    source_sha256=plate["source_sha256"])
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return dict(result, issues=["incomplete_or_inconsistent_geometry"])
