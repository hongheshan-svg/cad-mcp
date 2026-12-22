"""Check directly seated through-hole screw trials against registered STEP evidence."""
from functools import partial
from typing import Literal

from pydantic import Field, model_validator

from ..counterbore_joint import CounterboreJoint, _screen
from ..ir.common import Strict
from ..selection_order import screening_only
from .pin_access import _placed_scene
from .revision_zone import ProtectedBox, _proximity
from .step_pair import _common
from .step_scene import (EPS, Number, Occurrence, _check_rims, _check_walls, _enclosing_box,
                         _near, _registered)


class ThroughSeat(Strict):
    kind: Literal["through_seat"]
    parts: list[Occurrence] = Field(min_length=2, max_length=66)
    joint: CounterboreJoint
    driver_diameter_mm: Number = Field(gt=1e-4, le=1e5)
    driver_reach_mm: Number = Field(gt=1e-4, le=1e5)
    protected: list[ProtectedBox] = Field(default_factory=list, max_length=128)

    @property
    def sites(self):
        return self.joint.sites

    @property
    def standalone_threads(self):
        return ()

    @model_validator(mode="after")
    def bindings(self):
        ids = {p.id for p in self.parts}
        names = {b.name for b in self.protected}
        if (len(ids) != len(self.parts) or any(not k.strip() for k in ids)
                or len(names) != len(self.protected) or ids & names):
            raise ValueError("expected unique STEP and protected box names")
        if (self.joint.tap_type != "through" or self.joint.mouth_drop_mm
                or len(self.sites) * len(self.joint.options) > 512):
            raise ValueError("expected full through thread, flat mouth and at most 512 site trials")
        for s in self.sites:
            if (s.tap == s.plate or {s.tap, s.plate} - ids or s.notch_fit
                    or min(s.drill_diameter_mm, s.drill_depth_mm, s.web_mm, s.seat_depth_mm,
                           self.joint.head_height_mm) <= 10*EPS):
                raise ValueError("expected two registered parts with distinct cylindrical walls")
        return self


def _offset(point, axis, length):
    return [v + length*n for v, n in zip(point, axis, strict=True)]


def _obstructions(shapes, bounds, boxes, origin, axis, diameter, length, seat=None):
    from .step_access import _cylinder

    probe = _cylinder(origin, axis, diameter/2, 0, length)
    limits = _enclosing_box(probe)
    hits = []
    for name, box in bounds.items():
        if not _near(limits, box):
            continue
        part = shapes[name]
        if name == seat and not _common(probe, part):
            # Exempt only planar seating contact, never positive overlap or the side walls.
            test = _cylinder(origin, axis, diameter/2, 4*EPS, length)
        else:
            test = probe
        check = _proximity(test, part, 0)
        if check["status"] != "separated":
            hits.append(dict(part=name, **check))
    for b in boxes:
        box = ([v-b.expansion_mm for v in b.low_mm], [v+b.expansion_mm for v in b.high_mm])
        if _near(limits, box):
            hits.append(dict(part=b.name, status="box_review"))
    return dict(origin_mm=origin, axis=axis, diameter_mm=diameter, length_mm=length, hits=hits)


@screening_only
def check_through_seat(root, scene, allowed):
    from .step_access import _cylinder

    shapes, bounds = _placed_scene(root, scene, allowed)
    rims, walls = {}, {}
    for name, (source, pose) in shapes.sources.items():
        local, walls[name] = shapes.loader.geometry[source]
        rims[name] = list(_registered(pose, local))
    checks = _check_rims(scene.sites, rims, through=True)
    layers = list(_check_walls(scene, checks, walls, through=True))
    failed = {r["site"] for r in layers if r["status"] != "matched"}
    req = scene.joint
    options = [_screen(req, o) for o in req.options]
    results = []
    probe = partial(_obstructions, shapes, bounds, scene.protected)
    for i, site in enumerate(scene.sites):
        row = dict(site=i, status="unverified_site")
        results.append(row)
        if i in failed:
            continue
        axis = site.inward
        outward = [-n for n in axis]
        shoulder = _offset(site.entry_mm, outward, site.web_mm)
        exit_point = _offset(site.entry_mm, axis, site.drill_depth_mm)
        # A flat blind bottom or an external boss can also have two circular edges.
        radius = min(site.drill_diameter_mm, site.clearance_diameter_mm)/2 - 2*EPS
        core = _cylinder(site.entry_mm, axis, radius, -site.web_mm-site.seat_depth_mm,
                         site.drill_depth_mm + 10*EPS)
        if _common(core, shapes[site.tap]) or _common(core, shapes[site.plate]):
            failed.add(i)
            row["status"] = "closed_pilot"
            continue
        growth = 2*req.radial_allowance_mm
        head = probe(shoulder, outward, req.head_diameter_mm+growth, req.head_height_mm, site.plate)
        driver = probe(_offset(shoulder, outward, req.head_height_mm), outward,
                       scene.driver_diameter_mm, scene.driver_reach_mm)
        trials = []
        for option in options:
            reserve = option["thread_reserve_mm"]
            overhang = max(0., -reserve)
            rear = None
            if overhang > 0:
                rear = probe(exit_point, axis, req.major_mm+growth, max(overhang, 10*EPS), site.tap)
            trials.append(dict(code=option["code"], exit_reserve_min_mm=reserve,
                               overhang_max_mm=overhang, rear=rear))
        row.update(status="registered", shoulder_mm=shoulder, exit_mm=exit_point, head=head,
                   driver=driver, trials=trials)
    for index, option in enumerate(options):
        holds = []
        for r in results:
            if r["status"] != "registered":
                holds.append(dict(site=r["site"], reason=r["status"]))
                continue
            for role in ("head", "driver", "rear"):
                section = r["trials"][index]["rear"] if role == "rear" else r[role]
                if section and section["hits"]:
                    holds.append(dict(site=r["site"], reason=role, parts=[h["part"] for h in section["hits"]]))
        option["scene_holds"] = holds
        option["status"] = "hold" if holds or option["failures"] else "geometry_only"
    return dict(kind=scene.kind, basis=req.basis, status="review", failed_sites=sorted(failed),
                rim_checks=checks, wall_checks=layers, sites=results, options=options,
                scope="static_head_driver_and_exit", thread_verified=False, strength_verified=False,
                installation_verified=False)
