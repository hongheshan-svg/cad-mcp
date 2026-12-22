"""Check every resolved placement against an independently supplied assembly snapshot."""
from ..detailing import plan_assembly_drawing
from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import SourceInfo, invert_rigid, matmul, resolve_assembly, same_frame
from ..ir.resolve import Box, ResolvedRef
from ..snapshot_project import documents, register
from .assembly_contacts import inspect_contacts
from .assembly_snapshot import match_snapshot
from .snapshot_threads import check_threads
from .step_pair import _bounds, _mounted, _read


def _changes(base, state):
    moved, kept = {}, []
    for name, m in state.members.items():
        source = base.members[name]
        if same_frame(source.pose, m.pose, tol=1e-9):
            kept.append(name)
        else:
            moved[name] = matmul(m.pose, invert_rigid(source.pose))
    return dict(removed=sorted(base.members.keys()-state.members.keys()), moved=moved, fixed=sorted(kept))


def _state(q, state, load):
    versions = {k: part.version for k, part in q.parts.items() if part.version}
    assembly, drawing, refs = documents(q, state, versions)
    info, shapes = {}, {}
    for c in assembly.components:
        if c.source in info:
            continue
        item = q.parts[state.members[c.id].model]
        shape = shapes[c.source] = _read(load(item.step))
        box = Box(*(x for p in zip(*_bounds(shape), strict=True) for x in p))
        info[c.source] = SourceInfo(c.source, "part" if item.origin == "native" else "standard",
                                    item.part_no, item.title, item.material, 0., box,
                                    {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0., 0., 0.))},
                                    native_configuration=c.expected_native.configuration if c.expected_native else None)
    resolved = resolve_assembly(assembly, info.__getitem__)
    placed = {i.id: _mounted(shapes[i.source.source], i.transform[:3]) for i in resolved.instances}
    geometry = match_snapshot(load(state.snapshot), placed)
    contacts = inspect_contacts(resolved.instances, refs, [], lambda src: load(refs[src]), budget=2016)
    threads = check_threads(placed, contacts, state.thread_pairs)
    plan = plan_assembly_drawing(drawing, resolved)
    expected = {v["part_no"]: sorted(v["instances"]) for v in resolved.bom()}
    actual = {v["part_no"]: sorted(v["instances"]) for v in plan.bom}
    if actual != expected or len(plan.bom) != len(expected) or any(
            len(v["instances"]) != v["qty"] for v in plan.bom):
        raise ValueError("trial BOM lost a component group")
    # The neutral STEP supplies no certified mass or density. Do not publish
    # the planning placeholder as a measured zero.
    bom = [dict(row, unit_mass_kg=None) for row in plan.bom]
    return dict(name=assembly.name, snapshot=geometry, contacts=contacts, threads=threads,
                delta=_changes(q.states[0], state), bom=bom, sheet=plan.sheet, scale=plan.scale,
                views=[v.type for v in plan.views], balloons=len(plan.balloons),
                assembly=assembly.model_dump(mode="json", exclude_none=True), drawing=drawing.planning_payload(),
                native_verified=False, production_release=False)


def plan_project(q, load):
    states = [_state(q, state, load) for state in q.states]
    pending = [k for k, item in q.parts.items() if item.origin == "native" and item.version is None]
    blocked = [row["name"] for row in states if not row["contacts"]["complete"]
               or row["threads"]["status"] != "review_only"]
    return dict(status="hold", input_sha256=spec_digest(q.model_dump(mode="json")), states=states,
                installed_bom=register(q), missing_native_versions=pending, blocked_states=blocked,
                ready_for_checked_trial=not pending and not blocked, native_verified=False,
                configuration_verified=False, purchase_authorized=False, production_release=False,
                pending=["thread_engagement", "support_and_load", "service", "procurement_and_revisions",
                         "native_reopen_and_print", "human_review"])
