"""Real B-rep comparisons and simulated host transitions; no COM required."""
from copy import deepcopy
from hashlib import sha256
import json
import math
from threading import RLock
from types import SimpleNamespace as NS

import pytest

from cadmcp.clevis_native import clevis_spec, compile_clevis
from cadmcp.errors import CadError
from cadmcp.gateway import clevis_design, clevis_drawing, clevis_trial, sw_trial_pair
from cadmcp.gateway.pitch_design import _encoded
from cadmcp.gateway.service import CadService

pytest.importorskip("OCP")

DIMS = dict(length_mm=96, width_mm=34, base_mm=18, corner_mm=5, web_mm=10, ear_width_mm=28,
            ear_thickness_mm=11, gap_mm=15, height_mm=42, tip_chamfer_mm=4, axle_z_mm=31, axle_bore_mm=10,
            pitch_mm=68, clearance_bore_mm=11, head_bore_mm=18, recess_mm=11)
# 底板去角、开槽，加两耳（去尖角、轴孔），减两处沉头安装孔
VOLUME = ((96*34-2*5**2)*18 - 15*34*8 + 2*11*(28*24-4**2-math.pi*5**2)
          - math.pi/2*(18**2*11 + 11**2*7))


@pytest.fixture(scope="module")
def source():
    from cadmcp.learn.clevis_body import export_clevis

    part = clevis_spec(**DIMS, part_no="TEST-PIN", material="Q235A", material_density_kg_m3=7850)
    native = compile_clevis(part)
    raw, proof = export_clevis(**DIMS)
    data = dict(mechanism=dict(rows=[dict(issues=[], file="rod.step")]), dimensions_mm=DIMS,
                pin_access=dict(bare_path=True), issues=["ring_limits_missing"], source=proof, trial=proof)
    return raw, data, native


@pytest.fixture
def queue(source):
    return deepcopy(clevis_trial.queue_for(*source[1:], "a"*64))


def test_queue_uses_real_checked_steps_and_holds(source, queue):
    request = clevis_trial._validate(queue, "test", True)
    assert not request.dry_run and request.rehearse and len(request.steps) == 2
    assert request.steps[0].expect.volume_mm3 == pytest.approx(VOLUME)
    assert request.steps[0].expect.mass_kg == pytest.approx(VOLUME*7850e-9)
    assert request.steps[1].expect.pdf_pages == 1
    assert not queue["production_release"] and queue["issues"]
    assert clevis_trial.queue_for(dict(source[1], pin_access=None), source[2], "a"*64) is None
    changed = deepcopy(source[1])
    changed["mechanism"]["rows"][0]["issues"].append("collision")
    assert clevis_trial.queue_for(changed, source[2], "a"*64) is None


def test_archive_key_order_does_not_change_the_reviewed_program(queue):
    archived = json.loads(_encoded(queue))
    names = [op["args"]["name"] for op in archived["operations"] if op["op"] == "add_global_variable"]
    assert names == list(queue["steps"][0]["spec"]["parameters"])
    assert names != list(archived["steps"][0]["spec"]["parameters"])
    assert archived["plan_sha256"] == queue["plan_sha256"]
    assert clevis_trial._validate(archived, "test", True) == clevis_trial._validate(queue, "test", True)
    # Sorting the parameter object is harmless. Reordering the instruction
    # array is a different plan, even if a new file checksum is supplied.
    ops = archived["operations"]
    ops[2], ops[3] = ops[3], ops[2]
    archived.pop("plan_sha256")
    archived["plan_sha256"] = sha256(_encoded(archived)).hexdigest()
    with pytest.raises(CadError, match="compiled operations changed"):
        clevis_trial._validate(archived, "test", True)


@pytest.mark.parametrize("fault", ["omit", "geometry", "extra", "stale"])
def test_modified_steps_cannot_bypass_validation(queue, fault):
    steps = queue["steps"]
    if fault == "omit":
        steps[0].pop("expect")
    elif fault == "geometry":
        queue["operations"][0]["args"]["unexpected"] = True
    elif fault == "extra":
        steps.append(steps[-1])
    else:
        queue["source_sha256"] = "b"*64
    if fault != "stale":
        queue.pop("plan_sha256")
        queue["plan_sha256"] = sha256(_encoded(queue)).hexdigest()
    with pytest.raises(CadError):
        clevis_trial._validate(queue, "test", True)


@pytest.fixture
def host(tmp_path, monkeypatch, source, queue):
    req = clevis_trial._validate(queue, "test", True)
    part, drawing = [s.spec for s in req.steps]
    ext = dict(part=".SLDPRT", drawing=".SLDDRW")
    models = {}
    for spec in (part, drawing):
        path = tmp_path/(spec.name+ext[spec.kind])
        path.write_bytes(spec.name.encode())
        models[spec.name] = NS(file=path, spec=spec, spec_basis_sha256=sha256(path.read_bytes()).hexdigest(),
                               needs_rebuild=False, edited_outside_spec=False)
    master = models[part.name]
    master.measured = dict(source="cad", bbox_bounds_mm=[-48, 48, -17, 17, 0, 42],
                           saved_part_sha256=master.spec_basis_sha256)
    state = NS(data=source[0], actions=[], pid=916, late=False, changed=False)

    def export(path, fmt, out):
        assert path == master.file and fmt == "step"
        state.actions.append("export")
        out.write_bytes(state.data)
        if state.changed:
            master.file.write_bytes(b"modified")
        return out

    adapter = NS(ext=ext, holes_via="cut", export=export, saved_reference_paths=lambda *_: {master.file})
    session = NS(id="test", target_id="sw", committed=False, work=tmp_path)
    target = NS(adapter=adapter, lock=RLock())
    svc = NS(_session=lambda: session, _target=lambda _: target, policy=None, models={"test": models},
             _name_of=CadService._name_of,
             drawing_pool=NS(require_document_headroom=lambda *a, **kw: state.actions.append("memory")))
    monkeypatch.setattr(sw_trial_pair, "_host", lambda *args: state.pid)
    monkeypatch.setattr(clevis_design, "_run", lambda *args: (None, None, None, queue))

    def verify(*args):
        if state.late and "drawing" in state.actions:
            raise CadError("CHECKS_NOT_PASSED", "source changed")

    monkeypatch.setattr(clevis_design, "_request", verify)
    monkeypatch.setattr(clevis_drawing, "inspect_drawing",
                        lambda *args: dict(saved_section_line=dict(label="A"), pending=["hatching"]))

    def execute(service, request, *, expected_pid, verify_step, verify_sources):
        assert service is svc and expected_pid == 916 and request.rehearse
        adapter._saved_part_guard()
        state.actions.append("part")
        verify_step(part, dict(file=master.file, measured=master.measured), {})
        state.actions.append("drawing")
        verify_step(drawing, {}, {})
        verify_sources()
        return dict(ok=True, rolled_back=True)

    monkeypatch.setattr(sw_trial_pair, "build_checked", execute)
    state.adapter = adapter
    state.master = master
    state.run = lambda digest=queue["plan_sha256"]: clevis_trial.build(
        svc, "source", "a"*64, digest, "test", 916, True)
    return state


def test_reopen_and_complete_compare_before_drawing(host, tmp_path):
    result = host.run()
    assert result["rolled_back"] and not result["production_release"] and not result["gauge_only"]
    assert result["issues"] == ["ring_limits_missing"]
    assert result["clevis_review"]["complete_solid_verified"]
    assert host.actions == ["memory", "part", "export", "drawing"]
    assert not hasattr(host.adapter, "_saved_part_guard") and not list(tmp_path.glob(".clevis-verify-*"))


def test_same_volume_and_bounds_with_shifted_holes_rejected(host, source):
    from cadmcp.learn.clevis_body import export_clevis

    host.data, altered = export_clevis(**dict(DIMS, pitch_mm=67))
    assert altered["volume_mm3"] == pytest.approx(source[1]["trial"]["volume_mm3"])
    assert altered["bounds_mm"] == source[1]["trial"]["bounds_mm"]
    with pytest.raises(CadError, match="complete trial solid"):
        host.run()
    assert "drawing" not in host.actions and not hasattr(host.adapter, "_saved_part_guard")


@pytest.mark.parametrize("fault", ["plan", "mode", "override", "edited", "source", "bounds", "reference"])
def test_guarded_trial_failures(host, fault):
    if fault == "mode":
        host.adapter.holes_via = "wizard"
    elif fault == "override":
        host.master.measured["override_mass"] = True
    elif fault == "edited":
        host.changed = True
    elif fault == "source":
        host.late = True
    elif fault == "bounds":
        host.master.measured["bbox_bounds_mm"][2] -= .02
    elif fault == "reference":
        host.adapter.saved_reference_paths = lambda *_: set()
    with pytest.raises(CadError):
        host.run("b"*64) if fault == "plan" else host.run()
    if fault in ("plan", "mode"):
        assert not host.actions
    assert not hasattr(host.adapter, "_saved_part_guard")
