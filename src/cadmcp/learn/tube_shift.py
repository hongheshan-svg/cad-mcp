"""Independent material replay and fixed-neighbor check for a proposed tube shift."""
import math

from ..ir import PartSpec
from ..ir.resolve import resolve_part
from ..step_change import StepChange
from ..tube_shift import search
from .assembly_change import _bind
from .step_change import _difference, _replay
from .step_pair import _common, _mounted, _read
from .tube_member import rebuild, replay, trial_documents


def _installed(installed, scene_data, original, trial):
    members = _bind(installed.assembly, scene_data)
    objects = {key: shape for key, _, shape in members.values()}
    before = objects.pop(installed.member)
    pose = installed.world_from_tube
    if not _difference(before, _mounted(original, pose))["same_solid"]:
        raise ValueError("tube pose or source does not match the registered assembly member")
    after = _mounted(trial, pose)
    pairs = []
    for key, other in objects.items():
        old, new = _common(before, other), _common(after, other)
        if old or new:
            pairs.append(dict(other=key, before_mm3=old, after_mm3=new))
    return dict(member=installed.member, scene_sha256=installed.assembly.scene.sha256,
                fixed_neighbors=len(objects), overlaps=pairs, interference=any(p["after_mm3"] > 0 for p in pairs))


def _edits(part, moved, wall, shift):
    restore, remove = [], []
    for h in part.holes:
        if h.name not in moved:
            continue
        idx = 1 if h.face in ("front", "back") else 0
        for i in h.instances:
            start = i.xyz[idx]
            cylinder = dict(shape="cylinder", axis="XY"[idx], diameter_mm=h.drill,
                            span_mm=sorted([start, start-wall*i.normal[idx]]))
            u, z = i.uv
            key = f"{h.name}_{i.index}"
            restore.append(dict(name=f"Original_{key}", operation="add", tool=dict(cylinder, center_mm=[u, z])))
            remove.append(dict(name=f"Trial_{key}", operation="remove", tool=dict(cylinder, center_mm=[u+shift, z])))
    return restore+remove


def plan(request, data, scene_data):
    original = rebuild(request.tube, data)
    spec = PartSpec.model_validate(original["part"])
    part = resolve_part(spec)
    screen = search(part, request)
    result = dict(basis=request.tube.basis, source=original["source"], original_clearances=original["clearances"],
                  original_checks=original["part_checks"], screen=screen, trial=None, installation=None,
                  assembly_verified=False, strength_verified=False, native_verified=False, production_release=False)
    shift = screen["shift_mm"]
    if shift is None:
        result["status"] = "no_layout"
        return result
    before = _read(data)
    if not shift:
        result["status"] = "unchanged"
        trial = before
    else:
        moved = set(request.groups)
        wall = original["stock"]["wall_mm"]
        change = StepChange(basis=request.tube.basis, original=request.tube.source,
                            edits=_edits(part, moved, wall, shift))
        expected, history = _replay(before, change.edits)
        for feature in spec.features[1:]:
            if feature.name in moved:
                feature.positions = [(u+shift, z) for u, z in feature.positions]
        revised = resolve_part(spec)
        deltas = []
        trial = replay(revised, deltas=deltas)
        residual = _difference(expected, trial)
        difference = _difference(before, trial)
        if (not residual["same_solid"] or difference["same_solid"]
                or not math.isclose(difference["volume_delta_mm3"], 0., abs_tol=1e-5)):
            raise ValueError("cannot verify transverse tube shift by independent material replay")
        result.update(status="trial_only", trial=dict(**trial_documents(spec, revised, wall),
                      step_change=change.model_dump(mode="json"), replay=history, cut_deltas=deltas,
                      difference=difference, residual=residual, requires_new_part_review=True))
    if request.installed:
        result["installation"] = _installed(request.installed, scene_data, before, trial)
        if result["installation"]["interference"]:
            result["status"] = "interference"
    return result
