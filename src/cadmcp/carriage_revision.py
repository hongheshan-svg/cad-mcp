"""Reconcile a revised carriage with an installed stop trial and its load cases."""
import math
from itertools import product

from pydantic import Field, model_validator

from .assembly_step import AssemblyStep, Vector, schedule
from .drawing_delivery import Label
from .guide_duty import SceneMass, check_duty
from .ir.assembly_resolve import apply, matmul, translate
from .ir.common import Strict
from .row_moment import Capacity
from .slot_layout import Allowance


class SectionMass(Strict):
    basis: Label
    mass_range_kg: tuple[Capacity, Capacity]
    insertion_mm: Allowance = Field(description="首段计入孔内部分的最大长度，后续段填零")

    @model_validator(mode="after")
    def ordered(self):
        if self.mass_range_kg[0] > self.mass_range_kg[1]:
            raise ValueError("reversed section mass range")
        return self


class CarriageRevision(Strict):
    basis: Label
    scene: AssemblyStep
    choice: Label
    replacements: dict[Label, SceneMass] = Field(min_length=1, max_length=48)
    shifts_mm: dict[Label, Vector] = Field(default_factory=dict, description="保留原材料和质量的随动件在装配系中的纯平移")
    retired: dict[Label, Label] = Field(description="拆除的旧附件实例名到替代它的端口名，一对一")
    port_masses: dict[Label, list[SectionMass]] = Field(max_length=24)
    omitted: list[Label] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def coverage(self):
        space = self.scene.carriage
        if not space or self.port_masses.keys() != space.ports.keys():
            raise ValueError("mass schedule must cover every registered port exactly")
        if len(set(self.retired.values())) != len(self.retired) or not set(self.retired.values()) <= space.ports.keys():
            raise ValueError("retire accessories against distinct replacement ports")
        for key, port in space.ports.items():
            rows = self.port_masses[key]
            if len(rows) != len(port.installed) or any(m.insertion_mm for m in rows[1:]):
                raise ValueError("one mass per installed section, insertion only at mouth")
        return self

    def bind(self, stop):
        duty = stop.guide_patterns and stop.guide_patterns.duty
        if not duty or self.choice not in duty.ratings:
            raise ValueError("load revision requires a rated baseline duty")
        if self.scene.sweep != stop.scene.sweep:
            raise ValueError("retain original main sweep and all occurrence roles")
        if not self.replacements.keys() <= set(duty.members)-{stop.backing, stop.fork}:
            raise ValueError("only secondary hardware on the carriage may be replaced")
        if (not self.shifts_mm.keys() <= set(duty.members)-{stop.backing, stop.fork}-self.replacements.keys()
                or any(not any(v) for v in self.shifts_mm.values())):
            raise ValueError("declare distinct nonzero shifts on retained carriage hardware")
        groups = {n: k for k, a in duty.secondary_axes.items() for n in a.members}
        ports = self.scene.carriage.ports
        old = {m.instance for m in duty.accessories}
        for name, key in self.retired.items():
            if name not in old or groups.get(name) != groups.get(ports[key].host):
                raise ValueError("retire only an installed accessory on the same axis")
        known = old | set(duty.members) | set(self.scene.sweep.fixed)
        known.update(k for c in duty.cases.values() for k in c.payload)
        ids = [f"port/{k}/{i}" for k, p in ports.items() for i in range(len(p.installed))]
        if len({k.casefold() for k in [*known, *ids]}) != len(known)+len(ids):
            raise ValueError("ambiguous port mass name")
        axes = self.scene.carriage.axes
        if axes.keys() != duty.secondary_axes.keys():
            raise ValueError("match all secondary axes")
        for key, axis in axes.items():
            group = duty.secondary_axes[key]
            lo, hi = axis.limits_mm
            if (set(axis.members) != set(group.members).intersection(duty.members)
                    or any(not lo <= s.offset_mm <= hi for s in group.states.values())):
                raise ValueError("match registered group membership and cover all load poses")


def port_units(q, frame, datum):
    poses = {name: matmul(frame, m) for name, _, m in schedule(q.scene)}
    for label, port in q.scene.carriage.ports.items():
        axis = "XYZ".index(port.outward[0])
        sign = 1 if port.outward[1] == "+" else -1
        start = 0.
        for i, (part, mass) in enumerate(zip(port.installed, q.port_masses[label], strict=True)):
            end = start+part.length_mm
            bounds = [(-part.radius_mm, part.radius_mm)]*3
            bounds[axis] = (sign*(start-mass.insertion_mm), sign*end)
            vertices = []
            for offset in product(*bounds):
                local = [a+b for a, b in zip(port.mouth_local_mm, offset, strict=True)]
                xyz = apply(poses[port.host], local)
                vertices.append([a-b for a, b in zip(xyz, datum, strict=True)])
            yield dict(instance=f"port/{label}/{i}", follows=port.host, center_vertices_mm=vertices,
                       **mass.model_dump(mode="json"))
            start = end


def axial_demands(duty, units):
    """Signed force along the relative stroke. Only inertia and gravity are assigned per head."""
    result = {}
    for key, group in duty.secondary_axes.items():
        members = set(group.members)
        moving = [v for v in units if v.get("follows", v["instance"]) in members]
        bounds = [math.fsum(m["mass_range_kg"][i] for m in moving) for i in range(2)]
        cases = {}
        for name, case in duty.cases.items():
            kg = math.fsum(v.mass_kg for k, v in case.payload.items() if k in members)
            inertia = [0., 0., case.acceleration_z_m_s2]
            accel = group.states[name].acceleration_m_s2 + math.fsum(
                a*(b-g) for a, b, g in zip(group.axis, inertia, duty.gravity_m_s2, strict=True))
            cases[name] = sorted((m+kg)*accel for m in bounds)
        peak = max(cases, key=lambda k: max(map(abs, cases[k])))
        result[key] = dict(without_payload_kg=bounds, signed_n=cases, peak_case=peak,
                           peak_abs_n=max(map(abs, cases[peak])))
    return result


def recheck_load(q, duty, report, trial, frame, review):
    from .learn.guide_patterns import measured_mass
    from .learn.step_pair import _mounted
    from .learn.stepped_flange import compare

    for key, axis in q.scene.carriage.axes.items():
        if math.dist(apply(frame, axis.axis), duty.secondary_axes[key].axis) > 1e-8:
            raise ValueError("secondary direction changed in guide frame")
    installed = {}
    check = review(q.scene, capture=installed)
    if not check["matched"] or set(installed) != set(trial):
        raise ValueError("unverified revised carriage assembly")
    diff = {k: compare(body, installed[k]) for k, body in trial.items()}
    changed = {k for k, v in diff.items() if not v["matched"]}
    unexpected = changed ^ (q.replacements.keys() | q.shifts_mm.keys())
    if unexpected:
        raise ValueError(f"declared replacements differ from installed solid changes: {sorted(unexpected)}")
    for name, shift in q.shifts_mm.items():
        if not compare(_mounted(trial[name], translate(*shift)[:3]), installed[name])["matched"]:
            raise ValueError(f"installed geometry differs from declared translation: {name}")
    original = report["duty"]
    old = original["members"]
    datum = original["datum_mm"]
    units = [u for u in old if u["instance"] not in q.retired and u["instance"] not in changed]
    units.extend(measured_mass(k, duty.members[k], installed[k], frame, datum) for k in q.shifts_mm)
    units.extend(measured_mass(k, m, installed[k], frame, datum) for k, m in q.replacements.items())
    units.extend(port_units(q, frame, datum))
    a, b = report["reference"]["centers_mm"]
    base = report["choices"][q.choice]["duty"]["positions"]
    if not base:
        raise ValueError("no installed block positions for selected candidate")
    positions = [check_duty(duty, duty.ratings[q.choice], b-a, original["drive_xy_mm"], units,
                            row["block_shift_mm"]) for row in base]
    return dict(basis=q.basis, choice=q.choice, status="hold", assembly=check, comparisons=diff,
                retired=q.retired, shifts_mm=q.shifts_mm, members=units, positions=positions, omitted=q.omitted,
                original_axes=axial_demands(duty, old), revised_axes=axial_demands(duty, units),
                secondary_scope="inertia_and_gravity_only", payload_positions_reverified=False,
                motion_authorized=False, purchase_authorized=False, production_release=False)
